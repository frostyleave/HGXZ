from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit

from ..core import Album
from ..cover import write_image
from ..download import download_hls
from .base import AlbumRef, Category, EpisodeLockedError, IAiShortVideoSite
from .hg.client import HgClient

LOG = logging.getLogger(__name__)

# The site renders timestamps in UTC ISO-8601; the rest of the program stores
# normalized Beijing-time strings so SQLite text ordering stays chronological.
_SITE_TZ = timezone(timedelta(hours=8))

_ROUTE_ANCHOR_RE = re.compile(r'<a\b([^>]*)>(.*?)</a\s*>',
                              re.IGNORECASE | re.DOTALL)
_TAG_ATTR_RE = re.compile(
    r'([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*'
    r'(?:"([^"]*)"|\'([^\']*)\'|([^\s>"\']+))')
_HOST_RE = re.compile(
    r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$')
_DOMAINS_ARRAY_RE = re.compile(r'domains\s*:\s*\[(.*?)\]',
                               re.IGNORECASE | re.DOTALL)
_HOME_CONFIG_SRC_RE = re.compile(
    r'<script\b[^>]*\bsrc=["\']([^"\']*home-config[^"\']*)["\']',
    re.IGNORECASE)


def _attrs_of(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _TAG_ATTR_RE.finditer(tag):
        value = next((group for group in match.groups()[1:]
                      if group is not None), '')
        attrs[match.group(1).lower()] = value
    return attrs


def _clean_host_url(raw: object) -> str:
    """Return ``https://host`` for a bare mirror entry, or '' when invalid."""
    value = unescape(str(raw or '')).strip()
    if not value:
        return ''
    if value.startswith('//'):
        value = 'https:' + value
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return ''
    if parts.path not in ('', '/') or parts.query or parts.fragment:
        return ''
    host = (parts.hostname or '').lower()
    if not _HOST_RE.match(host):
        return ''
    return f'{parts.scheme}://{host}'


def parse_route_links(source: str) -> list[str]:
    """Extract the pre-rendered ``hcp-route`` entrance cards in page order."""
    lines: list[str] = []
    for match in _ROUTE_ANCHOR_RE.finditer(source):
        attrs = _attrs_of(match.group(1))
        inner = match.group(2)
        classes = attrs.get('class', '')
        if ('hcp-route' not in classes and 'data-origin' not in attrs
                and '线路' not in inner):
            continue
        url = _clean_host_url(attrs.get('href') or attrs.get('data-origin'))
        if url and url not in lines:
            lines.append(url)
    return lines


def parse_domains_config(source: str) -> list[str]:
    """Parse the ``domains: [...]`` array of ``window.XJ_HOME`` / home-config.js."""
    match = _DOMAINS_ARRAY_RE.search(source or '')
    if not match:
        return []
    lines: list[str] = []
    for raw in re.findall(r'["\']([^"\']+)["\']', match.group(1)):
        url = _clean_host_url(raw)
        if url and url not in lines:
            lines.append(url)
    return lines


def parse_public_config(payload: str) -> list[str]:
    """Parse ``/api/public/config`` -> ``homecoming.domains``."""
    try:
        document = json.loads(payload)
    except (TypeError, ValueError):
        return []
    homecoming = (document.get('homecoming')
                  if isinstance(document, dict) else None)
    domains = (homecoming.get('domains')
               if isinstance(homecoming, dict) else None)
    if not isinstance(domains, list):
        return []
    lines: list[str] = []
    for raw in domains:
        url = _clean_host_url(raw)
        if url and url not in lines:
            lines.append(url)
    return lines


class _XiangJiaoClient(HgClient):
    """HTTP client for 香蕉短剧's mirror-line resolution.

    The line pages are not the ``hg-*`` 线路 01/02/03 markup: 80ja.com renders
    ``hcp-route`` entrance cards plus ``/assets/home-config.js``, while
    ``xjai7.com/homecoming`` is a Next.js page that loads its domain list from
    ``/api/public/config``.
    """

    def refresh_lines(self) -> list[str]:
        lines: list[str] = []
        for page in self.line_pages:
            try:
                source = self._fetch_direct(page)
            except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
                LOG.warning('线路页请求失败 %s: %s', page, exc)
                continue
            parsed = self._parse_lines(source, page)
            if parsed:
                LOG.info('线路解析成功 %s: %s', page, ', '.join(parsed))
                lines = parsed
                break
            LOG.warning('线路页未解析到线路: %s', page)
        if not lines:
            LOG.warning('未解析到线路，继续使用 base_url: %s',
                        self.configured_base_url)
            return []
        self.base_urls = list(dict.fromkeys([*lines, self.configured_base_url]))
        self.base_url = self.base_urls[0]
        self._backup_requests = 0
        LOG.info('当前线路: %s；备用: %s', self.base_url,
                 ', '.join(self.base_urls[1:]) or '无')
        return lines

    def _parse_lines(self, source: str, page_url: str) -> list[str]:
        lines = parse_route_links(source)
        if lines:
            return lines
        lines = parse_domains_config(source)
        if lines:
            return lines
        for src in _HOME_CONFIG_SRC_RE.findall(source):
            config_url = urljoin(page_url, unescape(src))
            try:
                config = self._fetch_direct(config_url)
            except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
                LOG.warning('线路配置请求失败 %s: %s', config_url, exc)
                continue
            lines = parse_domains_config(config)
            if lines:
                return lines
        # The Next.js homecoming page fetches its domains from the site API.
        config_url = urljoin(page_url, '/api/public/config')
        try:
            payload = self._fetch_direct(config_url)
        except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
            LOG.debug('回家页配置请求失败 %s: %s', config_url, exc)
            return []
        return parse_public_config(payload)


def _site_time(value: object) -> str:
    """Normalize an ISO timestamp to Beijing time ``YYYY-MM-DD HH:MM:SS``."""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        match = re.search(r'(20\d{2}-\d{2}-\d{2})', text)
        return match.group(1) if match else ''
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_SITE_TZ).strftime('%Y-%m-%d %H:%M:%S')


def _origin_flag(item: dict) -> bool | None:
    raw = item.get('is_original')
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip().lower() in ('1', 'true', 'yes')
    return bool(raw)


def _tags_of(item: dict) -> list[str]:
    raw = item.get('tags')
    tags: list[str] = []
    if isinstance(raw, list):
        for tag in raw:
            name = (str(tag.get('name') or '').strip()
                    if isinstance(tag, dict) else str(tag or '').strip())
            if name and name not in tags:
                tags.append(name)
    elif isinstance(raw, str):
        tags = [tag.strip() for tag in raw.split(',') if tag.strip()]
    return tags


def _build_album(item: dict, category: str, site_name: str) -> Album | None:
    """Build an album from one theater/ranking/detail JSON object."""
    album_id = str(item.get('id') or '').strip()
    title = str(item.get('title') or '').strip()
    cover = str(item.get('cover_url') or '').strip()
    if not album_id or not title or not cover:
        return None
    plot = str(item.get('description') or '').strip()
    tags = _tags_of(item)
    try:
        episode_count = max(1, int(item.get('episode_count') or 0))
    except (TypeError, ValueError):
        episode_count = 1
    try:
        latest = int(item.get('latest_episode_number') or 0)
    except (TypeError, ValueError):
        latest = 0
    if latest > episode_count:
        episode_count = latest
    ended = str(item.get('serial_status') or '').strip().lower() == 'completed'
    is_origin = _origin_flag(item)
    origin_site = site_name if is_origin else ''
    online_at = _site_time(item.get('published_at'))
    updated_at = (_site_time(item.get('updated_at'))
                  or _site_time(item.get('source_updated_at')))
    year = 0
    year_match = re.search(r'/(?:catalog-covers|upload)/(20\d{2})', cover)
    if year_match:
        year = int(year_match.group(1))
    elif online_at or updated_at:
        year = int((online_at or updated_at)[:4])
    return Album(album_id, category, title, plot, year, tags,
                 episode_count, ended, cover, site_name, origin_site,
                 online_at=online_at, updated_at=updated_at)


class XiangJiaoAI(IAiShortVideoSite):
    """香蕉短剧 (xjai7.com) adapter.

    Different platform from ``hg-*``: album IDs are UUIDs, discovery uses the
    ``/api/theater`` cursor API per genre category, and playback needs a guest
    session token before ``/api/playback/sessions`` returns an HLS manifest.
    """

    NAME = 'xiangjiao'
    BASE_URL = 'https://xjai7.com'
    STUDIO = '香蕉短剧'
    # Many albums on this site; a shorter interval keeps the first poster
    # warm-up pass reasonable while still spacing requests out.
    REQUEST_INTERVAL = 1.0
    TIMEOUT = 30
    LINE_PAGES = ('https://80ja.com/', 'https://xjai7.com/homecoming')
    # Genre categories from /api/categories (sort_order as returned by the
    # site).  Every category shares one media library folder.
    CATEGORIES = (
        Category('明星换脸', 'b3ac5e5e-e9c7-4c8e-8e3a-aa05bc992555', 'AI短剧'),
        Category('影视魔改', '752db96d-909b-43bd-b351-66080e3c60c7', 'AI短剧'),
        Category('动漫游戏', 'b122f913-beda-459b-8e29-34a09f5c0ef3', 'AI短剧'),
        Category('家庭乱伦', '9f36b801-2a20-4c60-a88a-8ec6cef7e639', 'AI短剧'),
        Category('穿越重生', '5f334314-cfdd-40e6-b1f6-1b4eb1667646', 'AI短剧'),
        Category('系统异能', 'b895ba5a-f8be-439d-9844-3150fff05880', 'AI短剧'),
        Category('仙侠修真', '7ed80c5d-fdee-4547-b600-23043dfae566', 'AI短剧'),
        Category('韩漫改编', 'd3e4587f-6bc1-463c-a3e1-7eb9af398e28', 'AI短剧'),
        Category('3D漫画', '74e03228-4d5e-474b-85c9-fe14817b43b7', 'AI短剧'),
        Category('都市情感', '72a39a09-a821-49fc-82b3-f4cc78680942', 'AI短剧'),
        Category('古装权谋', 'cdef9da2-c248-46db-b20e-f273d34f8dd6', 'AI短剧'),
        Category('灵异奇幻', '421ddab7-af03-4881-82c8-e75ed4ee6b43', 'AI短剧'),
        Category('同性题材', '1db55d3d-7fd3-40af-aa3d-8ee2868a317c', 'AI短剧'),
        Category('性转伪娘', '0407f2a8-2366-4ee4-b32e-44844451d309', 'AI短剧'),
        Category('婚姻背叛', '5fdf214a-2326-4683-b8c2-05260aff3bf8', 'AI短剧'),
        Category('支配调教', 'c6577ce8-98de-4fc4-a0eb-2500d4bcee75', 'AI短剧'),
        Category('偷拍偷窥', '34f859cf-cb80-44c6-b5e5-6dd7605c8ae0', 'AI短剧'),
        Category('公共露出', '02ee268d-1737-4c44-9138-fbb1efb1a30c', 'AI短剧'),
        Category('悬疑冒险', '428adc45-d4b1-4c3b-9ef6-07a542de30ac', 'AI短剧'),
        Category('乡村艳情', 'b185717c-670a-4157-9622-e92b87ff41d4', 'AI短剧'),
        Category('校园青春', 'be183a2b-7c8d-40f8-8077-3f33df80bb10', 'AI短剧'),
        Category('都市职场', '678310ac-ce4f-415d-ba98-fcabac7238d0', 'AI短剧'),
        Category('医疗情色', 'ddd0f194-64b0-44cb-a4ff-3236e6c1f478', 'AI短剧'),
        Category('科幻末世', 'af7702cf-cef7-41bf-a88d-45f70e0292c8', 'AI短剧'),
        Category('人妻熟女', 'ad1d54be-e1d2-47bd-9aa3-185c5872acbe', 'AI短剧'),
        Category('多人派对', '45cc019a-f7fe-496c-a579-df2a57ec77ff', 'AI短剧'),
        Category('情色写真', '89631e80-e59d-4151-a525-6aacafffbcd9', 'AI短剧'),
        Category('日常艳遇', 'd699c7a3-43c5-4e3e-b1fa-660514965a01', 'AI短剧'),
        Category('原创短剧', '9f545357-72a3-4764-8618-3cabe529f554', 'AI短剧'),
    )
    CATEGORY_PAGE_SIZE = 100
    MAX_CATEGORY_PAGES = 100

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for attr in ('NAME', 'BASE_URL', 'STUDIO'):
            if not getattr(cls, attr, ''):
                raise TypeError(f'{cls.__name__} must define {attr}')
        if not getattr(cls, 'CATEGORIES', ()):
            raise TypeError(f'{cls.__name__} must define CATEGORIES')

    def __init__(self):
        self.client = _XiangJiaoClient(
            self.BASE_URL,
            self.REQUEST_INTERVAL,
            self.TIMEOUT,
            line_pages=self.LINE_PAGES,
            use_playback_api=False,
        )
        self._episode_cache: dict[str, tuple[float, dict[int, dict]]] = {}
        self._guest_token = ''
        self._guest_expires = 0.0
        self._device_id = str(uuid.uuid4())

    @classmethod
    def from_config(cls, config: dict) -> XiangJiaoAI:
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

    def _request_json(self, method: str, path: str, *,
                      body: dict | None = None,
                      headers: dict | None = None) -> dict:
        data = None
        merged = {'Accept': 'application/json'}
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            merged['Content-Type'] = 'application/json'
        merged.update(headers or {})
        raw = self.client._request(method, path, data=data, headers=merged,
                                   failover_4xx=False)
        return json.loads(raw)

    def discover(self, category: Category) -> list[AlbumRef]:
        return [ref for page in self.discover_pages(category) for ref in page]

    def discover_pages(self, category: Category) -> Iterator[list[AlbumRef]]:
        """Page through /api/theater for one genre category (cursor based)."""
        seen: set[str] = set()
        cursor = ''
        page = 0
        while page < self.MAX_CATEGORY_PAGES:
            params = {'category_id': category.path,
                      'limit': self.CATEGORY_PAGE_SIZE}
            if cursor:
                params['cursor'] = cursor
            payload = self._request_json(
                'GET', '/api/theater?' + urlencode(params))
            data = payload.get('data')
            if isinstance(data, list):
                items, next_cursor = data, ''
            elif isinstance(data, dict):
                items = data.get('items') or []
                next_cursor = str(data.get('next_cursor') or '')
            else:
                items, next_cursor = [], ''
            page += 1
            fresh: list[AlbumRef] = []
            with_metadata = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                album_id = str(item.get('id') or '').strip()
                if not album_id or album_id in seen:
                    continue
                seen.add(album_id)
                is_origin = _origin_flag(item)
                album = _build_album(item, category.name, self.NAME)
                if album is not None:
                    with_metadata += 1
                fresh.append(AlbumRef(album_id, is_origin, album))
            LOG.info('分类=%s 第 %d 页: 解析出 %d 部（%d 部可直接使用榜单数据，%d 部需抓详情页）',
                     category.name, page, len(items), with_metadata,
                     len(fresh) - with_metadata)
            if fresh:
                yield fresh
            if not items or not fresh or not next_cursor:
                break
            cursor = next_cursor
        else:
            LOG.warning('category=%s hit the %d-page cap, results may be incomplete',
                        category.name, self.MAX_CATEGORY_PAGES)

    def fetch_album(self, album_id: int | str, category: Category, *,
                    is_origin: bool | None = None) -> Album:
        album_key = str(album_id)
        LOG.info('album=%s 抓取详情 /api/dramas/%s', album_key, album_key)
        payload = self._request_json(
            'GET', f'/api/dramas/{quote(album_key, safe="")}')
        data = payload.get('data')
        if not isinstance(data, dict):
            raise ValueError(f'album {album_key}: detail api returned no data')
        album = _build_album(data, category.name, self.NAME)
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
                LOG.warning('album=%s 封面来源 %s 失败: %s', album_id, source, exc)
        raise RuntimeError('; '.join(errors) or 'no cover source available')

    def _detail_cover(self, album_id: int | str) -> str:
        album_key = str(album_id)
        payload = self._request_json(
            'GET', f'/api/dramas/{quote(album_key, safe="")}')
        data = payload.get('data') or {}
        return str(data.get('cover_url') or '').strip()

    def _episodes(self, album_id: int | str) -> dict[int, dict]:
        album_key = str(album_id)
        now = time.monotonic()
        cached = self._episode_cache.get(album_key)
        if cached and now - cached[0] < 300:
            return cached[1]
        payload = self._request_json(
            'GET', f'/api/dramas/{quote(album_key, safe="")}/episodes')
        rows = payload.get('data')
        episodes: dict[int, dict] = {}
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                try:
                    number = int(row.get('episode_number') or 0)
                except (TypeError, ValueError):
                    number = 0
                if number <= 0:
                    number = index + 1
                episodes.setdefault(number, row)
        self._episode_cache[album_key] = (now, episodes)
        return episodes

    def _access_token(self, *, force: bool = False) -> str:
        if (not force and self._guest_token
                and time.time() < self._guest_expires - 60):
            return self._guest_token
        payload = self._request_json(
            'POST', '/api/guest-sessions',
            body={'device_id': self._device_id},
            headers={'Idempotency-Key': str(uuid.uuid4())})
        data = payload.get('data') or {}
        token = str(data.get('access_token') or '').strip()
        if not token:
            raise RuntimeError('guest session response has no access_token')
        expires = data.get('expires_at')
        expiry = time.time() + 3600
        if isinstance(expires, str) and expires:
            try:
                expiry = datetime.fromisoformat(
                    expires.replace('Z', '+00:00')).timestamp()
            except ValueError:
                pass
        self._guest_token = token
        self._guest_expires = expiry
        return token

    @staticmethod
    def _error_message(exc: HTTPError) -> str:
        try:
            detail = exc.read().decode('utf-8', errors='replace')
        except Exception:
            detail = ''
        try:
            parsed = json.loads(detail)
        except (TypeError, ValueError):
            return detail.strip()
        if isinstance(parsed, dict):
            error = parsed.get('error')
            if isinstance(error, dict):
                code = str(error.get('code') or '').strip()
                text = str(error.get('message') or '').strip()
                return ' '.join(part for part in (code, text) if part)
            if parsed.get('message'):
                return str(parsed.get('message'))
        return detail.strip()

    def _playback_manifest(self, episode_id: str) -> str:
        for attempt in (1, 2):
            token = self._access_token(force=attempt > 1)
            try:
                payload = self._request_json(
                    'POST', '/api/playback/sessions',
                    body={'episode_id': episode_id},
                    headers={'Authorization': f'Bearer {token}',
                             'Idempotency-Key': str(uuid.uuid4())})
            except HTTPError as exc:
                if exc.code == 401 and attempt == 1:
                    LOG.info('播放令牌已失效，重新创建访客会话')
                    continue
                message = self._error_message(exc)
                raise RuntimeError(
                    f'HTTP {exc.code} {message}'.strip()) from exc
            data = payload.get('data') or {}
            manifest = str((data.get('media') or {}).get('manifest_url') or '').strip()
            if not manifest:
                raise RuntimeError('playback session returned no manifest_url')
            return manifest
        raise RuntimeError('playback session failed')

    def locked_episodes(self, album_id: int | str) -> dict[int, str]:
        locked: dict[int, str] = {}
        for number, row in self._episodes(album_id).items():
            commerce = row.get('commerce') or {}
            if commerce.get('can_play') is False:
                reason = str(commerce.get('reason') or 'purchase_required').strip()
                locked[number] = reason
        return locked

    def download_episode(self, album_id: int | str, episode: int,
                         destination: Path, *,
                         minimum_duration: float = 3.0,
                         timeout: float | None = 1800.0) -> dict:
        episodes = self._episodes(album_id)
        row = episodes.get(int(episode))
        if row is None:
            raise RuntimeError(
                f'episode {episode} not found for album {album_id}')
        commerce = row.get('commerce') or {}
        if commerce.get('can_play') is False:
            reason = str(commerce.get('reason') or 'purchase_required').strip()
            raise EpisodeLockedError(
                f'episode {episode} is locked ({reason})')
        episode_id = str(row.get('id') or '').strip()
        if not episode_id:
            raise RuntimeError(
                f'episode {episode} not found: missing episode id')
        manifest = self._playback_manifest(episode_id)
        return download_hls(
            manifest, destination, self.client.base_url + '/',
            minimum_duration, timeout=timeout,
            user_agent=self.client.user_agent)
