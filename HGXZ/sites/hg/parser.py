from __future__ import annotations

import json
import re
from html import unescape

from ...core import Album


def _pager_has_next(source: str) -> bool | None:
    """Whether the category pager offers a next page; None when unknown.

    A next page is an enabled ``<a>`` labelled 下一页 / rel="next". On the last
    page the site renders that arrow as a disabled ``<button>``. If neither is
    present, fall back to comparing the active page with ``data-pages``.
    """
    nav = re.search(r'<nav\b[^>]*class=["\'][^"\']*hg-pager[^"\']*["\'][^>]*>(.*?)</nav>',
                    source, re.IGNORECASE | re.DOTALL)
    if not nav:
        return None
    pager = nav.group(1)

    for match in re.finditer(r'<(?:a|button)\b[^>]*>', pager, re.IGNORECASE):
        tag = match.group(0)
        if not re.search(r'title=["\']下一页["\']|rel=["\']next["\']', tag, re.IGNORECASE):
            continue
        if tag.lower().startswith('<a'):
            return True
        if re.search(r'\bdisabled\b', tag, re.IGNORECASE):
            return False
        return None

    active = re.search(r'class=["\'][^"\']*\bis-active\b[^"\']*["\'][^>]*>\s*(\d+)', pager, re.IGNORECASE)
    pages = re.search(r'data-pages=["\'](\d+)["\']', pager, re.IGNORECASE)
    if active and pages:
        return int(active.group(1)) < int(pages.group(1))
    return None


def parse_category_panel(source: str) -> tuple[list[int], int | None, bool | None]:
    """Extract album IDs and the declared total from the 'latest' channel panel.

    The attribute order inside the panel tag is not guaranteed, so the total is
    looked up within the matched tag rather than relying on a fixed order.
    Returns ``total=None`` when the page does not declare one, and
    ``has_next=None`` when the pager does not make the next page detectable.
    """
    panel_start = re.search(r'<[^>]+data-channel-panel=["\']latest["\'][^>]*>', source, re.IGNORECASE)
    if not panel_start:
        return [], None, None
    tag_html = panel_start.group(0)
    tag_match = re.match(r'<\s*([a-zA-Z][\w:-]*)', tag_html)
    if not tag_match:
        return [], None, None
    tag = tag_match.group(1)
    total_match = re.search(r'data-panel-total=["\'](\d+)["\']', tag_html)
    total = int(total_match.group(1)) if total_match else None

    start = panel_start.end()
    depth = 1
    token_re = re.compile(rf'</?{re.escape(tag)}\b[^>]*>', re.IGNORECASE)
    end = len(source)
    for match in token_re.finditer(source, start):
        depth += -1 if match.group(0).startswith('</') else 1
        if depth == 0:
            end = match.start()
            break
    panel = source[start:end]
    seen: set[int] = set()
    result: list[int] = []
    # The site switched its album detail path from /detail/<id>/ to /video/<id>/
    # (old URLs redirect), so both forms are accepted.
    for raw in re.findall(r'href=["\']/(?:detail|video)/(\d+)/', panel, re.IGNORECASE):
        album_id = int(raw)
        if album_id not in seen:
            seen.add(album_id)
            result.append(album_id)

    return result, total, _pager_has_next(source)


def parse_list_item(item: dict, category: str, site_name: str, *,
                    is_origin: bool | None = None) -> Album | None:
    """Build an album from one category-API item.

    The ranking JSON already carries every field the detail page provided
    (title, description, cover, tags, episode count, finished state and the
    origin flag), so building an album here avoids one detail-page request per
    album.  Returns ``None`` when the item lacks the minimum fields, in which
    case the caller falls back to the detail page.
    """
    try:
        album_id = int(item.get('id') or 0)
    except (TypeError, ValueError):
        return None
    title = str(item.get('title') or '').strip()
    cover = str(item.get('cover') or '').strip()
    if not album_id or not title or not cover:
        return None

    plot = str(item.get('description') or '').strip()
    raw_tags = item.get('tags')
    if isinstance(raw_tags, list):
        tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
    else:
        tags = [tag.strip() for tag in str(raw_tags or '').split(',') if tag.strip()]
    if not tags:
        links = item.get('tag_links')
        if isinstance(links, list):
            tags = [str(tag.get('name') or '').strip()
                    for tag in links if isinstance(tag, dict)]
            tags = [tag for tag in tags if tag]

    try:
        episode_count = max(1, int(item.get('episode_count') or 0))
    except (TypeError, ValueError):
        episode_count = 1

    # The detail page derived the year from the cover's /upload/YYYYMMDD/
    # path; the API cover uses the same layout.  Fall back to created_at.
    year = 0
    year_match = re.search(r'/upload/(20\d{2})\d{4}/', cover)
    if year_match:
        year = int(year_match.group(1))
    else:
        created_match = re.match(r'(20\d{2})-', str(item.get('created_at') or ''))
        if created_match:
            year = int(created_match.group(1))

    ended = item.get('is_finished')
    if isinstance(ended, str):
        ended = ended.strip().lower() in ('1', 'true', 'yes')
    origin_site = site_name if is_origin else ''
    return Album(album_id, category, title, plot, year, tags,
                 episode_count, bool(ended), cover, site_name, origin_site)


def _meta(source: str, key: str, attr: str = 'name') -> str:
    pattern = rf'<meta[^>]+{attr}=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']*)["\']'
    match = re.search(pattern, source, re.IGNORECASE)
    if not match:
        pattern = rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+{attr}=["\']{re.escape(key)}["\']'
        match = re.search(pattern, source, re.IGNORECASE)
    return unescape(match.group(1)).strip() if match else ''


def parse_detail_html(album_id: int, category: str, source: str,
                      site_name: str,
                      origin_badges: tuple[str, ...] = ('原创',),
                      *, is_origin: bool | None = None) -> Album:
    # Capture the attribute up to its matching quote: the payload may be
    # HTML-escaped (&quot;) or contain raw quotes of the other kind.
    history_match = re.search(r'<body[^>]+data-history=(["\'])(.*?)\1', source, re.IGNORECASE | re.DOTALL)
    history = {}
    if history_match:
        try:
            history = json.loads(unescape(history_match.group(2)))
        except json.JSONDecodeError:
            history = {}
    numbers = [int(x) for x in re.findall(r'data-ep-id=["\'](\d+)', source, re.IGNORECASE)]
    title = str(history.get('title') or '').strip()
    if not title:
        raw_title = re.search(r'<title[^>]*>(.*?)</title>', source, re.IGNORECASE | re.DOTALL)
        title = unescape(raw_title.group(1)).split(' - ')[0].strip() if raw_title else ''
    plot = _meta(source, 'description') or str(history.get('desc') or '')
    cover = _meta(source, 'og:image', 'property')
    # A real detail page always carries at least one of these structures. When
    # none is present the response is an anti-bot challenge or an error page,
    # and parsing it would fabricate an album titled "<site>-<id>".
    if not title and not numbers and not plot and not cover:
        raise ValueError(
            f'album {album_id}: detail page has no recognizable metadata '
            '(blocked by anti-bot or site layout changed)')
    tags = [x.strip() for x in str(history.get('tags') or '').split(',') if x.strip()]
    if is_origin is None:
        # The ranking API's is_original flag is authoritative; the detail
        # badge is only a fallback (not every original carries one).
        is_origin = str(history.get('badge') or '').strip() in origin_badges
    episode_label = str(history.get('episode') or '')
    if not numbers:
        numbers = [int(x) for x in re.findall(r'(?:更新至|全)\s*(\d+)\s*集', episode_label)]
    episode_count = max(numbers, default=1)
    ended = bool(re.search(r'全\s*\d+\s*集|已完结|完结', episode_label))
    year_match = re.search(r'/upload/(20\d{2})\d{4}/', cover)
    year = int(year_match.group(1)) if year_match else 0
    # actual_category = str(history.get('cat') or category).strip()
    origin_site = site_name if is_origin else ''
    return Album(album_id, category, title or f'{site_name}-{album_id}', plot,
                 year, tags, episode_count, ended, cover,
                 site_name, origin_site)
