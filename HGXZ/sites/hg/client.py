from __future__ import annotations

import json
import logging
import random
import re
import time
from html import unescape
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from ...util import display_url

LOG = logging.getLogger(__name__)

# A line that was caught serving the wrong episode is skipped for this long
# before being tried again.  Line hostnames are re-resolved on every task, so
# the cache only ever applies within one run; the timeout just keeps a mirror
# that was fixed mid-run from staying blacklisted forever.
UNTRUSTED_LINE_RECHECK_SECONDS = 6 * 3600.0

# A request that takes longer than this is worth calling out: it usually means
# a dead proxy, DNS pollution, or a CDN that stopped responding.
SLOW_REQUEST_SECONDS = 8.0

# Each site implementation supplies the pages that list its mirror "lines"
# (线路 01/02/03).  They are resolved before every task: the first line becomes
# the primary host, the rest (plus the configured base_url) are failover
# candidates.
LINE_PAGE_TIMEOUT = 10.0
LINE_TEXT_RE = re.compile(r'线路\s*0?([1-9]\d*)')
LINE_TAG_RE = re.compile(r'<(a|option|button)\b([^>]*)>(.*?)</\1\s*>',
                         re.IGNORECASE | re.DOTALL)
# Some home pages render each mirror as an <article> whose label and URL live
# in sibling elements instead of inside the anchor.
LINE_ARTICLE_RE = re.compile(r'<article\b([^>]*)>(.*?)</article\s*>',
                             re.IGNORECASE | re.DOTALL)
# Newer line pages are JavaScript apps: the HTML only carries a
# <meta name="redirect-config-url"> pointer, and the line list is loaded as
# JSON after the page renders.  Fetch that document when the markup itself
# contains no line links.
REDIRECT_CONFIG_META_RE = re.compile(r'<meta\b[^>]*>', re.IGNORECASE)


def _attr(attrs: str, name: str) -> str:
    match = re.search(
        rf'(?:^|\s){re.escape(name)}\s*=\s*'
        r'(?:"([^"]*)"|\'([^\']*)\'|([^\s>"\']+))',
        attrs, re.IGNORECASE)
    if not match:
        return ''
    return next((value for value in match.groups() if value is not None), '')


def _clean_line_url(raw: str) -> str:
    value = unescape(raw or '').strip()
    if not value or value.startswith(('#', 'javascript:', 'mailto:', 'data:')):
        return ''
    parts = urlsplit(value)
    if not parts.scheme and parts.query:
        # A line link may be a redirect such as /jump?url=https%3A%2F%2F...
        for key in ('url', 'u', 'link', 'target', 'domain', 'redirect'):
            target = (parse_qs(parts.query).get(key) or [''])[0].strip()
            if target.startswith(('http://', 'https://')):
                value = target
                parts = urlsplit(value)
                break
    if value.startswith('//'):
        value = 'https:' + value
        parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return ''
    return value.rstrip('/')


def parse_line_urls(source: str) -> list[str]:
    """Extract 「线路 01/02/03」 mirror URLs, ordered by line number."""
    found: dict[int, str] = {}

    def remember(number: int, url: str) -> None:
        if number not in found and url:
            found[number] = url

    for match in LINE_TAG_RE.finditer(source):
        attrs, inner = match.group(2), match.group(3)
        label = unescape(re.sub(r'<[^>]+>', ' ', inner))
        number_match = LINE_TEXT_RE.search(label)
        if not number_match:
            # Some templates keep the label in an attribute instead of text.
            number_match = LINE_TEXT_RE.search(
                unescape(_attr(attrs, 'title') or _attr(attrs, 'aria-label')))
        if not number_match:
            continue
        url = ''
        for name in ('href', 'data-href', 'data-url', 'data-domain',
                     'data-link', 'value'):
            url = _clean_line_url(_attr(attrs, name))
            if url:
                break
        if not url:
            inline = re.search(r'https?://[^\s"\'<>]+', attrs, re.IGNORECASE)
            url = _clean_line_url(inline.group(0)) if inline else ''
        remember(int(number_match.group(1)), url)

    if not found:
        for match in LINE_ARTICLE_RE.finditer(source):
            inner = match.group(2)
            number_match = LINE_TEXT_RE.search(
                unescape(re.sub(r'<[^>]+>', ' ', inner)))
            if not number_match:
                continue
            url = ''
            href = re.search(r'href=["\']([^"\']+)["\']', inner, re.IGNORECASE)
            if href:
                url = _clean_line_url(href.group(1))
            if not url:
                domain = re.search(
                    r'class=["\'][^"\']*(?:line__domain|domain)[^"\']*["\'][^>]*>\s*([^<\s]+)',
                    inner, re.IGNORECASE)
                if domain:
                    url = _clean_line_url(domain.group(1))
            remember(int(number_match.group(1)), url)

    if not found:
        # Last resort: plain text such as "线路 01 https://..." (or reversed).
        for pattern, number_group, url_group in (
            (r'线路\s*0?([1-9]\d*)[^0-9]{0,160}?(https?://[^\s"\'<>]+)', 1, 2),
            (r'(https?://[^\s"\'<>]+)[^0-9]{0,160}?线路\s*0?([1-9]\d*)', 2, 1),
        ):
            for match in re.finditer(pattern, source, re.IGNORECASE):
                remember(int(match.group(number_group)),
                         _clean_line_url(match.group(url_group)))

    return [found[number] for number in sorted(found)]


def parse_redirect_config_url(source: str, page_url: str) -> str:
    """Return the absolute redirect-config JSON URL declared by a line page."""
    for match in REDIRECT_CONFIG_META_RE.finditer(source):
        tag = match.group(0)
        if (_attr(tag, 'name') or '').strip().lower() != 'redirect-config-url':
            continue
        content = _attr(tag, 'content').strip()
        if content:
            return urljoin(page_url, content)
    return ''


def parse_redirect_config(payload: str) -> list[str]:
    """Extract ordered line URLs from a redirect-config JSON document.

    The dynamic line page renders ``data.domain`` as 线路 01/02/03 and only
    switches to ``data.backup_domain`` when a primary line is unreachable, so
    primary lines come first and backups are appended as extra failover
    candidates.
    """
    try:
        document = json.loads(payload)
    except (TypeError, ValueError):
        return []
    if not isinstance(document, dict) or document.get('status') != 1:
        return []
    body = document.get('data')
    if not isinstance(body, dict):
        return []

    def collect(rows: object) -> tuple[list[str], list[str]]:
        numbered: dict[int, str] = {}
        unnamed: list[str] = []
        if not isinstance(rows, list):
            return [], []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = _clean_line_url(str(row.get('value') or ''))
            if not url:
                continue
            number = LINE_TEXT_RE.search(unescape(str(row.get('name') or '')))
            if number:
                numbered.setdefault(int(number.group(1)), url)
            elif url not in unnamed:
                unnamed.append(url)
        return [numbered[n] for n in sorted(numbered)], unnamed

    primary = body.get('domain') or body.get('display_domain')
    primary_numbered, primary_unnamed = collect(primary)
    backup_numbered, backup_unnamed = collect(body.get('backup_domain'))
    return list(dict.fromkeys(
        [*primary_numbered, *primary_unnamed,
         *backup_numbered, *backup_unnamed]))


class HgClient:
    """HTTP client shared by every ``hg-*`` platform site.

    Handles line resolution/failover, throttled requests, playback URLs and
    cover URLs.  Site-specific values (base URL, line pages, playback API
    support) are passed in by the site implementation.
    """

    def __init__(
        self,
        base_url: str,
        request_interval: float = 2.0,
        timeout: int = 30,
        *,
        line_pages: tuple[str, ...] = (),
        use_playback_api: bool = True,
    ):
        self.configured_base_url = (base_url or '').rstrip('/')
        if not self.configured_base_url:
            raise ValueError('at least one site base URL is required')
        self.base_urls = [self.configured_base_url]
        self.base_url = self.configured_base_url
        self.request_interval = request_interval
        self.timeout = timeout
        self.line_pages = line_pages
        self.use_playback_api = use_playback_api
        self.last_request = 0.0
        self.user_agent = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36'
        self._backup_requests = 0
        # Hosts caught answering with the wrong episode.  Keyed by URL so the
        # check survives line re-resolution, which reorders this list.
        self._untrusted: dict[str, float] = {}

    def _throttle(self) -> None:
        wait = self.request_interval - (time.monotonic() - self.last_request)
        if wait > 0:
            wait += random.uniform(0, min(0.25, self.request_interval / 4))
            LOG.debug('请求限速: 等待 %.2f 秒', wait)
            time.sleep(wait)

    def _fetch_direct(self, url: str) -> str:
        """Fetch a line-list page without going through the line failover."""
        self._throttle()
        req = Request(url, headers={'User-Agent': self.user_agent,
                                    'Referer': url})
        try:
            with urlopen(req, timeout=min(self.timeout, LINE_PAGE_TIMEOUT)) as response:
                charset = response.headers.get_content_charset() or 'utf-8'
                body = response.read()
        finally:
            self.last_request = time.monotonic()
        return body.decode(charset, errors='replace')

    def _redirect_config_lines(self, source: str, page_url: str) -> list[str]:
        """Resolve lines from a JS-rendered line page's config endpoint."""
        endpoint = parse_redirect_config_url(source, page_url)
        if not endpoint:
            return []
        try:
            payload = self._fetch_direct(endpoint)
        except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
            LOG.warning('线路配置请求失败 %s: %s', endpoint, exc)
            return []
        lines = parse_redirect_config(payload)
        if not lines:
            LOG.warning('线路配置未解析到线路: %s', endpoint)
        return lines

    def refresh_lines(self) -> list[str]:
        """Resolve 线路 01/02/03 before a task and make the first one primary.

        The remaining lines and the configured base_url stay in ``base_urls``
        as failover candidates.  When neither page yields a line, the
        configured base_url keeps being used.
        """
        lines: list[str] = []
        # Line hostnames are freshly resolved every task, so a previous task's
        # blacklist must not silence a line that has since been fixed.
        self._untrusted.clear()
        for page in self.line_pages:
            try:
                source = self._fetch_direct(page)
            except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as exc:
                LOG.warning('线路页请求失败 %s: %s', page, exc)
                continue
            parsed = parse_line_urls(source)
            if not parsed:
                # The page may render its line list from a config endpoint
                # after loading, leaving the raw HTML without any line links.
                parsed = self._redirect_config_lines(source, page)
                if parsed:
                    LOG.info('线路页为动态加载，已从线路配置解析: %s', page)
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

    def _candidates(self, is_absolute: bool) -> list[str | None]:
        if is_absolute:
            return [None]
        candidates = [self.base_url, *[url for url in self.base_urls if url != self.base_url]]
        if self.base_url != self.base_urls[0]:
            # After a failover, probe the primary host now and then so a
            # transient outage does not pin us to a backup forever.
            self._backup_requests += 1
            if self._backup_requests >= 20:
                self._backup_requests = 0
                candidates = [self.base_urls[0], self.base_url, *[url for url in self.base_urls if url not in (self.base_urls[0], self.base_url)]]
        return candidates

    def _request(self, method: str, path: str, *, data: bytes | None = None,
                 headers: dict | None = None, failover_4xx: bool = True) -> bytes:
        self._throttle()
        is_absolute = path.startswith('http')
        candidates = self._candidates(is_absolute)
        last_error: Exception | None = None
        try:
            for index, candidate in enumerate(candidates):
                url = path if is_absolute else candidate + path
                referer = self.base_url + '/' if is_absolute else candidate + '/'
                request_headers = {'User-Agent': self.user_agent, 'Referer': referer}
                request_headers.update(headers or {})
                req = Request(url, method=method, data=data, headers=request_headers)
                label = display_url(url)
                if index:
                    LOG.info('%s %s 请求中 (备用线路 %d/%d)', method, label,
                             index + 1, len(candidates))
                else:
                    LOG.info('%s %s 请求中', method, label)
                started = time.monotonic()
                try:
                    with urlopen(req, timeout=self.timeout) as response:
                        body = response.read()
                        status = getattr(response, 'status', None)
                    elapsed = time.monotonic() - started
                    LOG.info('%s %s -> %s, %d 字节, 用时 %.2f 秒',
                             method, label, status, len(body), elapsed)
                    if elapsed >= SLOW_REQUEST_SECONDS:
                        LOG.warning('%s %s 响应较慢: 用时 %.1f 秒', method, label, elapsed)
                    if candidate and candidate != self.base_url:
                        LOG.warning('site base URL switched to: %s', candidate)
                        self.base_url = candidate
                        self._backup_requests = 0
                    return body
                except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as error:
                    elapsed = time.monotonic() - started
                    last_error = error
                    LOG.warning('%s %s 失败 (用时 %.2f 秒): %s', method, label, elapsed, error)
                    if is_absolute or index == len(candidates) - 1:
                        raise
                    if not failover_4xx and 400 <= error.code < 500:
                        # Application-level client errors (auth, payment,
                        # validation) are not a sign of a dead mirror line.
                        raise
                    LOG.warning('尝试下一个站点: %s', candidates[index + 1])
            raise last_error or RuntimeError('site request failed')
        finally:
            self.last_request = time.monotonic()

    def get_text(self, path: str) -> str:
        return self._request('GET', path).decode('utf-8', errors='replace')

    def get_bytes(self, url: str) -> bytes:
        return self._request('GET', url)

    def _request_from(self, host: str, method: str, path: str, *,
                      data: bytes | None = None,
                      headers: dict | None = None) -> bytes:
        """One attempt against one explicit host, with no automatic failover.

        :meth:`_request` picks a host on its own and cannot judge the payload,
        which is not enough for requests whose answer has to be checked before
        it is used.  Callers that validate the response drive the candidate
        list themselves and use this for each attempt.
        """
        self._throttle()
        url = host + path
        request_headers = {'User-Agent': self.user_agent, 'Referer': host + '/'}
        request_headers.update(headers or {})
        req = Request(url, method=method, data=data, headers=request_headers)
        label = display_url(url)
        LOG.info('%s %s 请求中', method, label)
        started = time.monotonic()
        try:
            with urlopen(req, timeout=self.timeout) as response:
                body = response.read()
                status = getattr(response, 'status', None)
        finally:
            self.last_request = time.monotonic()
        elapsed = time.monotonic() - started
        LOG.info('%s %s -> %s, %d 字节, 用时 %.2f 秒',
                 method, label, status, len(body), elapsed)
        if elapsed >= SLOW_REQUEST_SECONDS:
            LOG.warning('%s %s 响应较慢: 用时 %.1f 秒', method, label, elapsed)
        return body

    def _legacy_play_candidates(self) -> list[str]:
        """Every host to try, primary line first, each used at most once."""
        return [host for host in self._candidates(False) if host]

    @staticmethod
    def _answer_episode(payload: object) -> int | None:
        """Which episode a play response actually describes.

        ``None`` when the reply carries no episode number, which leaves the
        response usable but unverifiable.
        """
        if not isinstance(payload, dict) or payload.get('status') != 1:
            return None
        data = payload.get('data')
        if not isinstance(data, dict):
            return None
        try:
            return int(data.get('ep_num'))
        except (TypeError, ValueError):
            return None

    def _blacklist_line(self, host: str, episode: int, got: object) -> None:
        self._untrusted[host] = time.monotonic()
        LOG.warning('线路 %s 忽略了 ep=%s 参数（返回 ep_num=%s），本次任务改用其它线路',
                    display_url(host), episode, got)

    def _trusted_line(self, host: str) -> bool:
        marked = self._untrusted.get(host)
        if marked is None:
            return True
        return (time.monotonic() - marked) >= UNTRUSTED_LINE_RECHECK_SECONDS

    def play_url(self, album_id: int, episode: int) -> str:
        """Return the manifest for one episode, verified against the request.

        Several mirrors answer ``GET /api/videos/<id>/play?ep=N`` with HTTP 200
        and ``status=1`` while serving an episode they picked themselves, which
        silently writes the same file under every episode name.  A reply is
        therefore only accepted once it names the episode that was asked for,
        and a line that answers with the wrong one is dropped for this task.
        """
        if self.use_playback_api:
            url = self._playback_url(album_id, episode)
            if url:
                return url
        return self._legacy_play_url(album_id, episode)

    def _playback_url(self, album_id: int, episode: int) -> str:
        """Manifest from POST .../episodes/<ep>/playback, or '' if unusable."""
        try:
            raw = self._request(
                'POST',
                f'/api/videos/{int(album_id)}/episodes/{int(episode)}/playback',
                data=b'{}',
                headers={'Content-Type': 'application/json'},
            )
        except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as error:
            LOG.warning('playback endpoint failed (%s); falling back to legacy play endpoint', error)
            return ''
        try:
            payload = json.loads(raw)
        except ValueError as error:
            LOG.warning('playback endpoint returned unparsable JSON (%s)', error)
            return ''
        if payload.get('status') != 1:
            LOG.warning('playback endpoint returned status=%s msg=%s',
                        payload.get('status'), payload.get('msg'))
            return ''
        streams = (payload.get('data') or {}).get('streams') or {}
        url = (streams.get('main') or streams.get('hevc') or '').strip()
        if not url:
            LOG.warning('playback endpoint returned no stream URL')
            return ''
        got = self._answer_episode(payload)
        if got is not None and got != episode:
            LOG.warning('playback endpoint returned ep_num=%s for episode %s',
                        got, episode)
            return ''
        return url

    def _legacy_play_url(self, album_id: int, episode: int) -> str:
        """Manifest from the legacy play endpoint, walking trusted hosts."""
        path = (f'/api/videos/{int(album_id)}/play?'
                + urlencode({'ep': int(episode)}))
        candidates = self._legacy_play_candidates()
        trusted = [host for host in candidates if self._trusted_line(host)]
        skipped = [host for host in candidates if host not in trusted]
        if skipped:
            LOG.info('ep=%s 跳过已判定为不可信的线路: %s', episode,
                     ', '.join(display_url(host) for host in skipped))
        if not trusted:
            # Every line failed the check once already.  Trying them again beats
            # failing the episode: a mirror may have recovered, and a wrong but
            # valid file is still better than nothing.
            LOG.warning('ep=%s 所有线路都未通过校验，重试全部线路', episode)
            trusted = candidates
        errors: list[str] = []
        for host in trusted:
            try:
                raw = self._request_from(host, 'GET', path)
            except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as error:
                LOG.warning('%s ep=%s 播放接口失败: %s', display_url(host), episode, error)
                errors.append(str(error))
                continue
            try:
                payload = json.loads(raw)
            except ValueError as error:
                LOG.warning('%s ep=%s 播放接口返回非 JSON: %s',
                            display_url(host), episode, error)
                errors.append(f'invalid JSON: {error}')
                continue
            if payload.get('status') != 1:
                message = payload.get('msg') or 'play endpoint failed'
                LOG.warning('%s ep=%s status=%s: %s',
                            display_url(host), episode, payload.get('status'), message)
                errors.append(str(message))
                continue
            url = ((payload.get('data') or {}).get('video_url') or '').strip()
            if not url:
                LOG.warning('%s ep=%s 返回空 video_url', display_url(host), episode)
                errors.append('empty video_url')
                continue
            got = self._answer_episode(payload)
            if got is None:
                # No episode number to check; the URL is all we have.
                return url
            if got == episode:
                return url
            self._blacklist_line(host, episode, got)
            errors.append(f'ep_num={got} (asked {episode})')
        raise RuntimeError(
            f'no line served episode {episode} correctly; last answers: '
            + '; '.join(errors[-3:]))

    def cover_url(self, album_id: int) -> str:
        body = json.dumps({'items': [{'type': 'video', 'id': int(album_id)}]}, ensure_ascii=False).encode()
        raw = self._request('POST', '/api/media/covers', data=body, headers={'Content-Type': 'application/json'})
        payload = json.loads(raw)
        if payload.get('status') != 1:
            raise RuntimeError(payload.get('msg') or 'cover endpoint failed')
        return (((payload.get('data') or {}).get('covers') or {}).get(f'video:{int(album_id)}') or '').strip()
