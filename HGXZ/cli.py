from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .core import (
    ALBUM_DIR_RE,
    Album,
    DEFAULT_BLOCKED_TAGS,
    Episode,
    build_episode_filename,
    normalize_data_id,
    sanitize_filename,
    tags_blocked,
    write_episode_nfo,
    write_tvshow_nfo,
)
from .cover import valid_cover
from .download import probe_media, validate_media
from .sites import (AlbumRef, Category, EpisodeLockedError,
                    IAiShortVideoSite, create_sites)
from .state import StateDB

LOG = logging.getLogger('HGXZ')


def _format_episode_ranges(numbers: list[int]) -> str:
    """Compress sorted episode numbers into compact ranges (e.g. 2-5, 8)."""
    parts: list[str] = []
    start = prev = None
    for number in sorted(set(numbers)):
        if start is None:
            start = prev = number
        elif number == prev + 1:
            prev = number
        else:
            parts.append(str(start) if start == prev else f'{start}-{prev}')
            start = prev = number
    if start is not None:
        parts.append(str(start) if start == prev else f'{start}-{prev}')
    return ', '.join(parts)


def _normalize_title(value: str) -> str:
    return re.sub(r'\s+', '', str(value or '')).casefold()


class DuplicateEpisodeError(RuntimeError):
    """The downloaded file is byte-identical to a different episode's file."""


class _EpisodeDuplicates:
    """Finds episodes whose files are byte-identical to another episode's.

    A mirror that ignores the episode parameter answers every request with the
    same manifest, so the same video gets written under every episode name and
    the album silently ends up holding N copies of one episode.  File sizes are
    compared first because that is free; a hash is only read when two episodes
    share a byte count, so the check costs almost nothing on a healthy album.
    """

    def __init__(self) -> None:
        self._sizes: dict[int, int] = {}
        self._paths: dict[int, Path] = {}
        self._digests: dict[int, str] = {}

    @staticmethod
    def _file_digest(path: Path) -> str:
        """MD5 of a video file, read in chunks to stay memory-flat."""
        digest = hashlib.md5()
        with path.open('rb') as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def record(self, number: int, path: Path) -> None:
        """Treat ``path`` as the file standing for episode ``number``."""
        try:
            size = path.stat().st_size
        except OSError as exc:
            LOG.warning('无法记录第 %s 集文件大小 %s: %s', number, path.name, exc)
            return
        self._sizes[number] = size
        self._paths[number] = path

    def owner(self, path: Path) -> int | None:
        """Episode number that recorded ``path``, if any."""
        for number, known in self._paths.items():
            if known == path:
                return number
        return None

    def forget(self, number: int) -> None:
        """Stop treating any file as standing for episode ``number``."""
        self._sizes.pop(number, None)
        self._paths.pop(number, None)
        self._digests.pop(number, None)

    def _digest_of(self, number: int) -> str | None:
        cached = self._digests.get(number)
        if cached is not None:
            return cached
        path = self._paths.get(number)
        if path is None:
            return None
        try:
            cached = self._file_digest(path)
        except OSError as exc:
            LOG.warning('无法校验第 %s 集内容 %s: %s', number, path.name, exc)
            return None
        self._digests[number] = cached
        return cached

    def duplicate_of(self, path: Path) -> int | None:
        """Episode number whose recorded file is byte-identical to ``path``."""
        try:
            size = path.stat().st_size
        except OSError:
            return None
        candidates = [n for n, known in self._sizes.items() if known == size]
        if not candidates:
            return None
        # Sharing a byte count is suggestive but not proof, so confirm it.
        try:
            digest = self._file_digest(path)
        except OSError:
            return None
        for number in candidates:
            if self._digest_of(number) == digest:
                return number
        return None


class Archiver:
    def __init__(self, config: dict):
        self.config = config
        # Every registered adapter runs on each task; site details (endpoint,
        # categories, timing) are static on each implementation.
        self.sites: list[IAiShortVideoSite] = create_sites()
        self.root = Path(config['download']['root'])
        db_path = Path(config['state']['database'])
        # Tag blocklist is operator-configurable; the key may be a single
        # string or a list.  Absent key keeps the historical default.
        raw_blocked = (config.get('filter') or {}).get('blocked_tags')
        if raw_blocked is None:
            self.blocked_tags = list(DEFAULT_BLOCKED_TAGS)
        elif isinstance(raw_blocked, str):
            self.blocked_tags = [raw_blocked.strip()] if raw_blocked.strip() else []
        elif isinstance(raw_blocked, (list, tuple)):
            self.blocked_tags = [str(tag).strip() for tag in raw_blocked
                                 if str(tag).strip()]
        else:
            LOG.warning('filter.blocked_tags 配置格式无效，使用默认值: %r', raw_blocked)
            self.blocked_tags = list(DEFAULT_BLOCKED_TAGS)
        self.state = StateDB(db_path, self.blocked_tags)
        self.state.registered_sites = {site.name for site in self.sites}
        self._refreshed_sites: set[str] = set()
        self._orphan_deferred_pks: set[int] = set()
        # Display info (JSON + poster) for albums that have no media folder
        # yet lives next to the state DB instead of inside the media root, so
        # Emby never sees empty shells.
        self.albums_dir = db_path.parent / 'albums'
        self.retries = int(config['download'].get('retries', 3))
        self.minimum_duration = float(config['download'].get('minimum_duration', 3))
        self.recheck_days = float(config['download'].get('recheck_days', 7))
        self.failure_cooldown_hours = float(config['download'].get('failure_cooldown_hours', 24))
        self.episode_timeout = float(config['download'].get('episode_timeout', 1800))
        LOG.info('媒体目录: %s', self.root)
        LOG.info('状态库: %s', config['state']['database'])
        LOG.info('展示信息目录: %s', self.albums_dir)
        LOG.info('标签屏蔽: %s', ', '.join(self.blocked_tags) or '无')
        for site in self.sites:
            LOG.info('站点: %s (%s) 分类: %s', site.name,
                     ', '.join(site.base_urls),
                     ', '.join(category.name for category in site.categories))

    def close(self):
        self.state.close()

    def iter_discovery(self) -> Iterator[tuple[IAiShortVideoSite, list[AlbumRef], Category]]:
        """Resolve lines, then yield one ranking page at a time.

        The caller persists each batch before asking for the next one, so a
        long ranking is never held in memory and pages already fetched are
        already in the state DB if a later page fails.
        """
        for site in self.sites:
            try:
                site.refresh()
                self._refreshed_sites.add(site.name)
            except Exception as exc:
                LOG.exception('站点 %s 线路解析失败，跳过本站点: %s', site.name, exc)
                continue
            seen: set[int | str] = set()
            for category in site.categories:
                LOG.info('站点=%s 开始抓取分类列表: %s (%s)',
                         site.name, category.name, category.path)
                total = 0
                try:
                    for page in site.discover_pages(category):
                        fresh: list[AlbumRef] = []
                        for ref in page:
                            if ref.id not in seen:
                                seen.add(ref.id)
                                fresh.append(ref)
                        total += len(fresh)
                        if fresh:
                            LOG.info('站点=%s category=%s 本页新增 %d 部（本分类累计 %d）',
                                     site.name, category.name, len(fresh), total)
                            yield site, fresh, category
                except Exception as exc:
                    LOG.exception('站点=%s 分类=%s 榜单抓取失败: %s',
                                  site.name, category.name, exc)

    def _iter_only_id(self, only_id: int | str,
                      only_site: str | None
                      ) -> Iterator[tuple[IAiShortVideoSite, list[AlbumRef], Category]]:
        """Forced single album: no ranking page, one synthetic batch per site.

        Album IDs are per-site, so without ``only_site`` the first site that
        resolves the ID wins and the scan loop stops.
        """
        targets = [s for s in self.sites if not only_site or s.name == only_site]
        if not targets:
            LOG.warning('--only-site=%s 未注册，已注册站点: %s', only_site,
                        ', '.join(s.name for s in self.sites))
        for site in targets:
            try:
                site.refresh()
                self._refreshed_sites.add(site.name)
            except Exception as exc:
                LOG.exception('站点 %s 线路解析失败，跳过本站点: %s', site.name, exc)
                continue
            yield site, [AlbumRef(only_id)], site.categories[0]

    def _relocate_album_dir(self, album: Album, category: Category,
                            album_pk: int, stored_dir: str) -> Path:
        """Move an album folder when its identity changed (site takeover).

        Keeps existing videos in the same folder; updates recorded episode
        paths after the move so done episodes stay valid.
        """
        expected = (self.root / sanitize_filename(category.library)
                    / f'{sanitize_filename(album.title)} [{album.site_name}-{album.id}]')
        if not stored_dir:
            return expected
        stored = Path(stored_dir)
        try:
            inside = stored.is_dir() and stored.is_relative_to(self.root)
        except (OSError, ValueError):
            inside = False
        if not inside:
            return expected
        if stored == expected:
            return stored
        match = ALBUM_DIR_RE.match(stored.name)
        same_identity = bool(
            match and match.group(2) == album.site_name
            and str(normalize_data_id(match.group(3))) == str(album.id))
        if same_identity and stored.parent.name == sanitize_filename(category.library):
            return stored
        if expected.exists():
            # Merge the old folder into the existing target folder so the
            # directory name still matches the new site identity.
            try:
                for src in list(stored.rglob('*')):
                    if src.is_dir():
                        continue
                    rel = src.relative_to(stored)
                    dst = expected / rel
                    if dst.exists():
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                self.state.rewrite_episode_paths(album_pk, stored, expected)
                self.state.set_album_directory(album.site_name, album.id, str(expected))
                for d in sorted([p for p in stored.rglob('*') if p.is_dir()],
                                reverse=True):
                    try:
                        d.rmdir()
                    except OSError:
                        pass
                try:
                    stored.rmdir()
                except OSError:
                    pass
                LOG.info('album=%s 目录已合并到已存在目标: %s -> %s',
                         album.id, stored, expected)
                return expected
            except OSError as exc:
                LOG.warning('album=%s 目录合并失败 %s -> %s: %s',
                            album.id, stored, expected, exc)
                return stored
        try:
            expected.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(stored), str(expected))
            self.state.rewrite_episode_paths(album_pk, stored, expected)
            self.state.set_album_directory(album.site_name, album.id, str(expected))
            parent = stored.parent
            if parent.is_dir() and parent != self.root and not any(parent.iterdir()):
                try:
                    parent.rmdir()
                except OSError:
                    pass
            LOG.info('album=%s 目录已迁移: %s -> %s', album.id, stored, expected)
            return expected
        except OSError as exc:
            LOG.warning('album=%s 目录迁移失败 %s -> %s: %s',
                        album.id, stored, expected, exc)
            return stored

    def _complete_and_fresh(self, site_name: str, data_id: int | str) -> bool:
        row = self.state.album_row(site_name, data_id)
        if row is None or not row['ended'] or row['episode_count'] < 1:
            return False
        if int(row['rewash'] or 0):
            # Pending wash: keep the album in the pipeline so a later
            # subscription can replace the old site's videos.
            return False
        if not self.state.album_is_complete(int(row['id']), row['episode_count']):
            return False
        if not row['last_checked_at']:
            return False
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row['last_checked_at'])
        except ValueError:
            return False
        return age.total_seconds() < self.recheck_days * 86400

    def _download_allowed(self, site: IAiShortVideoSite, album_pk: int) -> bool:
        """Only the owning site may download an album.

        The stored ``site_name`` must be this site and ``origin_site`` must be
        empty (unknown) or this site; albums from another origin site are left
        alone.  Checked after every site's metadata phase, so ownership is
        final when downloads start.
        """
        row = self.state.album_row_by_pk(album_pk)
        if row is None:
            return False
        site_name = (row['site_name'] or '').strip()
        origin_site = (row['origin_site'] or '').strip()
        return site_name == site.name and origin_site in ('', site.name)

    def _sync_cover(self, site: IAiShortVideoSite, album, poster: Path) -> None:
        # The site adapter decides which source to try (API ciphertext, then
        # the plain og:image); a cover failure must not abort the album sync.
        try:
            source = site.save_cover(album.id, poster, album.cover_url)
        except Exception as exc:
            LOG.warning('album=%s 封面获取失败: %s', album.id, exc)
            return
        LOG.info('album=%s 封面已保存 (%s)', album.id, source)

    def _recorded_video_path(self, album_pk: int, number: int) -> Path | None:
        """Path the episode was actually downloaded to, if it still exists."""
        row = self.state.episode_row(album_pk, number)
        if not row or not row['path']:
            return None
        path = Path(row['path'])
        return path if path.exists() else None

    @staticmethod
    def _find_episode_video(season_dir: Path, number: int) -> Path | None:
        """Locate an already-downloaded episode regardless of its title prefix.

        The site occasionally renames a show; the existing files keep the old
        name, so matching on the episode number alone avoids downloading a
        second copy into the same folder.
        """
        pattern = re.compile(rf'\.S01E{number:02d}\.(mp4|mkv|ts)$', re.I)
        try:
            for candidate in season_dir.iterdir():
                if candidate.is_file() and pattern.search(candidate.name):
                    return candidate
        except OSError:
            return None
        return None

    def sync_album_metadata(self, site: IAiShortVideoSite, album_id: int | str,
                            category: Category, *,
                            metadata_only: bool = False,
                            max_episodes: int | None = None,
                            is_origin: bool | None = None,
                            album_hint: Album | None = None,
                            ) -> tuple[dict, Album | None, int | None]:
        """Phase 1: state DB row for one site.

        ``album_hint`` is metadata already carried by the ranking source; when
        present the detail-page request is skipped.  Episode videos are never
        touched here.  In normal syncs no media files are produced at all:
        NFOs and the poster are written by :meth:`download_album` only once a
        video actually lands, and albums that end up with no downloaded
        content get their display info (JSON + poster) saved under
        ``<data>/albums/`` instead.  ``metadata_only`` is the explicit refresh
        mode -- writing NFOs and covers *is* its purpose, so it produces them
        here in the media folder for every synced album.
        """
        if album_hint is not None:
            album = album_hint
            LOG.info('album=%s [%s] 使用榜单数据，跳过详情页', album.id, album.title)
        else:
            album = site.fetch_album(album_id, category, is_origin=is_origin)
        LOG.info('album=%s [%s] 站点=%s 分类=%s, 共 %d 集, %s',
                 album.id, album.title, site.name, album.category,
                 album.episode_count, '已完结' if album.ended else '连载中')
        existing = self.state.album_row(album.site_name, album.id)
        if existing is not None and int(existing['deleted'] or 0):
            LOG.info('album=%s [%s] 已标记删除，跳过', album.id, album.title)
            return {'album_id': album.id, 'skipped': True,
                    'reason': 'deleted'}, None, None
        if tags_blocked(album.tags, self.blocked_tags):
            # Never insert or download blocked albums; an existing row still
            # learns its tags so the WebUI filters it out.
            self.state.set_album_tags(album.site_name, album.id, album.tags)
            LOG.info('album=%s [%s] 标签命中屏蔽词，跳过', album.id, album.title)
            return {'album_id': album.id, 'skipped': True,
                    'reason': 'blocked_tag'}, None, None
        cat_match = next((c for c in site.categories if c.name == album.category), None)
        if cat_match:
            category = cat_match
        elif album.category != category.name:
            LOG.warning('skip album=%s expected=%s actual=%s',
                        album.id, category.name, album.category)
            return {'album_id': album.id, 'skipped': True,
                    'expected_category': category.name,
                    'actual_category': album.category}, None, None
        candidate = (self.root / sanitize_filename(category.library)
                     / f'{sanitize_filename(album.title)} [{album.site_name}-{album.id}]')
        resolved = self.state.upsert_album(
            album.id, album.category, album.title,
            album.episode_count, album.ended, str(candidate),
            site_name=album.site_name, origin_site=album.origin_site,
            online_at=album.online_at, updated_at=album.updated_at,
            tags=album.tags)
        if resolved is None:
            LOG.info('album=%s [%s] 与其他站点同名且非本站原创、更新进度未超过已有记录，站点 %s 不更新',
                     album.id, album.title, site.name)
            return {'album_id': album.id, 'skipped': True,
                    'reason': 'duplicate_title'}, None, None
        album_pk, stored_dir = resolved
        album_dir = self._relocate_album_dir(album, category, album_pk, stored_dir)
        if str(album_dir) != stored_dir:
            self.state.set_album_directory(album.site_name, album.id, str(album_dir))
        LOG.debug('album=%s pk=%s 目录: %s', album.id, album_pk, album_dir)
        # Subscription is local user state, not site data: read it back from
        # the row so the result (and the download phase) sees the stored value.
        row = self.state.album_row(album.site_name, album.id)
        if row is not None:
            album.subscribe = bool(row['subscribe'])
        limit = album.episode_count if max_episodes is None else min(album.episode_count, max_episodes)
        if metadata_only:
            # Explicit metadata-refresh mode: producing NFOs and covers *is*
            # the point of this run, so it writes them for every synced album.
            # Normal syncs leave all media files to :meth:`download_album`,
            # which only writes them once an actual video lands.
            # ``Season 01`` is created on demand by the NFO writer.
            write_tvshow_nfo(album_dir / 'tvshow.nfo', album, studio=site.studio)
            # The media folder itself now carries the display data.
            self.remove_display_info(album.site_name, album.id)
            poster = album_dir / 'poster.jpg'
            if not valid_cover(poster):
                LOG.info('album=%s 封面缺失，开始获取', album.id)
                self._sync_cover(site, album, poster)
            else:
                LOG.debug('album=%s 封面已存在，跳过', album.id)
            season_dir = album_dir / 'Season 01'
            for number in range(1, limit + 1):
                video = season_dir / build_episode_filename(album.title, number)
                ep = Episode(album.id, number, f'S01E{number:02d}', album.plot)
                write_episode_nfo(video.with_suffix('.nfo'), album, ep,
                                  studio=site.studio)
            LOG.info('album=%s [%s] 仅更新元数据 (%d 集)', album.id, album.title, limit)
        result = {'album': asdict(album), 'album_pk': album_pk,
                  'directory': str(album_dir),
                  'episodes_done': 0, 'metadata_only': metadata_only}
        return result, album, album_pk

    def _display_dir(self, site_name: str, data_id: int | str) -> Path:
        return self.albums_dir / f'{site_name}-{data_id}'

    @staticmethod
    def _dir_has_videos(path: Path) -> bool:
        """True when the folder (recursively) holds a playable video.

        Unreadable folders count as "has videos": migration must never move
        something it cannot verify to be content-free.
        """
        try:
            return any(f.is_file() and f.suffix.lower() in ('.mp4', '.mkv', '.ts')
                       for f in path.rglob('*'))
        except OSError:
            return True

    def _is_generated_shell(self, path: Path) -> bool:
        """Folder holding only program-generated files (NFOs/poster), no video.

        Identifies pre-sidecar legacy shells and freshly mkdir'ed no-content
        folders; any user-placed extra file or video rules it out.
        """
        if not path.is_dir():
            return False
        try:
            for f in path.rglob('*'):
                if not f.is_file():
                    continue
                if f.suffix.lower() in ('.mp4', '.mkv', '.ts'):
                    return False
                if f.name == 'poster.jpg' or f.suffix.lower() == '.nfo':
                    continue
                return False
        except OSError:
            return False
        return True

    def migrate_legacy_display_dirs(self) -> None:
        """One-off compatibility migration for pre-sidecar layouts.

        Earlier builds created a media folder (tvshow.nfo, poster.jpg, empty
        ``Season 01``) for every discovered album, unsubscribed ones included.
        When ``<data>/albums/`` is missing or still empty, move each
        unsubscribed album's folder from the media root into the sidecar so
        Emby loses the empty shells while the WebUI keeps their covers.
        Folders that actually contain videos stay in the media library even
        when the album row says ``subscribe=0`` (downloaded via --only-id or
        the WebUI).  Runs at most once in practice: after the first migration
        the sidecar is non-empty and later syncs skip it entirely.
        """
        if self.albums_dir.is_dir():
            try:
                if any(self.albums_dir.iterdir()):
                    return
            except OSError:
                return
        moved = 0
        for row in self.state.albums_with_directory():
            if int(row['subscribe'] or 0):
                continue
            src = Path(row['directory'])
            try:
                if not src.is_dir() or not src.is_relative_to(self.root):
                    continue
            except OSError:
                continue
            if self._dir_has_videos(src):
                LOG.info('专辑 %s [%s] 未订阅但目录内含视频，保留在媒体库: %s',
                         row['data_id'], row['title'], src)
                continue
            target = self._display_dir(row['site_name'], row['data_id'])
            try:
                if target.exists():
                    # Sidecar already holds newer data for this album; the
                    # media shell is verified content-free, drop it.
                    shutil.rmtree(src)
                    moved += 1
                    LOG.info('历史迁移: 专辑 %s [%s] 媒体空目录已删除（展示信息已存在）',
                             row['data_id'], row['title'])
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                library = src.parent.name
                shutil.move(str(src), str(target))
                # ``src`` no longer exists after the move; read from target.
                self._write_display_json(
                    target, self._legacy_display_payload(row, target, library))
                moved += 1
                LOG.info('历史迁移: 专辑 %s [%s] 目录已移至展示信息区 %s',
                         row['data_id'], row['title'], target)
                # Tidy up: drop the library folder once it holds nothing.
                parent = src.parent
                if (parent.is_dir() and parent != self.root
                        and not any(parent.iterdir())):
                    parent.rmdir()
            except OSError as exc:
                LOG.warning('历史迁移失败 %s: %s', src, exc)
        if moved:
            LOG.info('历史数据迁移完成: %d 个未订阅专辑目录已移至 %s',
                     moved, self.albums_dir)

    def _legacy_display_payload(self, row: dict, folder: Path,
                                library: str = '') -> dict:
        """album.json for a migrated pre-sidecar folder.

        The DB row carries most display fields; plot/year/tags are recovered
        from the migrated tvshow.nfo when it is readable (best effort -- the
        next full sync rewrites the file with fresh site data anyway).
        """
        album = {
            'id': row['data_id'],
            'category': row['category'],
            'title': row['title'],
            'plot': '',
            'year': 0,
            'tags': [],
            'episode_count': int(row['episode_count'] or 0),
            'ended': bool(row['ended']),
            # Old posters sat beside the shell; no source URL survives, but
            # the poster file itself moves along with the folder.
            'cover_url': '',
            'site_name': row['site_name'],
            'origin_site': row['origin_site'] or '',
            'subscribe': bool(row['subscribe']),
        }
        try:
            nfo = folder / 'tvshow.nfo'
            if nfo.is_file():
                from xml.etree.ElementTree import parse
                root = parse(nfo).getroot()
                def text(name: str) -> str:
                    node = root.find(name)
                    return (node.text or '').strip() if node is not None else ''
                album['plot'] = text('plot')
                album['title'] = text('title') or album['title']
                album['year'] = int(text('year') or 0)
                album['tags'] = [g.text.strip() for g in root.findall('genre')
                                 if g.text and g.text.strip()]
        except Exception as exc:
            LOG.debug('迁移读取 tvshow.nfo 失败 %s: %s', folder, exc)
        return {
            'album': album,
            'category': row['category'],
            'library': library or folder.parent.name,
            'site': row['site_name'],
        }

    def _category_for(self, site: IAiShortVideoSite, album: Album) -> Category:
        return next((c for c in site.categories if c.name == album.category),
                    site.categories[0])

    def save_display_info(self, site: IAiShortVideoSite, album: Album,
                          row_key: tuple[str, int | str] | None = None) -> None:
        """Keep the fields the WebUI needs for an album that has no media.

        Unsubscribed albums and albums whose downloads all failed never get a
        folder in the media root, so Emby is not polluted by empty shells.
        Their display data (full album JSON plus a poster) lives beside the
        state DB instead, under ``<data>/albums/<site>-<id>/``.  ``row_key``
        is the current DB identity (site_name, data_id) so the sidecar folder
        matches the route the WebUI resolves, even when ownership flipped to
        this row from another site during the metadata phase.
        """
        site_name, data_id = row_key or (album.site_name, album.id)
        target = self._display_dir(site_name, data_id)
        try:
            target.mkdir(parents=True, exist_ok=True)
            category = self._category_for(site, album)
            self._write_display_json(target, {
                'album': asdict(album),
                'category': category.name,
                'library': category.library,
                'studio': site.studio,
                'site': site.name,
            })
            poster = target / 'poster.jpg'
            if not valid_cover(poster):
                site.save_cover(album.id, poster, album.cover_url)
            LOG.debug('album=%s 展示信息已保存: %s', album.id, target)
        except Exception as exc:
            LOG.warning('album=%s 展示信息保存失败: %s', album.id, exc)

    def _write_display_json(self, target: Path, payload: dict) -> None:
        payload = dict(payload,
                       updated_at=datetime.now(timezone.utc).isoformat())
        (target / 'album.json').write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')

    def remove_display_info(self, site_name: str, data_id: int | str) -> None:
        """Drop the sidecar once the album has a real media folder."""
        target = self._display_dir(site_name, data_id)
        if not target.is_dir():
            return
        try:
            # A migrated sidecar keeps the legacy folder tree (Season 01/
            # included), so remove recursively.
            shutil.rmtree(target)
            LOG.debug('album=%s 已有媒体目录，移除展示信息: %s', data_id, target)
        except OSError as exc:
            LOG.warning('album=%s 展示信息清理失败: %s', data_id, exc)

    def _remove_album_files(self, site_name: str, data_id: int | str,
                            directory: str) -> int:
        """Delete one album's media folder and display sidecar.

        Only folders inside the configured media root are removed; the sidecar
        always lives under ``<data>/albums``.  Returns the number of
        directories deleted.
        """
        directories = 0
        root = self.root.resolve()
        directory = (directory or '').strip()
        if directory:
            path = Path(directory).resolve()
            try:
                inside = path.is_relative_to(root)
            except ValueError:
                inside = False
            if not inside:
                LOG.warning('album=%s 媒体目录不在媒体根内，跳过删除: %s',
                            data_id, directory)
            else:
                try:
                    if path.is_dir() and path != root:
                        shutil.rmtree(path)
                        directories += 1
                        parent = path.parent
                        if (parent.is_dir() and parent != root
                                and not any(parent.iterdir())):
                            parent.rmdir()
                except OSError as exc:
                    LOG.warning('album=%s 媒体目录移除失败: %s', data_id, exc)
        sidecar = self._display_dir(site_name, data_id)
        try:
            if sidecar.is_dir():
                shutil.rmtree(sidecar)
                directories += 1
        except OSError as exc:
            LOG.warning('album=%s 展示信息移除失败: %s', data_id, exc)
        return directories

    def remove_blocked_albums(self) -> dict:
        """Delete blocked albums, their episode rows and their media folders.

        The blocklist comes from ``config.json`` (``filter.blocked_tags``).
        Media folders outside the configured media root are never deleted,
        and each album's display sidecar under ``<data>/albums`` is removed
        as well.
        """
        rows = self.state.blocked_albums()
        albums = episodes = directories = 0
        for row in rows:
            site_name = row['site_name']
            data_id = row['data_id']
            directories += self._remove_album_files(
                site_name, data_id, row.get('directory') or '')
            episodes += self.state.delete_album(int(row['id']))
            albums += 1
            LOG.info('已移除屏蔽资源: %s-%s [%s]', site_name, data_id, row['title'])
        return {'albums': albums, 'episodes': episodes,
                'directories': directories}

    def delete_album(self, site_name: str, data_id: int | str) -> dict | None:
        """Soft-delete an album: remove its files, keep its DB row/history."""
        row = self.state.album_row(site_name, data_id)
        if not row:
            return None
        directories = self._remove_album_files(site_name, data_id,
                                               row['directory'] or '')
        self.state.mark_album_deleted(site_name, data_id)
        LOG.info('已删除专辑: %s-%s [%s]，清理目录 %d 个',
                 site_name, data_id, row['title'], directories)
        return {'albums': 1, 'directories': directories}

    def undelete_album(self, site_name: str, data_id: int | str, *,
                       subscribe: bool = False) -> dict | None:
        """Undo a soft-delete: bring the album back to list/sync flows.

        The delete flow removed the media folder and the display sidecar, so
        a restored album starts without files: its episode rows are dropped
        (their paths no longer exist) and the subscription flag is reset per
        the caller's choice.  The next manual sync ("同步此专辑") re-fetches
        metadata from the site and re-downloads the episodes as subscribed.
        """
        row = self.state.album_row(site_name, data_id)
        if not row or not int(row['deleted'] or 0):
            return None
        album_pk = int(row['id'])
        self.state.mark_album_undeleted(site_name, data_id,
                                        subscribe=subscribe)
        episodes = self.state.delete_episodes(album_pk)
        LOG.info('已恢复专辑: %s-%s [%s]，清除过期剧集记录 %d 条，订阅=%s',
                 site_name, data_id, row['title'], episodes,
                 '是' if subscribe else '否')
        return {'albums': 1, 'episodes_cleared': episodes,
                'subscribe': bool(subscribe)}

    def settle_display_files(self, site: IAiShortVideoSite, album: Album,
                             album_pk: int, album_dir: Path,
                             done: int) -> None:
        """Route display data by whether this album actually holds content.

        ``done`` counts videos adopted or downloaded by the current run; a
        ``tvshow.nfo`` on disk means earlier runs already put videos in the
        media folder (even when this one downloaded nothing new).  The sidecar
        is keyed by the state-DB row identity: when cross-site dedup moved
        this row's ownership to another site, the WebUI resolves the album
        under the *stored* site/data_id, not this site's.
        """
        row = self.state.album_row_by_pk(album_pk)
        row_key = ((row['site_name'], row['data_id'])
                   if row else (album.site_name, album.id))
        # A cross-site takeover can leave a sidecar under this site's own key
        # from a previous run; whichever branch runs, that key is orphaned.
        if row_key != (album.site_name, album.id):
            self.remove_display_info(album.site_name, album.id)
        has_videos = self._dir_has_videos(album_dir)
        if done or has_videos:
            self.remove_display_info(*row_key)
        else:
            # Nothing downloaded: a failed attempt still mkdir'ed Season 01
            # through download_hls, and legacy builds even left a tvshow.nfo
            # here, so with no video on disk the album folder is a shell --
            # drop it and keep display data in the sidecar only.  Only the
            # owning row's folder is removed, and only when it contains just
            # what this program generates (NFO/poster/empty season dirs), so
            # user-placed extras never disappear.
            try:
                if (row_key == (album.site_name, album.id)
                        and self._is_generated_shell(album_dir)):
                    shutil.rmtree(album_dir)
                    parent = album_dir.parent
                    if (parent.is_dir() and parent != self.root
                            and not any(parent.iterdir())):
                        parent.rmdir()
            except OSError as exc:
                LOG.debug('album=%s 空壳目录清理失败: %s', album.id, exc)
            self.save_display_info(site, album, row_key)

    def download_album(self, site: IAiShortVideoSite, album: Album,
                       album_pk: int, album_dir: Path, *,
                       max_episodes: int | None = None,
                       force: bool = False) -> tuple[int, list[int]]:
        """Phase 2: download missing episodes for one album.

        Runs only after every site has finished its metadata phase, so the
        final ``site_name``/``origin_site`` ownership in the state DB decides
        whether this site may download the album.  Automatic tasks (``force``
        is False) only download subscribed albums; a manually triggered single
        album (``--only-id`` / WebUI 单专辑) bypasses the subscription check.

        ``tvshow.nfo``, the poster and episode NFOs are produced here and only
        once the album actually holds content (a video downloaded or an
        existing valid file adopted).  Albums that end this run without any
        video keep no files in the media root; the caller routes their display
        data to the sidecar via :meth:`settle_display_files`.
        """
        limit = album.episode_count if max_episodes is None else min(album.episode_count, max_episodes)
        if not self._download_allowed(site, album_pk):
            LOG.info('album=%s [%s] 归属站点不是 %s，仅更新元数据，不下载',
                     album.id, album.title, site.name)
            return 0, []
        row = self.state.album_row_by_pk(album_pk)
        if row and int(row['deleted'] or 0):
            LOG.info('album=%s [%s] 已标记删除，跳过下载', album.id, album.title)
            return 0, []
        if not force and not (row and int(row['subscribe'] or 0)):
            LOG.info('album=%s [%s] 未订阅，自动任务跳过下载', album.id, album.title)
            return 0, []
        # 洗版: an original site took over this album from another site.  On
        # the first actual download pass reset old episodes to ``stale`` so
        # they are re-downloaded from the owning site and overwrite the old
        # files; later passes keep going until every episode is replaced.
        rewash_state = int(row['rewash'] or 0) if row else 0
        rewash = rewash_state > 0
        if rewash_state == 1:
            stale = self.state.begin_rewash(album_pk)
            LOG.info('album=%s [%s] 洗版开始: 旧站剧集 %d 集将重新下载覆盖',
                     album.id, album.title, stale)
        elif rewash:
            LOG.info('album=%s [%s] 洗版继续: 重新下载剩余旧剧集',
                     album.id, album.title)
        season_dir = album_dir / 'Season 01'
        done = 0
        failed_episodes: list[int] = []
        pending = [n for n in range(1, limit + 1) if not self.state.episode_done(album_pk, n)]
        if pending:
            LOG.info('album=%s [%s] 开始下载: 待下载 %d/%d 集',
                     album.id, album.title, len(pending), limit)
        # tvshow.nfo alone is not proof of content: legacy builds wrote it for
        # shells whose downloads all failed.  Videos on disk are.
        pre_existing = ((album_dir / 'tvshow.nfo').is_file()
                        and self._dir_has_videos(album_dir))
        show_files_done = False

        def ensure_show_files() -> None:
            # tvshow.nfo and the poster accompany the first video that
            # actually lands in this folder during this run; writers are
            # content-deduped, so repeated calls within one run are cheap.
            nonlocal show_files_done
            if not show_files_done:
                write_tvshow_nfo(album_dir / 'tvshow.nfo', album, studio=site.studio)
                poster = album_dir / 'poster.jpg'
                if not valid_cover(poster):
                    LOG.info('album=%s 封面缺失，开始获取', album.id)
                    self._sync_cover(site, album, poster)
                show_files_done = True
        locked_episodes: list[int] = []
        locked_reasons: dict[int, str] = {}
        try:
            locked_reasons = site.locked_episodes(album.id) or {}
        except Exception as exc:
            LOG.debug('album=%s 预取锁定集信息失败: %s', album.id, exc)
        # Every file this album holds, so a second episode holding a copy of the
        # same video is noticed instead of being reported as complete.
        seen_content = _EpisodeDuplicates()
        # Episodes whose stored file turned out to be a copy of another one.
        # They are re-fetched in this run, so the failure cooldown written for
        # them must not block the retry it just caused.
        redownloading: set[int] = set()
        for number in range(1, limit + 1):
            video = season_dir / build_episode_filename(album.title, number)
            ep = Episode(album.id, number, f'S01E{number:02d}', album.plot)
            if self.state.episode_done(album_pk, number):
                # The file was downloaded under an older title, so its name no
                # longer matches the one derived from the current title; keep
                # the sidecar next to the video it actually describes.
                recorded = self._recorded_video_path(album_pk, number) or video
                # A duplicate written by an earlier run is stored as done, so it
                # has to be checked here too or it would never be replaced.
                twin = seen_content.duplicate_of(recorded)
                seen_content.record(number, recorded)
                if twin is None:
                    if not recorded.with_suffix('.nfo').exists():
                        ensure_show_files()
                        write_episode_nfo(recorded.with_suffix('.nfo'), album, ep,
                                          studio=site.studio)
                    done += 1
                    LOG.debug('album=%s ep=%s 已下载，跳过 (%s)', album.id, number, recorded.name)
                    continue
                if seen_content.owner(recorded) != number:
                    # Another episode records this same path, so removing it
                    # would take that episode's video away too.  Leave it in
                    # place rather than trading one wrong episode for two.
                    LOG.info('album=%s ep=%s 文件与第 %s 集共用，保留原文件',
                             album.id, number, twin)
                    if not recorded.with_suffix('.nfo').exists():
                        ensure_show_files()
                        write_episode_nfo(recorded.with_suffix('.nfo'), album, ep,
                                          studio=site.studio)
                    done += 1
                    continue
                self.state.mark_episode(album_pk, number, str(recorded), 'failed')
                redownloading.add(number)
                LOG.warning('album=%s ep=%s 已记录文件与第 %s 集内容相同，将重新下载',
                            album.id, number, twin)
                # Drop the copy so the download below fetches the real episode.
                for stale in (recorded, recorded.with_suffix('.nfo')):
                    stale.unlink(missing_ok=True)
                seen_content.forget(number)
            # A rename on the site must not trigger a re-download of episodes
            # that are already sitting in this folder under the old name.
            existing = self._find_episode_video(season_dir, number)
            if existing is None and video.exists():
                existing = video
            # While washing, an existing file is the old site's copy: keep it
            # until the new download succeeds, then replace/remove it instead
            # of adopting it as already downloaded.
            old_file = existing if rewash else None
            if existing is not None and not rewash:
                LOG.info('album=%s ep=%s 发现已有文件，校验中: %s',
                         album.id, number, existing.name)
                try:
                    info = probe_media(existing)
                    if validate_media(info, self.minimum_duration):
                        twin = seen_content.duplicate_of(existing)
                        if twin is None:
                            seen_content.record(number, existing)
                            self.state.mark_episode(album_pk, number, str(existing), 'done',
                                                    info.get('size', 0))
                            if not existing.with_suffix('.nfo').exists():
                                ensure_show_files()
                                write_episode_nfo(existing.with_suffix('.nfo'), album,
                                                  ep, studio=site.studio)
                            done += 1
                            LOG.info('album=%s ep=%s 已有文件有效，跳过下载 (%.0f 秒)',
                                     album.id, number, info.get('duration', 0))
                            continue
                        # Adopting it would leave two episodes holding the same
                        # video, so it is replaced by a fresh download instead.
                        if existing != video:
                            old_file = existing
                        LOG.warning('album=%s ep=%s 已有文件与第 %s 集内容相同，将重新下载: %s',
                                    album.id, number, twin, existing.name)
                    else:
                        LOG.warning('album=%s ep=%s 已有文件时长/轨道无效，将重新下载: %s',
                                    album.id, number, info)
                except Exception as exc:
                    LOG.warning('album=%s ep=%s 已有文件探测失败，将重新下载: %s',
                                album.id, number, exc)
            if number in locked_reasons:
                self.state.mark_episode(album_pk, number, str(video), 'locked')
                locked_episodes.append(number)
                continue
            if not force and number not in redownloading:
                failed_at = self.state.episode_failed_at(album_pk, number)
                if failed_at:
                    try:
                        age = datetime.now(timezone.utc) - datetime.fromisoformat(failed_at)
                    except ValueError:
                        age = None
                    if age is not None and age.total_seconds() < self.failure_cooldown_hours * 3600:
                        remaining_hours = (self.failure_cooldown_hours * 3600 - age.total_seconds()) / 3600
                        LOG.info('album=%s ep=%s 失败冷却中（剩余 %.1f 小时），跳过',
                                 album.id, number, remaining_hours)
                        continue
            LOG.info('album=%s [%s] 第 %d/%d 集 开始下载...', album.id, album.title, number, limit)
            last = None
            succeeded = False
            locked = False
            for attempt in range(1, self.retries + 1):
                try:
                    info = site.download_episode(
                        album.id, number, video,
                        minimum_duration=self.minimum_duration,
                        timeout=self.episode_timeout)
                    twin = seen_content.duplicate_of(video)
                    if twin is not None:
                        # The mirror served another episode's manifest.  Failing
                        # the episode is what gets it re-fetched; accepting the
                        # copy would leave an album that looks complete but is
                        # really one episode repeated.
                        video.unlink(missing_ok=True)
                        raise DuplicateEpisodeError(
                            f'第 {number} 集内容与第 {twin} 集完全相同，'
                            f'线路忽略了集数参数')
                    seen_content.record(number, video)
                    self.state.mark_episode(album_pk, number, str(video), 'done',
                                            info.get('size', 0))
                    ensure_show_files()
                    write_episode_nfo(video.with_suffix('.nfo'), album, ep,
                                      studio=site.studio)
                    if (old_file is not None and old_file != video
                            and old_file.exists()):
                        try:
                            old_file.unlink()
                            old_file.with_suffix('.nfo').unlink(missing_ok=True)
                            LOG.info('album=%s ep=%s 洗版已移除旧文件: %s',
                                     album.id, number, old_file.name)
                        except OSError as exc:
                            LOG.warning('album=%s ep=%s 旧文件移除失败: %s',
                                        album.id, number, exc)
                    done += 1
                    succeeded = True
                    size_mb = (info.get('size', 0) or 0) / (1024 * 1024)
                    LOG.info('album=%s [%s] 第 %d/%d 集 下载完成 (时长 %.0f秒, 大小 %.1fMB)',
                             album.id, album.title, number, limit, info.get('duration', 0), size_mb)
                    break
                except EpisodeLockedError as exc:
                    locked = True
                    last = exc
                    LOG.debug('album=%s ep=%s 需购买/登录，跳过: %s',
                              album.id, number, exc)
                    break
                except Exception as exc:
                    last = exc
                    err_msg = str(exc).lower()
                    is_permanent = any(k in err_msg for k in (
                        'empty video_url', 'play endpoint failed', 'not found', '404', '403',
                        'payment_required', 'guest_daily_limit_reached', '需要会员或购买',
                        '不存在', '已下架', '下架'
                    ))
                    LOG.warning('album=%s ep=%s attempt=%s failed=%s',
                                album.id, number, attempt, exc)
                    if is_permanent:
                        LOG.error('album=%s ep=%s permanent failure, skipping retries: %s',
                                  album.id, number, exc)
                        break
                    if attempt < self.retries:
                        delay = [5, 15, 30][min(attempt - 1, 2)]
                        LOG.info('album=%s ep=%s 将在 %d 秒后重试 (%d/%d)',
                                 album.id, number, delay, attempt + 1, self.retries)
                        time.sleep(delay)
            if locked:
                self.state.mark_episode(album_pk, number, str(video), 'locked')
                locked_episodes.append(number)
                continue
            if not succeeded:
                # Recorded even for permanent failures so the cooldown applies,
                # the WebUI shows the episode as failed, and later syncs do not
                # keep hammering a withdrawn episode.
                self.state.mark_episode(album_pk, number, str(video), 'failed')
                failed_episodes.append(number)
                LOG.error('album=%s ep=%s giving up after %s attempt(s): %s',
                          album.id, number, attempt, last)
        if locked_episodes:
            LOG.info('album=%s [%s] 跳过 %d 集需购买/登录: %s',
                     album.id, album.title, len(locked_episodes),
                     _format_episode_ranges(locked_episodes))
        if pre_existing:
            # An album folder that already carries tvshow.nfo has content from
            # an earlier run: refresh its show files so a Continuing -> Ended
            # flip (or a title change) still reaches Emby even when this sync
            # added no new episode.
            ensure_show_files()
        if rewash and self.state.album_is_complete(album_pk, album.episode_count):
            self.state.clear_rewash(album_pk)
            LOG.info('album=%s [%s] 洗版完成', album.id, album.title)
        if pending and done == limit:
            LOG.info('album=%s [%s] 全部 %d 集已下载完毕', album.id, album.title, limit)
        if failed_episodes:
            LOG.error('album=%s finished with %d failed episodes: %s',
                      album.id, len(failed_episodes), failed_episodes)
        return done, failed_episodes

    def repair_orphaned_albums(self, *, max_episodes: int | None = None,
                               download: bool = True) -> dict:
        """Re-home albums whose site was removed (e.g. huangdou) to a site that
        still has the same title; clear stale origin_site and fill missing
        episodes from the new site while keeping already downloaded files.
        """
        registered = {site.name for site in self.sites}
        self._orphan_deferred_pks = set()
        cleared = self.state.clear_unregistered_origin(registered)
        rows = self.state.albums_with_unregistered_site(registered)
        summary = {'origin_cleared': cleared, 'matched': 0, 'unmatched': 0,
                   'skipped': 0, 'blocked': 0, 'episodes_done': 0, 'failed': 0}
        if not rows:
            return summary
        now = datetime.now(timezone.utc)
        due_rows: list[dict] = []
        for row in rows:
            checked = row.get('orphan_checked_at') or ''
            if checked:
                try:
                    age = (now - datetime.fromisoformat(checked)).total_seconds()
                except ValueError:
                    age = None
                if age is not None and age < self.recheck_days * 86400:
                    summary['skipped'] += 1
                    continue
            due_rows.append(row)
        if not due_rows:
            hidden = self.state.hide_unregistered_albums(registered)
            if hidden:
                summary['hidden'] = hidden
                LOG.info('已隐藏 %d 部未迁移的停用站点专辑（保留媒体文件）', hidden)
            return summary
        LOG.info('发现已停用站点的专辑 %d 部（其中 %d 部待匹配），尝试从其它站点补全',
                 len(rows), len(due_rows))
        for site in self.sites:
            if site.name in self._refreshed_sites:
                continue
            try:
                site.refresh()
                self._refreshed_sites.add(site.name)
            except Exception as exc:
                LOG.warning('站点 %s 线路解析失败，跳过本站点匹配: %s', site.name, exc)
        for row in due_rows:
            album_pk = int(row['id'])
            title = str(row.get('title') or '').strip()
            if not title:
                self.state.mark_orphan_checked(album_pk)
                summary['skipped'] += 1
                continue
            norm_title = _normalize_title(title)
            max_done = self.state.album_max_done_episode(album_pk)
            match = None
            search_error = False
            for site in self.sites:
                try:
                    refs = site.search_albums(title)
                except Exception as exc:
                    search_error = True
                    LOG.warning('站点 %s 搜索 %s 失败: %s', site.name, title, exc)
                    continue
                for ref in refs:
                    cand = ref.album
                    cand_title = str((cand.title if cand else ref.title) or '').strip()
                    if not cand_title or _normalize_title(cand_title) != norm_title:
                        continue
                    album = cand
                    if album is None:
                        category = site.categories[0]
                        try:
                            album = site.fetch_album(ref.id, category,
                                                     is_origin=ref.is_origin)
                        except Exception as exc:
                            search_error = True
                            LOG.warning('站点 %s 抓取详情 %s 失败: %s',
                                        site.name, ref.id, exc)
                            continue
                    if _normalize_title(album.title) != norm_title:
                        continue
                    if max_done and album.episode_count < max_done:
                        LOG.warning('album=%s [%s] 站点 %s 匹配到的集数(%d)少于已下载最大集(%d)，跳过',
                                    row['data_id'], title, site.name,
                                    album.episode_count, max_done)
                        continue
                    category = next((c for c in site.categories
                                     if c.name == album.category),
                                    site.categories[0])
                    match = (site, album, category)
                    break
                if match:
                    break
            if not match:
                if search_error:
                    summary['failed'] += 1
                    self._orphan_deferred_pks.add(album_pk)
                    LOG.warning('album=%s [%s] 搜索其他站点时发生错误，稍后重试',
                                row['data_id'], title)
                    continue
                summary['unmatched'] += 1
                self.state.mark_orphan_checked(album_pk)
                LOG.warning('album=%s [%s] 原站点 %s 已停用，其它站点未找到同名专辑',
                            row['data_id'], title, row['site_name'])
                continue
            site, album, category = match
            if tags_blocked(album.tags, self.blocked_tags):
                self.state.set_album_tags(row['site_name'], row['data_id'], album.tags)
                self.state.mark_orphan_checked(album_pk)
                summary['blocked'] += 1
                LOG.info('album=%s [%s] 匹配到的站点 %s 专辑标签命中屏蔽词，跳过',
                         album.id, album.title, site.name)
                continue
            old_dir = row.get('directory') or ''
            try:
                self.state.rehome_album(
                    album_pk, site_name=site.name, data_id=album.id,
                    category=category.name, title=album.title,
                    episode_count=album.episode_count, ended=album.ended,
                    origin_site='', directory=old_dir,
                    tags=album.tags, online_at=album.online_at,
                    updated_at=album.updated_at)
            except Exception as exc:
                summary['failed'] += 1
                self.state.mark_orphan_checked(album_pk)
                LOG.exception('album=%s 迁移到站点 %s 失败: %s',
                              row['data_id'], site.name, exc)
                continue
            album_dir = self._relocate_album_dir(album, category, album_pk, old_dir)
            if str(album_dir) != old_dir:
                self.state.set_album_directory(site.name, album.id, str(album_dir))
            self.remove_display_info(row['site_name'], row['data_id'])
            summary['matched'] += 1
            LOG.info('album=%s [%s] 已从停用站点 %s 迁移到站点 %s（已清空原创站点值）',
                     album.id, album.title, row['site_name'], site.name)
            if download:
                # A partially downloaded album should be completed even if it
                # was never subscribed; otherwise respect the subscription flag.
                has_done = self.state.album_done_count(album_pk) > 0
                try:
                    done, failed = self.download_album(
                        site, album, album_pk, album_dir,
                        max_episodes=max_episodes, force=has_done)
                    self.settle_display_files(site, album, album_pk, album_dir, done)
                    summary['episodes_done'] += done
                    if failed:
                        summary['failed'] += 1
                except Exception as exc:
                    summary['failed'] += 1
                    LOG.exception('album=%s 补全下载失败: %s', album.id, exc)
        hidden = self.state.hide_unregistered_albums(registered)
        if hidden:
            summary['hidden'] = hidden
            LOG.info('已隐藏 %d 部未迁移的停用站点专辑（保留媒体文件，可在“仅已删除”中恢复）',
                     hidden)
        LOG.info('停用站点专辑修复完成: %s', summary)
        return summary

    def retry_failed_albums(self, *, site_name: str | None = None,
                            data_id: int | str | None = None,
                            metadata_only: bool = False,
                            max_episodes: int | None = None
                            ) -> tuple[list[dict], int]:
        """Force a re-download for every album that still has failed episodes.

        The download phase runs with ``force=True`` so both the subscription
        check and the failure cooldown are bypassed; otherwise the just-failed
        episodes would be skipped until the next scheduled sync.  Each owning
        site is refreshed once, not once per album.
        """
        rows = self.state.albums_with_failed(site_name, data_id)
        if not rows:
            LOG.info('没有失败剧集需要重试')
            return [], 0
        LOG.info('开始重试失败剧集: %d 部专辑', len(rows))
        sites_by_name = {site.name: site for site in self.sites}
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row['site_name'], []).append(row)

        results: list[dict] = []
        failures = 0
        for owner, albums in grouped.items():
            site = sites_by_name.get(owner)
            if site is None:
                LOG.warning('重试失败剧集: 站点 %s 未注册，跳过 %d 部专辑',
                            owner, len(albums))
                failures += len(albums)
                continue
            try:
                site.refresh()
                self._refreshed_sites.add(site.name)
            except Exception as exc:
                LOG.exception('站点 %s 线路解析失败，跳过本站点重试: %s', site.name, exc)
                failures += len(albums)
                continue
            for row in albums:
                album_id = row['data_id']
                category = next((c for c in site.categories
                                 if c.name == row['category']), site.categories[0])
                LOG.info('重试失败剧集: 站点=%s album=%s [%s] 失败 %s 集',
                         site.name, album_id, row['title'], row['failed_count'])
                try:
                    result, album, album_pk = self.sync_album_metadata(
                        site, album_id, category,
                        metadata_only=metadata_only,
                        max_episodes=max_episodes)
                except Exception as exc:
                    failures += 1
                    LOG.exception('重试 album=%s (site=%s) 元数据失败: %s',
                                  album_id, site.name, exc)
                    continue
                results.append(result)
                if album is None or album_pk is None or metadata_only:
                    continue
                try:
                    done, failed_episodes = self.download_album(
                        site, album, album_pk, Path(result['directory']),
                        max_episodes=max_episodes, force=True)
                except Exception as exc:
                    failures += 1
                    LOG.exception('重试 album=%s (site=%s) 下载失败: %s',
                                  album_id, site.name, exc)
                    continue
                self.settle_display_files(site, album, album_pk,
                                          Path(result['directory']), done)
                result['episodes_done'] = done
                if failed_episodes:
                    result['failed_episodes'] = failed_episodes
                    failures += 1
        LOG.info('重试失败剧集完成: 专辑=%d 失败=%d', len(results), failures)
        return results, failures

    def delete_unregistered_site_albums(self, *, exclude_pks: set[int] | None = None) -> dict:
        """Remove every album row/file whose owning site is no longer registered."""
        registered = {site.name for site in self.sites}
        rows = self.state.albums_from_unregistered_sites(
            registered, exclude_pks=exclude_pks)
        albums = episodes = directories = 0
        for row in rows:
            site_name = row['site_name']
            data_id = row['data_id']
            directories += self._remove_album_files(
                site_name, data_id, row.get('directory') or '')
            episodes += self.state.delete_album(int(row['id']))
            albums += 1
            LOG.info('已删除未对接站点专辑数据: %s-%s [%s]',
                     site_name, data_id, row['title'])
        if albums:
            LOG.info('未对接站点专辑数据清理完成: 专辑=%d 剧集=%d 目录=%d',
                     albums, episodes, directories)
        return {'albums': albums, 'episodes': episodes,
                'directories': directories}

    def scan(self, *, metadata_only=False, only_id=None, only_site=None,
             max_albums=None, max_episodes=None):
        # First compatibility pass for pre-sidecar layouts (cheap check when
        # already migrated).  --only-id debug runs and --metadata-only (whose
        # whole point is writing NFOs/covers into the media library) skip it.
        if only_id is None and not metadata_only:
            self.migrate_legacy_display_dirs()
        self._refreshed_sites.clear()
        registered = {site.name for site in self.sites}
        LOG.info('当前对接站点 %d 个: %s', len(registered),
                 ', '.join(sorted(registered)))
        force = only_id is not None
        if only_id is not None:
            batches = self._iter_only_id(only_id, only_site)
        else:
            batches = self.iter_discovery()
        # With a bare --only-id every site is tried; stop at the first site that
        # actually resolves the album so a matching ID elsewhere is not touched.
        stop_after_first = force and not only_site
        results: list[dict] = []
        # Albums whose metadata is complete, grouped for phase 2.  Downloads
        # start only after this list is filled by every site.
        pending_downloads: list[tuple[IAiShortVideoSite, Album, int, Path, dict]] = []
        failures = 0
        skipped_complete = 0
        processed = 0
        stop = False
        LOG.info('元数据阶段开始（榜单按页抓取并即时入库, metadata_only=%s）',
                 metadata_only)
        for site, refs, category in batches:
            for ref in refs:
                if max_albums and processed >= max_albums:
                    stop = True
                    break
                processed += 1
                album_id = ref.id
                LOG.info('元数据进度 #%d: 站点=%s album=%s',
                         processed, site.name, album_id)
                if not force and self._complete_and_fresh(site.name, album_id):
                    skipped_complete += 1
                    LOG.info('album=%s 已完成且 %d 天内复查过，跳过',
                             album_id, self.recheck_days)
                    continue
                try:
                    result, album, album_pk = self.sync_album_metadata(
                        site, album_id, category, metadata_only=metadata_only,
                        max_episodes=max_episodes, is_origin=ref.is_origin,
                        album_hint=ref.album)
                except Exception as exc:
                    failures += 1
                    LOG.exception('sync album metadata %s (site=%s) failed: %s',
                                  album_id, site.name, exc)
                    continue
                results.append(result)
                if album is not None and album_pk is not None:
                    pending_downloads.append(
                        (site, album, album_pk, Path(result['directory']), result))
                    if stop_after_first:
                        LOG.info('--only-id 已由站点 %s 解析成功，跳过其余站点', site.name)
                        stop = True
                        break
            if max_albums and processed >= max_albums:
                stop = True
            if stop:
                # Do not ask the discovery generator for another page/batch.
                break
        LOG.info('所有站点元数据阶段完成: 成功 %d 部，进入下载阶段 %d 部',
                 len(results), len(pending_downloads))
        repair_ok = True
        if only_id is None:
            try:
                self.repair_orphaned_albums(max_episodes=max_episodes,
                                            download=not metadata_only)
            except Exception as exc:
                repair_ok = False
                LOG.exception('修复停用站点专辑失败: %s', exc)
        if not metadata_only:
            LOG.info('下载阶段开始')
            for index, (site, album, album_pk, album_dir, result) in enumerate(pending_downloads, 1):
                LOG.info('下载进度 %d/%d: 站点=%s album=%s',
                         index, len(pending_downloads), site.name, album.id)
                try:
                    done, failed_episodes = self.download_album(
                        site, album, album_pk, album_dir,
                        max_episodes=max_episodes, force=force)
                except Exception as exc:
                    failures += 1
                    LOG.exception('download album %s (site=%s) failed: %s',
                                  album.id, site.name, exc)
                    continue
                self.settle_display_files(site, album, album_pk, album_dir, done)
                result['episodes_done'] = done
                if failed_episodes:
                    result['failed_episodes'] = failed_episodes
                    failures += 1
        if (only_id is None and not metadata_only and not max_albums
                and repair_ok):
            try:
                self.delete_unregistered_site_albums(
                    exclude_pks=self._orphan_deferred_pks)
            except Exception as exc:
                LOG.exception('清理未对接站点专辑数据失败: %s', exc)
        episodes_done = sum(r.get('episodes_done', 0) for r in results)
        LOG.info('sync finished synced=%d failures=%d skipped=%d episodes=%d',
                 len(results), failures, skipped_complete, episodes_done)
        return results, failures


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def run_daemon(config: dict, schedule: str, web_port: int = 8099,
               metadata_only: bool = False) -> int:
    import uvicorn

    from .web.app import (
        create_app,
        mark_sync_finished,
        release_sync,
        set_shared_state,
        try_acquire_sync,
    )
    from .web.log_handler import LogBuffer

    log_buf = LogBuffer()
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    log_buf.setFormatter(formatter)
    root_logger = logging.getLogger('HGXZ')
    root_logger.addHandler(log_buf)

    log_dir_str = config.get('log', {}).get('directory', '')
    if log_dir_str:
        log_dir = Path(log_dir_str)
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_dir / 'hgxz.log', when='midnight', backupCount=30,
            encoding='utf-8')
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    archiver = Archiver(config)
    archiver_ref = [archiver]
    set_shared_state(archiver.state, log_buf, archiver_ref,
                     metadata_only=metadata_only)
    mode = '仅刷新元数据（不下载视频）' if metadata_only else '完整同步'
    LOG.info('常驻模式: 每日 %s 执行%s, WebUI 端口 %s', schedule, mode, web_port)

    from .web.app import _sync_status

    try:
        hour, minute = (int(part) for part in schedule.split(':'))
    except ValueError:
        LOG.error('invalid --schedule %r, expected HH:MM', schedule)
        return 1

    def sync_loop():
        while True:
            # Manual syncs (WebUI) and this loop must never run concurrently:
            # they would download the same episode into the same .part file.
            if not try_acquire_sync():
                LOG.warning('scheduled sync skipped: another sync is already running')
            else:
                try:
                    LOG.info('定时任务开始: %s', mode)
                    archiver.scan(metadata_only=metadata_only)
                    mark_sync_finished()
                except Exception as exc:
                    _sync_status['last_error'] = str(exc)
                    LOG.exception('sync failed')
                finally:
                    release_sync()

            now = datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            LOG.info('next sync at %s (%.0f seconds from now)',
                     target.strftime('%Y-%m-%d %H:%M:%S'), wait_seconds)
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(30)

    sync_thread = threading.Thread(target=sync_loop, daemon=True, name='sync-daemon')
    sync_thread.start()

    LOG.info('WebUI starting on port %s', web_port)
    app = create_app()
    uvicorn.run(app, host='0.0.0.0', port=web_port, log_level='warning')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog='HGXZ', description='黄果下载')
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--metadata-only', action='store_true')
    parser.add_argument('--only-id', type=str,
                        help='站点内专辑 ID（数字、UUID 或站点内字符串 ID）')
    parser.add_argument('--only-site',
                        help='与 --only-id 配合，指定专辑所属站点（如 huangguo / 51hub）')
    parser.add_argument('--max-albums', type=int)
    parser.add_argument('--max-episodes', type=int)
    parser.add_argument('--rebuild-covers', action='store_true')
    parser.add_argument('--scan-existing', action='store_true',
                        help='扫描媒体目录，将已有视频注册到状态库')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--daemon', action='store_true',
                        default=os.environ.get('DAEMON', '').lower() in ('1', 'true', 'yes'),
                        help='常驻运行：启动后同步一次，之后每天定时同步，同时开启 WebUI')
    parser.add_argument('--schedule', default=os.environ.get('SCHEDULE', '03:30'),
                        help='--daemon 模式下的每日同步时间 HH:MM')
    parser.add_argument('--port', type=int, default=8099,
                        help='WebUI 端口（默认 8099）')
    args = parser.parse_args()

    log_level = os.environ.get('LOG_LEVEL', 'INFO').upper()
    logging.basicConfig(level=getattr(logging, log_level, logging.INFO),
                        format='%(asctime)s %(levelname)s %(message)s')
    umask_val = os.environ.get('UMASK')
    if umask_val:
        try:
            os.umask(int(umask_val, 8))
        except Exception as exc:
            logging.getLogger('HGXZ').warning('failed to set umask=%s: %s', umask_val, exc)
    config = load_config(Path(args.config))
    LOG.info('配置已加载: %s', Path(args.config).resolve())
    only_id = (normalize_data_id(args.only_id)
               if args.only_id is not None else None)
    LOG.info('启动参数: metadata_only=%s only_id=%s only_site=%s max_albums=%s max_episodes=%s daemon=%s',
             args.metadata_only, only_id, args.only_site, args.max_albums,
             args.max_episodes, args.daemon)

    if args.daemon:
        return run_daemon(config, args.schedule, args.port,
                          metadata_only=args.metadata_only)

    if args.scan_existing:
        from .scanner import scan_existing
        state = StateDB(Path(config['state']['database']))
        try:
            result = scan_existing(
                Path(config['download']['root']), state,
                float(config['download'].get('minimum_duration', 3)))
        finally:
            state.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.rebuild_covers:
        from .rebuild_covers import rebuild
        result = rebuild(Path(config['download']['root']), create_sites())
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['failed'] == 0 else 1

    archiver = Archiver(config)
    try:
        results, failures = archiver.scan(
            metadata_only=args.metadata_only, only_id=only_id,
            only_site=args.only_site, max_albums=args.max_albums,
            max_episodes=args.max_episodes)
    finally:
        archiver.close()
    if args.json:
        print(json.dumps({'results': results, 'failures': failures},
                         ensure_ascii=False, indent=2))
    return 0 if failures == 0 else 2


if __name__ == '__main__':
    raise SystemExit(main())
