from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import Element, ElementTree, SubElement, indent

# ``<title> [<site>-<id>]``; the site segment keeps albums from different
# adapters apart even when their IDs collide.  Album IDs are numeric on the
# ``hg-*`` platform and string/UUID IDs on other sites, so the ID part accepts both.
ALBUM_DIR_RE = re.compile(r'^(.*?)\s*\[([A-Za-z0-9_]+)-([A-Za-z0-9_-]+)\]$')

# Default tag blocklist; config.json's ``filter.blocked_tags`` overrides it.
DEFAULT_BLOCKED_TAGS = ('男同',)


def normalize_data_id(value: int | str) -> int | str:
    """Normalize a site album ID coming from a URL, CLI flag or folder name.

    Numeric IDs stay ints (matching the ``hg-*`` sites and existing rows);
    UUID strings pass through unchanged.
    """
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return text


def tags_blocked(tags: list[str] | tuple[str, ...] | None,
                 blocked_tags: tuple[str, ...] | list[str]) -> bool:
    """Whether any tag contains one of ``blocked_tags``."""
    return any(blocked in str(tag)
               for tag in (tags or ())
               for blocked in blocked_tags)


@dataclass
class Album:
    id: int | str
    category: str
    title: str
    plot: str
    year: int
    tags: list[str]
    episode_count: int
    ended: bool
    cover_url: str
    # Site whose ranking/detail page produced this album.  Required: every
    # album must know where it came from, because ownership decides whether
    # the row may be updated and whether episodes may be downloaded.
    site_name: str
    # Site that originally produced the show.  Empty when unknown; equal to
    # ``site_name`` when the detail page marks it as an original production.
    origin_site: str = ''
    # Release time reported by the site ("上线时间"), normalized to
    # ``YYYY-MM-DD[ HH:MM[:SS]]``.  Empty when the source does not expose it.
    online_at: str = ''
    # Last content update time reported by the site ("更新时间"), in the same
    # normalized form.  Empty when the source does not expose it.
    updated_at: str = ''
    # Local subscription state, loaded from the state DB after upsert.
    # Automatic syncs only download videos of subscribed albums; the site
    # itself has no notion of subscriptions.
    subscribe: bool = False


@dataclass
class Episode:
    album_id: int | str
    number: int
    title: str
    plot: str


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|]', '_', value)
    value = re.sub(r'\s+', ' ', value).strip().rstrip('.')
    # Keep UTF-8 encoded length under the 255-byte limit of common filesystems.
    encoded = value.encode('utf-8')
    if len(encoded) > 200:
        value = encoded[:200].decode('utf-8', errors='ignore').rstrip().rstrip('.')
    return value or 'Untitled'


def build_episode_filename(album_title: str, episode_number: int, suffix: str = '.mp4') -> str:
    return f"{sanitize_filename(album_title)}.S01E{episode_number:02d}{suffix}"


def _write_xml(path: Path, root: Element) -> None:
    indent(root, space='  ')
    buffer = BytesIO()
    ElementTree(root).write(buffer, encoding='utf-8', xml_declaration=True)
    data = buffer.getvalue()
    # Skip rewriting when content is unchanged so Emby does not rescan.
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sub(root: Element, name: str, value: object) -> None:
    node = SubElement(root, name)
    node.text = str(value)


def write_tvshow_nfo(path: Path, album: Album, studio: str = '黄果短剧') -> None:
    root = Element('tvshow')
    _sub(root, 'title', album.title)
    _sub(root, 'originaltitle', album.title)
    _sub(root, 'sorttitle', album.title)
    _sub(root, 'plot', album.plot)
    if album.year:
        _sub(root, 'year', album.year)
    _sub(root, 'status', 'Ended' if album.ended else 'Continuing')
    _sub(root, 'genre', album.category)
    for tag in album.tags:
        _sub(root, 'genre', tag)
    _sub(root, 'studio', studio)
    uid = SubElement(root, 'uniqueid',
                     {'type': f'{album.site_name}ai', 'default': 'true'})
    uid.text = str(album.id)
    _write_xml(path, root)


def write_episode_nfo(path: Path, album: Album, episode: Episode,
                      studio: str = '黄果短剧') -> None:
    root = Element('episodedetails')
    _sub(root, 'title', episode.title)
    _sub(root, 'showtitle', album.title)
    _sub(root, 'season', 1)
    _sub(root, 'episode', episode.number)
    _sub(root, 'plot', episode.plot or album.plot)
    _sub(root, 'studio', studio)
    uid = SubElement(root, 'uniqueid',
                     {'type': f'{album.site_name}ai', 'default': 'true'})
    uid.text = f'{album.id}-{episode.number}'
    _write_xml(path, root)
