from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode

from ...core import Album
from ...cover import write_image
from ...download import download_hls
from ..base import AlbumRef, Category, IAiShortVideoSite
from .client import HgClient
from .cover import decode_cover
from .parser import parse_category_panel, parse_detail_html, parse_list_item

LOG = logging.getLogger(__name__)


def _origin_flag(item: dict) -> bool | None:
    """Read the ``is_original`` flag of one ranking item.

    Returns ``None`` when the API omits it, so the detail page decides.
    """
    raw = item.get('is_original')
    if raw is None:
        return None
    try:
        return bool(int(raw))
    except (TypeError, ValueError):
        return None


class HgPlatformSite(IAiShortVideoSite):
    """Shared implementation for sites running the ``hg-*`` drama platform.

    All site-specific data is static on the subclass: endpoint, mirror-line
    pages, categories and discovery mode.  The sync pipeline never reads it
    from config.json.
    """

    # Subclasses must provide these.
    NAME = ''
    BASE_URL = ''
    STUDIO = ''
    LINE_PAGES: tuple[str, ...] = ()
    CATEGORIES: tuple[Category, ...] = ()

    # Optional platform capabilities.
    REQUEST_INTERVAL = 2.0
    TIMEOUT = 30
    # Badge values on the detail page that mark an original production.
    ORIGIN_BADGES: tuple[str, ...] = ('原创',)
    # When set, discovery uses this JSON endpoint with ``{slug}`` substituted;
    # otherwise the category HTML panels are scraped.
    CATEGORY_API: str | None = None
    # Ordering used by the category API.  ``latest`` matches the ordering of
    # the HTML ``latest`` panel; ``hot_window`` is the hot ranking.
    CATEGORY_SORT = 'hot_window'
    # The API accepts up to 100 items per page on both sites; larger pages
    # mean fewer ranking requests.
    CATEGORY_PAGE_SIZE = 100
    # Newer mirrors serve POST .../episodes/<ep>/playback; older ones (51hub)
    # only implement the legacy GET .../play?ep= endpoint.
    USE_PLAYBACK_API = True

    MAX_CATEGORY_PAGES = 100

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for attr in ('NAME', 'BASE_URL', 'STUDIO'):
            if not getattr(cls, attr, ''):
                raise TypeError(f'{cls.__name__} must define {attr}')
        if not getattr(cls, 'CATEGORIES', ()):
            raise TypeError(f'{cls.__name__} must define CATEGORIES')

    def __init__(self):
        self.client = HgClient(
            self.BASE_URL,
            self.REQUEST_INTERVAL,
            self.TIMEOUT,
            line_pages=self.LINE_PAGES,
            use_playback_api=self.USE_PLAYBACK_API,
        )

    @classmethod
    def from_config(cls, config: dict) -> HgPlatformSite:
        # Site details are static; config only selects the implementation.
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
        if not self.CATEGORY_API:
            yield from self._iter_html(category)
            return
        try:
            yield from self._iter_api(category)
            return
        except Exception as exc:
            # A mirror may not implement the JSON endpoint (older 黄果
            # mirrors answer 404).  The HTML panel stays as a fallback so a
            # discovery task never ends up empty.  Duplicate albums are
            # filtered downstream by ID.
            LOG.warning('站点=%s 分类=%s 榜单接口失败，回退 HTML 面板: %s',
                        self.NAME, category.name, exc)
        yield from self._iter_html(category)

    def _iter_api(self, category: Category) -> Iterator[list[AlbumRef]]:
        """Page through the category JSON API (ordering via CATEGORY_SORT)."""
        slug = category.path.strip('/')
        path = self.CATEGORY_API.format(slug=slug)
        seen: set[int] = set()
        page = 1
        pages = 0
        while page <= self.MAX_CATEGORY_PAGES:
            # is_original=0 returns the regular list (originals included);
            # is_original=1 would return originals only.
            payload = json.loads(self.client.get_text(
                f'{path}?sort={self.CATEGORY_SORT}&is_original=0'
                f'&size={self.CATEGORY_PAGE_SIZE}&page={page}'))
            if payload.get('status') != 1:
                raise RuntimeError(
                    payload.get('msg') or f'{category.name} category api failed')
            data = payload.get('data') or {}
            items = data.get('items') or []
            pagination = data.get('pagination') or {}
            pages = int(pagination.get('pages') or 0)
            fresh: list[AlbumRef] = []
            with_metadata = 0
            for item in items:
                album_id = int(item.get('id') or 0)
                if album_id and album_id not in seen:
                    seen.add(album_id)
                    is_origin = _origin_flag(item)
                    # The list item already contains every field the detail
                    # page supplies; carrying it lets the pipeline skip the
                    # per-album detail request.  When the API omits the origin
                    # flag, keep ``album=None`` so the detail page badge still
                    # decides origin (the documented fallback).  Items missing
                    # required fields also fall back to the page.
                    album = None
                    if is_origin is not None:
                        album = parse_list_item(item, category.name, self.NAME,
                                                is_origin=is_origin)
                    if album is not None:
                        with_metadata += 1
                    fresh.append(AlbumRef(album_id, is_origin, album))
            LOG.info('分类=%s 第 %d/%s 页: 解析出 %d 部（%d 部可直接使用榜单数据，%d 部需抓详情页）',
                     category.name, page, pages or '?', len(items),
                     with_metadata, len(fresh) - with_metadata)
            if fresh:
                yield fresh
            if not items or not fresh:
                # Either the last page was reached or a mirror ignored the
                # page parameter and re-served page 1; stop instead of
                # crawling to the page cap.
                if items:
                    LOG.info('category=%s page %d returned no new albums, stopping pagination',
                             category.name, page)
                break
            if pages and page >= pages:
                break
            page += 1
        else:
            LOG.warning('category=%s hit the %d-page cap, results may be incomplete',
                        category.name, self.MAX_CATEGORY_PAGES)

    def _iter_html(self, category: Category) -> Iterator[list[AlbumRef]]:
        """Page through the category page's ``latest`` panel."""
        page = 1
        known_total: int | None = None
        seen: set[int] = set()
        while page <= self.MAX_CATEGORY_PAGES:
            path = category.path if page == 1 else category.path.rstrip('/') + f'/{page}/'
            try:
                html = self.client.get_text(path)
            except HTTPError as exc:
                # The site returns 404 for pages past the last one. Treat
                # that as the end of pagination instead of failing the
                # whole sync (which left the state DB empty).
                if exc.code == 404 and page > 1:
                    LOG.info('category=%s page %d not found, stopping pagination',
                             category.name, page)
                    break
                raise
            ids, page_total, has_next = parse_category_panel(html)
            LOG.info('分类=%s 第 %d 页: 解析出 %d 部', category.name, page, len(ids))
            if page_total is not None:
                known_total = page_total
            fresh = [i for i in ids if i not in seen]
            seen.update(fresh)
            if fresh:
                # The HTML panel does not expose an origin flag; the detail
                # page badge decides (``is_origin=None``).
                yield [AlbumRef(album_id) for album_id in fresh]
            if not fresh:
                # The site ignored our page number and re-served the same
                # content; stop to avoid looping forever.
                break
            if has_next is False:
                LOG.info('category=%s page %d is the last page, stopping pagination',
                         category.name, page)
                break
            if known_total is not None and len(seen) >= known_total:
                break
            page += 1
        else:
            LOG.warning('category=%s hit the %d-page cap, results may be incomplete',
                        category.name, self.MAX_CATEGORY_PAGES)

    def search_albums(self, keyword: str) -> list[AlbumRef]:
        """Search albums by title through the platform's JSON search API."""
        keyword = (keyword or '').strip()
        if not keyword:
            return []
        try:
            raw = self.client.get_text('/api/search?' + urlencode({'q': keyword}))
        except Exception as exc:
            LOG.warning('站点=%s 搜索失败 %s: %s', self.NAME, keyword, exc)
            return []
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(payload, dict) or payload.get('status') != 1:
            return []
        data = payload.get('data')
        items = data.get('items') if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        category = self.categories[0]
        refs: list[AlbumRef] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                album_id = int(item.get('id') or 0)
            except (TypeError, ValueError):
                album_id = 0
            if not album_id:
                continue
            is_origin = _origin_flag(item)
            album = None
            if is_origin is not None:
                album = parse_list_item(item, category.name, self.NAME,
                                        is_origin=is_origin)
            title = str(item.get('title') or '').strip()
            refs.append(AlbumRef(album_id, is_origin, album, title=title))
        return refs

    def fetch_album(self, album_id: int, category: Category, *,
                    is_origin: bool | None = None) -> Album:
        LOG.info('album=%s 抓取详情页 /video/%s/', album_id, album_id)
        html = self.client.get_text(f'/video/{album_id}/')
        return parse_detail_html(album_id, category.name, html, self.NAME,
                                 self.ORIGIN_BADGES, is_origin=is_origin)

    def save_cover(self, album_id: int, destination: Path,
                   fallback_url: str = '') -> str:
        # Two independent sources.  The ranking item / detail page usually
        # provides a plain cover URL; try it first because it needs no extra
        # POST.  The API cover is the fallback; ``decode_cover`` handles both
        # plain and AES-encrypted payloads, so either source is safe.
        errors: list[str] = []
        for source, url in (('cover', fallback_url), ('api', '')):
            try:
                if source == 'api':
                    url = self.client.cover_url(album_id)
                if not url:
                    continue
                write_image(decode_cover(self.client.get_bytes(url)), destination)
                return source
            except Exception as exc:
                errors.append(f'{source}: {exc}')
                LOG.warning('album=%s 封面来源 %s 失败: %s', album_id, source, exc)
        raise RuntimeError('; '.join(errors) or 'no cover source available')

    def download_episode(self, album_id: int, episode: int, destination: Path,
                         *, minimum_duration: float = 3.0,
                         timeout: float | None = 1800.0) -> dict:
        url = self.client.play_url(album_id, episode)
        return download_hls(
            url, destination, self.client.base_url + '/',
            minimum_duration, timeout=timeout,
            user_agent=self.client.user_agent)
