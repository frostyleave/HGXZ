from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from ..core import Album
from ..cover import write_image
from ..download import download_hls
from ..util import display_url
from .base import AlbumRef, Category, IAiShortVideoSite
from .hg.client import SLOW_REQUEST_SECONDS, HgClient

LOG = logging.getLogger(__name__)

# The site renders timestamps as Unix seconds; the rest of the program stores
# normalized Beijing-time strings so SQLite text ordering stays chronological.
_SITE_TZ = timezone(timedelta(hours=8))

# Categories whose list-item ``category`` marks a 黄豆原创 production.  This
# only drives ``origin_site`` (cross-site ownership), not discovery filtering;
# tag-based filtering is handled by config.json's filter.blocked_tags.
_ORIGIN_CATEGORIES = ('黄豆原创', )


def _filter_path(**params: str) -> str:
    return urlencode(params)

# API key/version are extracted from the site's freshly downloaded Flutter
# bundle on every refresh so a site re-release does not break requests.
_MAIN_JS_PATH_RE = re.compile(r'"mainJsPath"\s*:\s*"([^"]+)"')
_MAIN_JS_SRC_RE = re.compile(
    r'<script\b[^>]*\bsrc=["\']([^"\']*main[^"\']*\.js[^"\']*)["\']',
    re.IGNORECASE)
_WEB_KEY_RE = re.compile(
    r'if\s*\([^)]{0,80}===\s*["\']web["\']\s*\)\s*'
    r'return\s*["\']([0-9a-fA-F]{32})["\']')
_API_VERSION_RE = re.compile(
    r'try\s*\{\s*\$\.[A-Za-z0-9_$]+\s*=\s*["\'](\d+\.\d+\.\d+)["\']\s*\}\s*catch')

_OPENSSL_TIMEOUT = 60
_ASSET_TIMEOUT = 60
_EPISODE_CACHE_SECONDS = 300
_EPISODE_CACHE_LIMIT = 128
_CONFIG_RETRY_SECONDS = 300


class _ApiError(RuntimeError):
    """Valid decrypted API response whose status is ``n`` (business error)."""


def _clean_host_url(raw: object) -> str:
    """Return ``https://host`` (origin only) for a mirror entry."""
    value = unescape(str(raw or '')).strip()
    if not value:
        return ''
    if value.startswith('//'):
        value = 'https:' + value
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return ''
    return f'{parts.scheme}://{parts.netloc.lower()}'


def parse_site_config(source: str) -> list[str]:
    """Extract the H5 mirror lines from ``/api/site-config``."""
    try:
        document = json.loads(source)
    except (TypeError, ValueError):
        return []
    data = document.get('data') if isinstance(document, dict) else None
    release = data.get('releasePage') if isinstance(data, dict) else None
    entries = release.get('entries') if isinstance(release, dict) else None
    if not isinstance(entries, list):
        return []
    lines: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get('kind') or '').strip().lower() != 'h5':
            continue
        url = _clean_host_url(entry.get('url'))
        if url and url not in lines:
            lines.append(url)
    return lines


def _derive_key(api_key: str, request_id: str) -> bytes:
    """Derive the AES-256 key from the request UUID and the web client key."""
    message = bytes.fromhex(request_id.replace('-', ''))
    return hmac.new(api_key.encode('utf-8'), message, hashlib.sha256).digest()


def _openssl_aes_cbc(key: bytes, iv: bytes, data: bytes, *,
                     decrypt: bool = False) -> bytes:
    """AES-256-CBC (PKCS#7) via openssl, matching the site's API crypto."""
    command = ['openssl', 'enc', '-aes-256-cbc', '-K', key.hex(), '-iv', iv.hex()]
    if decrypt:
        command.append('-d')
    try:
        proc = subprocess.run(command, input=data, capture_output=True,
                              timeout=_OPENSSL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f'openssl 调用失败: {exc}') from exc
    if proc.returncode:
        detail = proc.stderr.decode('utf-8', errors='replace').strip()
        raise RuntimeError(f'openssl 处理失败: {detail[-200:]}')
    return proc.stdout


def _tag_names(raw: object) -> list[str]:
    tags: list[str] = []
    if isinstance(raw, list):
        for entry in raw:
            name = (str(entry.get('name') or '').strip()
                    if isinstance(entry, dict) else str(entry or '').strip())
            if name and name not in tags:
                tags.append(name)
    elif isinstance(raw, str):
        tags = [tag.strip() for tag in raw.split(',') if tag.strip()]
    return tags


def _detail_tags(data: dict) -> list[str]:
    tags = _tag_names(data.get('tags'))
    for name in _tag_names(data.get('tag_options')):
        if name not in tags:
            tags.append(name)
    return tags


def _is_original_item(item: dict) -> bool:
    category = str(item.get('category') or '').strip()
    return category in _ORIGIN_CATEGORIES


def _site_time(value: object) -> str:
    """Normalize a Unix timestamp or ISO time to Beijing time."""
    if value is None:
        return ''
    text = str(value).strip()
    if not text:
        return ''
    try:
        stamp = float(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            match = re.search(r'(20\d{2}-\d{2}-\d{2})', text)
            return match.group(1) if match else ''
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(_SITE_TZ).strftime('%Y-%m-%d %H:%M:%S')
    if stamp <= 0:
        return ''
    if stamp > 1e12:
        stamp /= 1000.0
    return datetime.fromtimestamp(stamp, _SITE_TZ).strftime('%Y-%m-%d %H:%M:%S')


def _year_of(cover: str, online_at: str, updated_at: str) -> int:
    match = re.search(r'/(?:upload|catalog-covers|article-video)/(20\d{2})', cover)
    if match:
        return int(match.group(1))
    stamp = online_at or updated_at
    if stamp:
        return int(stamp[:4])
    return 0


def _build_album(item: dict, category: str, site_name: str, *,
                 detail: bool = False) -> Album | None:
    album_id = str(item.get('id') or '').strip()
    title = str(item.get('name') or '').strip()
    if not album_id or not title:
        return None
    plot = str(item.get('description') or '').strip()
    tags = _detail_tags(item) if detail else _tag_names(item.get('tags'))
    try:
        episode_count = max(1, int(item.get('episode_count') or 0))
    except (TypeError, ValueError):
        episode_count = 1
    ended = str(item.get('update_status') or '').strip() == '1'
    cover = (str(item.get('img') or '').strip()
             or str(item.get('img_y') or '').strip()
             or str(item.get('img_x') or '').strip())
    online_at = _site_time(item.get('show_at') or item.get('created_at'))
    updated_at = _site_time(item.get('reco_fresh_at'))
    if updated_at and online_at and updated_at < online_at:
        updated_at = ''
    year = _year_of(cover, online_at, updated_at)
    origin_site = site_name if _is_original_item(item) else ''
    return Album(album_id, category, title, plot, year, tags,
                 episode_count, ended, cover, site_name, origin_site,
                 online_at=online_at, updated_at=updated_at)


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'y')


def _episode_is_free(row: dict) -> bool:
    kind = str(row.get('type') or '').strip().lower()
    return kind == 'free' or _as_bool(row.get('bought'))


class _HuangDouClient(HgClient):
    """HTTP client for 黄豆短剧's encrypted JSON API and H5 mirrors.

    The mirror list comes from ``/api/site-config`` on the release domain
    (``hddj50.com``) and is shared by every short-domain release page.  API
    requests are AES-256-CBC encrypted with a per-request key derived from a
    UUID and a client constant, and the signed headers bind the host/path.
    """

    def __init__(self, base_url: str, request_interval: float, timeout: int,
                 *, line_pages: tuple[str, ...] = ()):
        super().__init__(base_url, request_interval, timeout,
                         line_pages=line_pages, use_playback_api=False)
        self.session_id = uuid.uuid4().hex
        self.device_id = str(uuid.uuid4())
        self.api_key = ''
        self.api_version = ''
        self._config_failed_at = 0.0

    def _fetch_text(self, url: str, timeout: float | None = None) -> str:
        """Fetch a text asset with the full request timeout (not line-page cap)."""
        self._throttle()
        req = Request(url, headers={'User-Agent': self.user_agent,
                                    'Referer': url})
        try:
            with urlopen(req, timeout=timeout or self.timeout) as response:
                charset = response.headers.get_content_charset() or 'utf-8'
                encoding = (response.headers.get('Content-Encoding') or '').lower()
                body = response.read()
        finally:
            self.last_request = time.monotonic()
        if 'gzip' in encoding or body[:2] == b'\x1f\x8b':
            try:
                body = gzip.decompress(body)
            except OSError:
                pass
        return body.decode(charset, errors='replace')

    def _load_api_config(self, base: str) -> tuple[str, str]:
        """Download the H5 bundle and extract the current web API key/version."""
        index_url = base.rstrip('/') + '/'
        index = self._fetch_text(index_url, timeout=min(self.timeout, 15))
        match = _MAIN_JS_PATH_RE.search(index) or _MAIN_JS_SRC_RE.search(index)
        if not match:
            raise RuntimeError(f'无法从首页定位主脚本: {index_url}')
        main_url = urljoin(index_url, unescape(match.group(1)).strip())
        script = self._fetch_text(main_url, timeout=max(self.timeout, _ASSET_TIMEOUT))
        key_match = _WEB_KEY_RE.search(script)
        if not key_match:
            raise RuntimeError(f'无法从主脚本提取 web API key: {main_url}')
        version_match = _API_VERSION_RE.search(script)
        if not version_match:
            raise RuntimeError(f'无法从主脚本提取 API version: {main_url}')
        return key_match.group(1).lower(), version_match.group(1)

    def refresh_lines(self) -> list[str]:
        lines: list[str] = []
        pages = list(self.line_pages)
        for host in (self.base_url, self.configured_base_url):
            if host and host not in pages:
                pages.append(host)
        for page in pages:
            endpoint = page.rstrip('/') + '/api/site-config'
            try:
                source = self._fetch_direct(endpoint)
            except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
                LOG.warning('线路配置请求失败 %s: %s', endpoint, exc)
                continue
            parsed = parse_site_config(source)
            if parsed:
                LOG.info('线路解析成功 %s: %s', endpoint, ', '.join(parsed))
                lines = parsed
                break
            LOG.warning('线路配置未解析到 H5 线路: %s', endpoint)
        if lines:
            self.base_urls = list(dict.fromkeys([*lines, self.configured_base_url]))
        else:
            LOG.warning('未解析到线路，继续使用当前线路: %s', self.base_url)
        last_error: Exception | None = None
        for candidate in list(self.base_urls):
            try:
                api_key, api_version = self._load_api_config(candidate)
            except Exception as exc:
                last_error = exc
                LOG.warning('线路 %s 提取 API 配置失败: %s', candidate, exc)
                continue
            self.api_key = api_key
            self.api_version = api_version
            self.base_url = candidate
            self.base_urls = [candidate] + [
                url for url in self.base_urls if url != candidate]
            self._backup_requests = 0
            self._config_failed_at = 0.0
            LOG.info('API 配置已从站点脚本提取: 线路=%s, version=%s',
                     candidate, api_version)
            LOG.info('当前线路: %s；备用: %s', self.base_url,
                     ', '.join(self.base_urls[1:]) or '无')
            return lines or [candidate]
        LOG.error('无法从任何 H5 线路提取 API 配置: %s', last_error)
        self.api_key = ''
        self.api_version = ''
        self._config_failed_at = time.monotonic()
        return []

    def _signed_headers(self, url: str, request_id: str) -> dict[str, str]:
        timestamp = str(int(time.time()))
        host_path = url.replace('https://', '').replace('http://', '')
        digest = hashlib.md5(
            f'Dart|{self.session_id}|{request_id}|{timestamp}|{host_path}'
            .encode('utf-8')).hexdigest()
        return {
            'version': self.api_version,
            'deviceType': 'web',
            'deviceKind': 'web',
            'time': timestamp,
            'sign': f'{digest}-{timestamp}',
            'requestId': request_id,
            'sessionId': self.session_id,
            'deviceBrand': '',
            'deviceModel': '',
            'systemName': '',
            'systemVersion': '',
            'X-Lang': 'zh-CN',
            'User-Agent': self.user_agent,
            'Content-Type': 'application/octet-stream',
        }

    @staticmethod
    def _decode_response(raw: bytes, key: bytes,
                         content_type: str = '') -> dict:
        if not raw:
            raise RuntimeError('empty api response')

        def parse_json(data: bytes) -> dict:
            try:
                document = json.loads(data.decode('utf-8'))
            except (UnicodeDecodeError, ValueError) as exc:
                raise RuntimeError('invalid api response') from exc
            if not isinstance(document, dict):
                raise RuntimeError('unexpected api response')
            return document

        if 'json' in (content_type or '').lower():
            # The server answers malformed requests with a plain JSON error
            # document instead of the encrypted binary payload.
            document = parse_json(raw)
        else:
            try:
                if len(raw) < 16:
                    raise RuntimeError('short api response')
                iv, ciphertext = raw[:16], raw[16:]
                plain = _openssl_aes_cbc(key, iv, ciphertext, decrypt=True)
                try:
                    plain = gzip.decompress(plain)
                except OSError as exc:
                    raise RuntimeError('api response is not gzip') from exc
                document = parse_json(plain)
            except Exception:
                # Be lenient when a proxy strips Content-Type: fall back to
                # a plaintext JSON error body, but never mistake a random IV
                # byte 0x7b for a JSON document.
                if raw[:1] in (b'{', b'['):
                    document = parse_json(raw)
                else:
                    raise
        if document.get('status') != 'y':
            message = str(document.get('error') or 'api request failed').strip()
            code = document.get('errorCode')
            raise _ApiError(f'{code} {message}'.strip())
        data = document.get('data')
        return data if isinstance(data, dict) else {}

    def api(self, path: str, params: dict | None = None) -> dict:
        """POST an encrypted JSON request and return its ``data`` object."""
        if not self.api_key or not self.api_version:
            if (self._config_failed_at
                    and time.monotonic() - self._config_failed_at
                    < _CONFIG_RETRY_SECONDS):
                raise RuntimeError(
                    'API 配置未就绪（无法从站点脚本提取 key/version）')
            self.refresh_lines()
            if not self.api_key or not self.api_version:
                self._config_failed_at = time.monotonic()
                raise RuntimeError(
                    'API 配置未就绪（无法从站点脚本提取 key/version）')
        self._throttle()
        request_id = str(uuid.uuid4())
        key = _derive_key(self.api_key, request_id)
        payload = json.dumps(
            {'token': '', 'deviceId': self.device_id, 'data': params or {}},
            ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        iv = os.urandom(16)
        body = iv + _openssl_aes_cbc(key, iv, gzip.compress(payload))
        candidates = self._candidates(False)
        last_error: Exception | None = None
        try:
            for index, candidate in enumerate(candidates):
                url = candidate + '/api' + path
                label = display_url(url)
                if index:
                    LOG.info('POST %s 请求中 (备用线路 %d/%d)', label,
                             index + 1, len(candidates))
                else:
                    LOG.info('POST %s 请求中', label)
                started = time.monotonic()
                req = Request(url, method='POST', data=body,
                              headers=self._signed_headers(url, request_id))
                try:
                    with urlopen(req, timeout=self.timeout) as response:
                        raw = response.read()
                        content_type = response.headers.get('Content-Type', '')
                    elapsed = time.monotonic() - started
                    LOG.info('POST %s -> 200, %d 字节, 用时 %.2f 秒',
                             label, len(raw), elapsed)
                    if elapsed >= SLOW_REQUEST_SECONDS:
                        LOG.warning('POST %s 响应较慢: 用时 %.1f 秒',
                                    label, elapsed)
                    result = self._decode_response(raw, key, content_type)
                    if candidate != self.base_url:
                        LOG.warning('站点线路已切换: %s', candidate)
                        self.base_url = candidate
                        self._backup_requests = 0
                    return result
                except _ApiError:
                    raise
                except (HTTPError, URLError, TimeoutError, ConnectionError,
                        OSError, RuntimeError) as error:
                    elapsed = time.monotonic() - started
                    last_error = error
                    LOG.warning('POST %s 失败 (用时 %.2f 秒): %s',
                                label, elapsed, error)
                    if index == len(candidates) - 1:
                        raise
                    LOG.warning('尝试下一个站点: %s', candidates[index + 1])
            raise last_error or RuntimeError('site request failed')
        finally:
            self.last_request = time.monotonic()


class HuangDouAI(IAiShortVideoSite):
    """黄豆短剧 (hddj50.com / H5 mirrors) adapter.

    Discovery walks every section/filter from the site's navigation list
    (``/v2/drama/list``).  Tag-based filtering (for example 魔改 items) is
    handled by the pipeline's ``filter.blocked_tags`` configuration.  Episodes
    that are not free require payment and are reported as permanent failures.
    """

    NAME = 'huangdou'
    # Fallback H5 host; the live mirror list is resolved from /api/site-config.
    BASE_URL = 'https://g7vwy44dm.cc'
    STUDIO = '黄豆短剧'
    REQUEST_INTERVAL = 1.0
    TIMEOUT = 30
    LINE_PAGES = ('https://hddj50.com', 'https://hddj01.com', 'https://hddj02.com')
    CATEGORIES = (
        Category('黄豆原创', _filter_path(cat_id='246506', order='new:top'), '黄豆原创'),
        Category('UP原创', _filter_path(source='up', order='new:top'), '黄豆原创'),
        Category('魔改短剧·大神精选', _filter_path(cat_id='246502', order='new:top'), '魔改短剧'),
        Category('魔改短剧·单体作品', _filter_path(cat_id='246503', order='new:top'), '魔改短剧'),
        Category('魔改短剧·影视魔改', _filter_path(cat_id='900011', order='new:top'), '魔改短剧'),
        Category('魔改短剧·国漫AI', _filter_path(cat_id='5822103', order='new:top'), '魔改短剧'),
        Category('擦边短剧', _filter_path(cat_id='246505', order='new:top'), '擦边短剧'),
        Category('真人短剧·都市', _filter_path(cat_id='817202', order='new:top'), '真人短剧'),
        Category('真人短剧·古装', _filter_path(cat_id='900006', order='new:top'), '真人短剧'),
        Category('真人短剧·民国', _filter_path(cat_id='1050901', order='new:top'), '真人短剧'),
        Category('真人短剧·重生', _filter_path(cat_id='900007', order='new:top'), '真人短剧'),
        Category('真人短剧·异能', _filter_path(cat_id='900008', order='new:top'), '真人短剧'),
        Category('会员', _filter_path(pay_type='vip'), '会员'),
        Category('动漫·里番', _filter_path(cat_id='817201', order='new:top'), '动漫'),
        Category('动漫·国漫', _filter_path(cat_id='4324502', order='hot:top'), '动漫'),
        Category('动漫·日漫', _filter_path(cat_id='1050906', order='new:top'), '动漫'),
        Category('动漫·动画同人', _filter_path(cat_id='481301', order='new:top'), '动漫'),
        Category('动漫·游戏同人', _filter_path(cat_id='900002', order='new:top'), '动漫'),
        Category('影院·美剧', _filter_path(cat_id='6655003', order='new:top'), '影院'),
        Category('影院·韩剧', _filter_path(cat_id='6655009', order='new:top'), '影院'),
        Category('影院·漫剧', _filter_path(cat_id='1050902', order='new:top'), '影院'),
        Category('贤者', _filter_path(cat_id='1050905', order='new:top'), '贤者'),
        Category('黑料', _filter_path(cat_id='900012', order='new:top'), '黑料'),
    )
    CATEGORY_PAGE_SIZE = 50
    MAX_CATEGORY_PAGES = 100

    def __init__(self):
        self.client = _HuangDouClient(
            self.BASE_URL, self.REQUEST_INTERVAL, self.TIMEOUT,
            line_pages=self.LINE_PAGES)
        self._episode_cache: dict[str, tuple[float, dict[int, dict]]] = {}

    @classmethod
    def from_config(cls, config: dict) -> HuangDouAI:
        return cls()

    @property
    def name(self) -> str:
        return self.NAME

    @property
    def studio(self) -> str:
        return self.STUDIO

    @property
    def categories(self) -> list[Category]:
        return list(self.CATEGORIES)

    @property
    def base_url(self) -> str:
        return self.client.base_url

    @property
    def base_urls(self) -> list[str]:
        return list(self.client.base_urls)

    def refresh(self) -> None:
        self.client.refresh_lines()

    def discover(self, category: Category) -> list[AlbumRef]:
        return [ref for page in self.discover_pages(category) for ref in page]

    def discover_pages(self, category: Category) -> Iterator[list[AlbumRef]]:
        """Page through one category's ``/v2/drama/list`` filter."""
        seen: set[str] = set()
        params = {key: values[0] for key, values in parse_qs(category.path).items()}
        page = 1
        page_size = self.CATEGORY_PAGE_SIZE
        while page <= self.MAX_CATEGORY_PAGES:
            query = dict(params)
            query['page'] = str(page)
            query['page_size'] = str(self.CATEGORY_PAGE_SIZE)
            data = self.client.api('/v2/drama/list', query)
            items = data.get('list')
            if not isinstance(items, list):
                items = []
            total = data.get('total')
            try:
                total_count = int(total)
            except (TypeError, ValueError):
                total_count = 0
            if page == 1 and total_count > len(items) > 0:
                # The server may cap page_size below the requested value.
                page_size = len(items)
            fresh: list[AlbumRef] = []
            skipped = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                album_id = str(item.get('id') or '').strip()
                if not album_id or album_id in seen:
                    continue
                seen.add(album_id)
                album = _build_album(item, category.name, self.NAME)
                if album is None:
                    skipped += 1
                    continue
                fresh.append(AlbumRef(album_id, bool(album.origin_site), album))
            LOG.info(
                '分类=%s 第 %d 页: 接口返回 %d 部，新增 %d 部，跳过 %d 部（无元数据）',
                category.name, page, len(items), len(fresh), skipped)
            if fresh:
                yield fresh
            if not items or not fresh:
                break
            if total_count:
                if page * page_size >= total_count:
                    break
            elif len(items) < page_size:
                break
            page += 1
        else:
            LOG.warning('分类=%s 筛选=%s 达到 %d 页上限，结果可能不完整',
                        category.name, params, self.MAX_CATEGORY_PAGES)

    def _category_for_detail(self, data: dict, fallback: Category) -> Category:
        raw_categories = data.get('categories')
        cat_ids: list[str] = []
        if isinstance(raw_categories, list):
            cat_ids = [str(value).strip() for value in raw_categories
                       if str(value).strip()]
        elif raw_categories is not None:
            cat_ids = [part for part in re.split(
                r'[,;\s]+', str(raw_categories).strip()) if part]
        if cat_ids:
            for candidate in self.categories:
                params = {key: values[0] for key, values in
                          parse_qs(candidate.path).items()}
                if params.get('cat_id') in cat_ids:
                    return candidate
        detail_name = str(data.get('category') or '').strip()
        if detail_name:
            for candidate in self.categories:
                if (candidate.name == detail_name
                        or candidate.name.endswith('·' + detail_name)
                        or candidate.name.startswith(detail_name + '·')
                        or candidate.library == detail_name):
                    return candidate
        return fallback

    def fetch_album(self, album_id: int | str, category: Category, *,
                    is_origin: bool | None = None) -> Album:
        album_key = str(album_id)
        LOG.info('album=%s 抓取详情 /drama/detail', album_key)
        data = self.client.api('/drama/detail', {'id': album_key})
        if not isinstance(data, dict) or not data.get('id'):
            raise ValueError(f'album {album_key}: detail api returned no data')
        self._cache_episodes(album_key, data)
        matched = self._category_for_detail(data, category)
        album = _build_album(data, matched.name, self.NAME, detail=True)
        if album is None:
            raise ValueError(
                f'album {album_key}: detail api has no recognizable metadata')
        if is_origin is not None:
            album.origin_site = self.NAME if is_origin else ''
        return album

    def save_cover(self, album_id: int | str, destination: Path,
                   fallback_url: str = '') -> str:
        errors: list[str] = []
        for source, url in (('cover', fallback_url), ('detail', '')):
            try:
                if source == 'detail':
                    url = self._detail_cover(album_id)
                if not url:
                    continue
                write_image(self.client.get_bytes(url), destination)
                return source
            except Exception as exc:
                errors.append(f'{source}: {exc}')
                LOG.warning('album=%s 封面来源 %s 失败: %s',
                            album_id, source, exc)
        raise RuntimeError('; '.join(errors) or 'no cover source available')

    def _detail_cover(self, album_id: int | str) -> str:
        data = self.client.api('/drama/detail', {'id': str(album_id)})
        for key in ('img_x', 'img_y', 'img'):
            value = str(data.get(key) or '').strip()
            if value:
                return value
        return ''

    def _prune_episode_cache(self) -> None:
        now = time.monotonic()
        for key, (stamp, _) in list(self._episode_cache.items()):
            if now - stamp >= _EPISODE_CACHE_SECONDS:
                self._episode_cache.pop(key, None)
        while len(self._episode_cache) > _EPISODE_CACHE_LIMIT:
            oldest = min(self._episode_cache,
                         key=lambda key: self._episode_cache[key][0])
            self._episode_cache.pop(oldest, None)

    def _cache_episodes(self, album_key: str, data: dict) -> dict[int, dict]:
        rows = data.get('episodes')
        episodes: dict[int, dict] = {}
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                try:
                    number = int(row.get('seq') or 0)
                except (TypeError, ValueError):
                    number = 0
                if number <= 0:
                    number = index + 1
                episodes.setdefault(number, row)
        if episodes:
            self._episode_cache[album_key] = (time.monotonic(), episodes)
            self._prune_episode_cache()
        return episodes

    def _episodes(self, album_id: int | str) -> dict[int, dict]:
        album_key = str(album_id)
        now = time.monotonic()
        cached = self._episode_cache.get(album_key)
        if cached:
            if now - cached[0] < _EPISODE_CACHE_SECONDS:
                return cached[1]
            self._episode_cache.pop(album_key, None)
        data = self.client.api('/drama/detail', {'id': album_key})
        if not isinstance(data, dict) or not data.get('id'):
            raise RuntimeError(
                f'album {album_key}: detail api returned no data')
        episodes = self._cache_episodes(album_key, data)
        if episodes:
            return episodes
        cached = self._episode_cache.get(album_key)
        if cached and cached[1]:
            return cached[1]
        raise RuntimeError(f'album {album_key}: detail api returned no episodes')

    def download_episode(self, album_id: int | str, episode: int,
                         destination: Path, *,
                         minimum_duration: float = 3.0,
                         timeout: float | None = 1800.0) -> dict:
        episodes = self._episodes(album_id)
        row = episodes.get(int(episode))
        if row is None:
            raise RuntimeError(
                f'episode {episode} not found for album {album_id}')
        if not _episode_is_free(row):
            kind = str(row.get('type') or 'paid').strip()
            raise RuntimeError(
                f'403 PAYMENT_REQUIRED episode {episode} is locked ({kind})')
        if (row.get('media_ready') is not None
                and not _as_bool(row.get('media_ready'))):
            raise RuntimeError(f'episode {episode} media is not ready')
        payload = self.client.api(
            '/drama/play', {'id': str(album_id), 'seq': str(int(episode))})
        if _as_bool(payload.get('is_preview')):
            raise RuntimeError(
                f'403 PAYMENT_REQUIRED episode {episode} is preview only')
        manifest = str(payload.get('m3u8') or '').strip()
        if not manifest:
            lines = payload.get('lines')
            if isinstance(lines, list):
                for line in lines:
                    if isinstance(line, dict) and line.get('url'):
                        manifest = str(line['url']).strip()
                        break
        if not manifest:
            raise RuntimeError(
                f'empty m3u8 for album {album_id} episode {episode}')
        return download_hls(
            manifest, destination, self.client.base_url + '/',
            minimum_duration, timeout=timeout,
            user_agent=self.client.user_agent)
