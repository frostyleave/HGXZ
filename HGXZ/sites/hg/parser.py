from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape

from ...core import Album

# Mirrors differ in how they name the album's release ("上线") and update
# times.  Every known spelling is probed; the API item / detail history uses
# the first one it carries.  ``created_at`` is the release-time fallback: it
# is the only timestamp the original category API was known to return.
_ONLINE_TIME_KEYS = (
    'online_at', 'online_time', 'online_date',
    'published_at', 'published_time', 'publish_at', 'publish_time',
    'release_at', 'release_time', 'release_date',
    'premiere_at', 'premiere_time', 'first_online_at',
    'pub_time', 'pubdate', 'pub_date', 'created_at', 'created_time',
    'create_at', 'create_time', 'add_time', 'addtime',
    'new_at',  # platform field mirroring created_at for ranking freshness
)
_UPDATED_TIME_KEYS = (
    'updated_at', 'updated_time', 'updated_date',
    'update_at', 'update_time', 'update_date',
    'last_ep_at',  # epoch of the newest episode; the platform's update time
    'last_updated_at', 'last_update_at', 'last_update_time', 'last_update',
    'last_episode_at', 'last_episode_time',
    'modified_at', 'modified_time',
)
# The sites are Chinese and render their timestamp strings in Beijing time;
# epoch fields (``last_ep_at``) are converted to the same zone so both sources
# produce comparable, consistent values regardless of the host TZ.
_SITE_TZ = timezone(timedelta(hours=8))

# ``YYYY-MM-DD`` / ``YYYY/M/D`` / ``YYYY.M.D`` / ``YYYY年M月D日`` with an
# optional time of day.  Sorting compares the normalized strings, so the
# numeric components are zero-padded below.
_TIME_VALUE_RE = re.compile(
    r'(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?'
    r'(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?')
_ONLINE_LABELS = ('上线时间', '上线日期', '首播时间', '发布时间', '上映时间')
_UPDATED_LABELS = ('更新时间', '更新日期', '最后更新', '最近更新')


def _epoch_time(value: float) -> str:
    """Format a Unix timestamp (seconds or milliseconds) as site-local time."""
    if value <= 0:
        return ''
    if value > 1e12:  # milliseconds
        value /= 1000.0
    if value > 4102444800:  # beyond year 2100: not a plausible timestamp
        return ''
    return datetime.fromtimestamp(value, _SITE_TZ).strftime('%Y-%m-%d %H:%M:%S')


def _clean_time(value: object) -> str:
    """Normalize a site timestamp to ``YYYY-MM-DD[ HH:MM[:SS]]``.

    Unknown formats are dropped instead of being stored verbatim, so the
    string ordering in SQLite stays chronological.
    """
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, (int, float)):
        return _epoch_time(float(value))
    text = str(value).strip()
    if not text:
        return ''
    if text.isdigit():
        return _epoch_time(float(text))
    match = _TIME_VALUE_RE.search(text)
    if not match:
        return ''
    year, month, day, hour, minute, second = match.groups()
    month_i, day_i = int(month), int(day)
    if not 1 <= month_i <= 12 or not 1 <= day_i <= 31:
        return ''
    date = f'{int(year):04d}-{month_i:02d}-{day_i:02d}'
    if hour is None:
        return date
    stamp = f'{date} {int(hour):02d}:{minute}'
    return f'{stamp}:{second}' if second else stamp


def _first_time(source: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = _clean_time(source.get(key))
        if value:
            return value
    return ''


def _label_time(source: str, labels: tuple[str, ...]) -> str:
    """Read "上线时间：2025-01-01" style labels from the detail HTML."""
    pattern = (r'(?:' + '|'.join(re.escape(label) for label in labels)
               + r')\s*[：:]\s*'
               + r'(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?'
                 r'(?:[ T]+\d{1,2}:\d{2}(?::\d{2})?)?)')
    match = re.search(pattern, source, re.IGNORECASE)
    return _clean_time(match.group(1)) if match else ''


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
                 episode_count, bool(ended), cover, site_name, origin_site,
                 online_at=_first_time(item, _ONLINE_TIME_KEYS),
                 updated_at=_first_time(item, _UPDATED_TIME_KEYS))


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
    online_at = (_first_time(history, _ONLINE_TIME_KEYS)
                 or _clean_time(_meta(source, 'article:published_time', 'property'))
                 or _label_time(source, _ONLINE_LABELS))
    updated_at = (_first_time(history, _UPDATED_TIME_KEYS)
                  or _clean_time(_meta(source, 'article:modified_time', 'property'))
                  or _label_time(source, _UPDATED_LABELS))
    return Album(album_id, category, title or f'{site_name}-{album_id}', plot,
                 year, tags, episode_count, ended, cover,
                 site_name, origin_site,
                 online_at=online_at, updated_at=updated_at)
