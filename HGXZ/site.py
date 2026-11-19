from __future__ import annotations

import json
import logging
import random
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

LOG = logging.getLogger(__name__)

# A request that takes longer than this is worth calling out: it usually means
# a dead proxy, DNS pollution, or a CDN that stopped responding.
SLOW_REQUEST_SECONDS = 8.0


def display_url(url: str) -> str:
    """Host + path only: query strings can carry short-lived auth tokens."""
    parts = urlsplit(url)
    path = parts.path or '/'
    if len(path) > 120:
        path = path[:117] + '...'
    return f'{parts.scheme}://{parts.netloc}{path}'


class HuangguoClient:
    def __init__(
        self,
        base_url: str,
        request_interval: float = 2.0,
        timeout: int = 30,
        backup_urls: list[str] | None = None,
    ):
        urls = [base_url, *(backup_urls or [])]
        self.base_urls = list(dict.fromkeys(url.rstrip('/') for url in urls if url))
        if not self.base_urls:
            raise ValueError('at least one site base URL is required')
        self.base_url = self.base_urls[0]
        self.request_interval = request_interval
        self.timeout = timeout
        self.last_request = 0.0
        self.user_agent = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36'
        self._backup_requests = 0

    def _throttle(self) -> None:
        wait = self.request_interval - (time.monotonic() - self.last_request)
        if wait > 0:
            wait += random.uniform(0, min(0.25, self.request_interval / 4))
            LOG.debug('请求限速: 等待 %.2f 秒', wait)
            time.sleep(wait)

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

    def _request(self, method: str, path: str, *, data: bytes | None = None, headers: dict | None = None) -> bytes:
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
                    LOG.info('%s %s 请求中 (备用站点 %d/%d)', method, label,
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
                    LOG.warning('尝试下一个站点: %s', candidates[index + 1])
            raise last_error or RuntimeError('site request failed')
        finally:
            self.last_request = time.monotonic()

    def get_text(self, path: str) -> str:
        return self._request('GET', path).decode('utf-8', errors='replace')

    def get_bytes(self, url: str) -> bytes:
        return self._request('GET', url)

    def play_url(self, album_id: int, episode: int) -> str:
        # The site now serves the playable manifest from
        # POST /api/videos/<id>/episodes/<ep>/playback (data.streams.main).
        # The legacy GET /api/videos/<id>/play still answers status=1 but
        # responds with an empty video_url, so try the new endpoint first and
        # fall back to the old one for mirrors that have not switched yet.
        try:
            raw = self._request(
                'POST',
                f'/api/videos/{int(album_id)}/episodes/{int(episode)}/playback',
                data=b'{}',
                headers={'Content-Type': 'application/json'},
            )
            payload = json.loads(raw)
            if payload.get('status') == 1:
                streams = (payload.get('data') or {}).get('streams') or {}
                url = (streams.get('main') or streams.get('hevc') or '').strip()
                if url:
                    return url
            else:
                LOG.warning('playback endpoint returned status=%s msg=%s',
                            payload.get('status'), payload.get('msg'))
        except (HTTPError, URLError, TimeoutError, ConnectionError, OSError, ValueError) as error:
            LOG.warning('playback endpoint failed (%s); falling back to legacy play endpoint', error)
            
        raw = self._request('GET', f'/api/videos/{int(album_id)}/play?' + urlencode({'ep': int(episode)}))
        payload = json.loads(raw)
        if payload.get('status') != 1:
            raise RuntimeError(payload.get('msg') or 'play endpoint failed')
        url = ((payload.get('data') or {}).get('video_url') or '').strip()
        if not url:
            raise RuntimeError('empty video_url')
        return url

    def cover_url(self, album_id: int) -> str:
        body = json.dumps({'items': [{'type': 'video', 'id': int(album_id)}]}, ensure_ascii=False).encode()
        raw = self._request('POST', '/api/media/covers', data=body, headers={'Content-Type': 'application/json'})
        payload = json.loads(raw)
        if payload.get('status') != 1:
            raise RuntimeError(payload.get('msg') or 'cover endpoint failed')
        return (((payload.get('data') or {}).get('covers') or {}).get(f'video:{int(album_id)}') or '').strip()
