from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .core import DEFAULT_BLOCKED_TAGS


def _parse_tags(raw: str) -> list[str]:
    """Decode the stored JSON tag array (tolerating legacy comma lists)."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = None
    if isinstance(value, list):
        return [str(tag) for tag in value if str(tag)]
    return [tag.strip() for tag in str(raw).split(',') if tag.strip()]


class StateDB:
    def __init__(self, path: Path,
                 blocked_tags: tuple[str, ...] | list[str] | None = None):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Runtime-configurable tag blocklist (config.json filter.blocked_tags).
        self.blocked_tags = (tuple(blocked_tags) if blocked_tags is not None
                             else DEFAULT_BLOCKED_TAGS)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        # Multiple threads share this connection (scheduled sync, manual sync,
        # request handlers); wait for a busy writer instead of failing.
        self.conn.execute('PRAGMA busy_timeout=10000')
        self._lock = threading.RLock()
        # Site names registered in this build; rows from other (removed) sites
        # may be adopted by a registered site with the same title.
        self.registered_sites: set[str] | None = None
        # State tables carry a j_ prefix.  Older databases may still contain
        # albums/episodes with a different schema; they are simply ignored --
        # there is no migration.
        self.conn.executescript('''
        CREATE TABLE IF NOT EXISTS j_albums (
          -- Internal autoincrement key: album IDs are only unique per site,
          -- so the site's own ID lives in ``data_id``.
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          -- Site album ID: numeric on hg-* sites, text/UUID on other sites.
          -- INTEGER affinity keeps numeric IDs numeric while UUID text stays text.
          data_id INTEGER NOT NULL,
          category TEXT NOT NULL,
          title TEXT NOT NULL,
          episode_count INTEGER NOT NULL DEFAULT 0,
          ended INTEGER NOT NULL DEFAULT 0,
          directory TEXT NOT NULL DEFAULT '',
          site_name TEXT NOT NULL DEFAULT '',
          origin_site TEXT NOT NULL DEFAULT '',
          -- Release / last-update times reported by the site, normalized to
          -- YYYY-MM-DD[ HH:MM[:SS]] so text ordering is chronological.
          online_at TEXT NOT NULL DEFAULT '',
          updated_at TEXT NOT NULL DEFAULT '',
          -- Site tags as a JSON array (empty string when the source has none).
          tags TEXT NOT NULL DEFAULT '',
          -- Soft-delete flag: the row and episode history stay, but the album
          -- is skipped by sync and hidden from the WebUI.
          deleted INTEGER NOT NULL DEFAULT 0,
          subscribe INTEGER NOT NULL DEFAULT 0,
          -- Re-download (洗版) state after an original site takes over a row
          -- from another site: 0 = none, 1 = pending reset, 2 = in progress.
          rewash INTEGER NOT NULL DEFAULT 0,
          -- Last time an orphan-site album search was attempted.
          orphan_checked_at TEXT NOT NULL DEFAULT '',
          last_checked_at TEXT,
          last_changed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS j_episodes (
          -- References j_albums.id (the internal key), not the site data id.
          album_id INTEGER NOT NULL,
          episode INTEGER NOT NULL,
          path TEXT NOT NULL,
          status TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          size_bytes INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(album_id, episode)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_j_albums_site_data ON j_albums(site_name, data_id);
        CREATE INDEX IF NOT EXISTS idx_j_albums_category ON j_albums(category);
        CREATE INDEX IF NOT EXISTS idx_j_albums_title ON j_albums(title);
        CREATE INDEX IF NOT EXISTS idx_j_albums_site_name ON j_albums(site_name);
        CREATE INDEX IF NOT EXISTS idx_j_albums_origin_site ON j_albums(origin_site);
        ''')
        # Existing state databases predate later columns; add them in place
        # instead of requiring a fresh database.
        existing = {row['name'] for row in
                    self.conn.execute('PRAGMA table_info(j_albums)')}
        migrations = {
            'online_at': "TEXT NOT NULL DEFAULT ''",
            'updated_at': "TEXT NOT NULL DEFAULT ''",
            'tags': "TEXT NOT NULL DEFAULT ''",
            'deleted': 'INTEGER NOT NULL DEFAULT 0',
            'rewash': 'INTEGER NOT NULL DEFAULT 0',
            'orphan_checked_at': "TEXT NOT NULL DEFAULT ''",
        }
        for column, ddl in migrations.items():
            if column not in existing:
                self.conn.execute(
                    f'ALTER TABLE j_albums ADD COLUMN {column} {ddl}')
        self.conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _blocked_clause(self, alias: str = '') -> tuple[str, list[str]]:
        """SQL fragment excluding albums carrying a blocked tag (JSON text)."""
        prefix = f'{alias}.' if alias else ''
        clause = ' AND '.join(f"{prefix}tags NOT LIKE ?"
                              for _ in self.blocked_tags)
        return clause or '1=1', [f'%{tag}%' for tag in self.blocked_tags]

    def _registered_sites_clause(self, alias: str = '') -> tuple[str, list[str]]:
        """SQL fragment limiting rows to currently registered sites."""
        sites = self.registered_sites
        if not sites:
            return '', []
        prefix = f'{alias}.' if alias else ''
        placeholders = ','.join('?' for _ in sites)
        return f'{prefix}site_name IN ({placeholders})', sorted(sites)

    def _row_blocked(self, row: sqlite3.Row) -> bool:
        raw = row['tags'] or ''
        return any(tag in raw for tag in self.blocked_tags)

    def blocked_albums(self) -> list[dict]:
        """Album rows currently matching the tag blocklist."""
        patterns = [f'%{tag}%' for tag in self.blocked_tags]
        if not patterns:
            return []
        clause = ' OR '.join('tags LIKE ?' for _ in patterns)
        with self._lock:
            return [dict(row) for row in self.conn.execute(
                f'SELECT * FROM j_albums WHERE {clause}', patterns)]

    def delete_album(self, album_pk: int) -> int:
        """Delete one album row and its episode rows; returns episode count."""
        with self._lock:
            cursor = self.conn.execute(
                'DELETE FROM j_episodes WHERE album_id=?', (int(album_pk),))
            self.conn.execute('DELETE FROM j_albums WHERE id=?', (int(album_pk),))
            self.conn.commit()
            return cursor.rowcount

    def delete_episodes(self, album_pk: int) -> int:
        """Drop only the episode rows, keep the album row; returns count."""
        with self._lock:
            cursor = self.conn.execute(
                'DELETE FROM j_episodes WHERE album_id=?', (int(album_pk),))
            self.conn.commit()
            return cursor.rowcount

    def upsert_album(self, data_id: int | str, category: str, title: str,
                     episode_count: int, ended: bool, directory: str = '',
                     *, site_name: str = '',
                     origin_site: str = '',
                     online_at: str = '',
                     updated_at: str = '',
                     tags: list[str] | None = None) -> tuple[int, str] | None:
        """Insert or update one album and resolve cross-site same-title copies.

        Identity is ``(site_name, data_id)``: sites have independent album-ID
        spaces, so the same ``data_id`` on two sites is two different shows.
        ``j_albums.id`` is an internal autoincrement key shared with
        ``j_episodes`` and the WebUI routes.

        When another site already owns an album with the same title:
        - incoming album is not its site's original -> ignore it (return None);
        - incoming album is its site's original -> take the record over,
          keeping its internal id, episodes and directory.

        Returns ``(album_pk, directory)``, or ``None`` when ignored.
        """
        now = self._now()
        tags_json = json.dumps(list(tags), ensure_ascii=False) if tags else ''
        with self._lock:
            row = self.conn.execute(
                'SELECT * FROM j_albums WHERE site_name=? AND data_id=?',
                (site_name, data_id)).fetchone()
            if row is not None:
                directory = row['directory'] or directory
                self._update_album(row, data_id, category, title, episode_count,
                                   ended, directory, site_name, origin_site,
                                   online_at, updated_at, tags_json, now)
                self.conn.commit()
                return int(row['id']), directory

            if site_name and title:
                candidates = self.conn.execute(
                    'SELECT * FROM j_albums WHERE title=? AND site_name != ? '
                    'AND deleted=0 ORDER BY id', (title, site_name)).fetchall()
                other = None
                if candidates:
                    other = next((row for row in candidates
                                  if self._row_orphaned(row)), candidates[0])
                if other is not None:
                    incoming_original = bool(origin_site) and origin_site == site_name
                    registered = self.registered_sites
                    other_site = (other['site_name'] or '').strip()
                    other_origin = (other['origin_site'] or '').strip()
                    site_gone = (registered is not None
                                 and other_site not in registered)
                    origin_gone = (registered is not None and bool(other_origin)
                                   and other_origin not in registered)
                    other_is_registered_original = (
                        bool(other_origin)
                        and (registered is None or other_origin in registered))
                    directory = other['directory'] or directory

                    def progress_greater() -> bool:
                        return int(episode_count or 0) > int(other['episode_count'] or 0)

                    def replace_row(new_origin: str, *, rewash: int | None) -> tuple[int, str]:
                        self._update_album(other, data_id, category, title,
                                           episode_count, ended, directory,
                                           site_name, new_origin,
                                           online_at, updated_at, tags_json, now,
                                           identity_changed=True,
                                           replace_origin=True,
                                           rewash_override=rewash)
                        self.conn.commit()
                        return int(other['id']), directory

                    if origin_gone:
                        # The album's original site no longer exists: overwrite
                        # with the current site's data and clear the origin flag.
                        return replace_row(
                            origin_site if incoming_original else '',
                            rewash=0 if not incoming_original else None)
                    if incoming_original:
                        # Current site's original takes the row over; keep its
                        # existing episodes and mark it for re-download.
                        return replace_row(origin_site,
                                           rewash=0 if site_gone else None)
                    if other_is_registered_original:
                        # Never let a non-original mirror overwrite another
                        # registered site's original album.
                        return None
                    if site_gone:
                        # Old owner is gone but this is non-original data:
                        # replace only when progress is greater, clear origin.
                        if not progress_greater():
                            return None
                        return replace_row('', rewash=0)
                    # Both sides are non-original: replace only when the current
                    # site has more episodes.
                    if not progress_greater():
                        return None
                    return replace_row('', rewash=0)

            cursor = self.conn.execute('''
              INSERT INTO j_albums(data_id,category,title,episode_count,ended,
                                   directory,site_name,origin_site,
                                   online_at,updated_at,tags,
                                   last_checked_at,last_changed_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ''', (data_id, category, title, episode_count, int(ended), directory,
                  site_name, origin_site, online_at, updated_at, tags_json,
                  now, now))
            self.conn.commit()
            return int(cursor.lastrowid), directory

    def _sanitize_origin(self, origin_site: str) -> str:
        """Drop an origin marker pointing at a site that is not registered."""
        origin = (origin_site or '').strip()
        registered = self.registered_sites
        if origin and registered is not None and origin not in registered:
            return ''
        return origin

    def _row_orphaned(self, row: sqlite3.Row) -> bool:
        """True when the row's site or origin site is no longer registered."""
        registered = self.registered_sites
        if registered is None:
            return False
        site = (row['site_name'] or '').strip()
        origin = (row['origin_site'] or '').strip()
        return site not in registered or (bool(origin) and origin not in registered)

    def _update_album(self, row: sqlite3.Row, data_id: int | str, category: str,
                      title: str, episode_count: int, ended: bool,
                      directory: str, site_name: str, origin_site: str,
                      online_at: str, updated_at: str, tags: str,
                      now: str, identity_changed: bool = False, *,
                      replace_origin: bool = False,
                      rewash_override: int | None = None) -> None:
        changed = (identity_changed
                   or row['episode_count'] != episode_count
                   or bool(row['ended']) != bool(ended)
                   or row['title'] != title)
        # Empty incoming values never erase data learned earlier (the HTML
        # fallback and detail pages may not expose times/tags).
        # A takeover by the original site marks the album for re-download so
        # its videos are replaced by the original site's copies.
        if rewash_override is not None:
            rewash = rewash_override
        else:
            rewash = 1 if identity_changed else int(row['rewash'] or 0)
        new_origin = self._sanitize_origin(
            origin_site if replace_origin else (origin_site or row['origin_site']))
        self.conn.execute('''
          UPDATE j_albums SET data_id=?, category=?, title=?, episode_count=?,
            ended=?, directory=?, site_name=?, origin_site=?,
            online_at=?, updated_at=?, tags=?, rewash=?,
            last_checked_at=?, last_changed_at=?
          WHERE id=?
        ''', (data_id, category, title, episode_count, int(ended), directory,
              site_name, new_origin,
              online_at or row['online_at'], updated_at or row['updated_at'],
              tags or row['tags'], rewash,
              now, now if changed else row['last_changed_at'], row['id']))

    def clear_unregistered_origin(self, registered_sites: set[str]) -> int:
        """Clear origin_site values that point at a site no longer registered."""
        if not registered_sites:
            return 0
        placeholders = ','.join('?' for _ in registered_sites)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE j_albums SET origin_site='' WHERE origin_site <> '' "
                f"AND origin_site NOT IN ({placeholders})",
                sorted(registered_sites))
            self.conn.commit()
            return cur.rowcount

    def albums_with_unregistered_site(self, registered_sites: set[str]) -> list[dict]:
        """Album rows whose owning site is no longer registered."""
        if not registered_sites:
            return []
        placeholders = ','.join('?' for _ in registered_sites)
        with self._lock:
            rows = self.conn.execute(
                f'SELECT * FROM j_albums WHERE deleted=0 '
                f'AND site_name NOT IN ({placeholders}) ORDER BY id',
                sorted(registered_sites)).fetchall()
            return [dict(row) for row in rows]

    def albums_from_unregistered_sites(self, registered_sites: set[str],
                                       exclude_pks: set[int] | None = None) -> list[dict]:
        """Every album row (deleted included) whose owning site is not registered."""
        if not registered_sites:
            return []
        placeholders = ','.join('?' for _ in registered_sites)
        exclude = {int(pk) for pk in (exclude_pks or ())}
        with self._lock:
            rows = self.conn.execute(
                f'SELECT * FROM j_albums WHERE site_name NOT IN ({placeholders}) '
                f'ORDER BY id', sorted(registered_sites)).fetchall()
            return [dict(row) for row in rows
                    if int(row['id']) not in exclude]

    def hide_unregistered_albums(self, registered_sites: set[str]) -> int:
        """Soft-delete confirmed orphan-site albums so they leave the WebUI.

        Only rows whose orphan search already completed are hidden; rows whose
        search failed due to a transient error keep waiting for a retry.
        """
        if not registered_sites:
            return 0
        placeholders = ','.join('?' for _ in registered_sites)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE j_albums SET deleted=1, subscribe=0 "
                f"WHERE deleted=0 AND orphan_checked_at <> '' "
                f"AND site_name NOT IN ({placeholders})",
                sorted(registered_sites))
            self.conn.commit()
            return cur.rowcount

    def mark_orphan_checked(self, album_pk: int) -> None:
        """Record that an orphan-site search was attempted for this album."""
        with self._lock:
            self.conn.execute(
                'UPDATE j_albums SET orphan_checked_at=? WHERE id=?',
                (self._now(), int(album_pk)))
            self.conn.commit()

    def album_max_done_episode(self, album_pk: int) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(episode), 0) AS m FROM j_episodes "
                "WHERE album_id=? AND status='done'",
                (int(album_pk),)).fetchone()
            return int(row['m'] or 0)

    def rehome_album(self, album_pk: int, *, site_name: str,
                     data_id: int | str, category: str, title: str,
                     episode_count: int, ended: bool, origin_site: str = '',
                     directory: str | None = None,
                     tags: list[str] | None = None,
                     online_at: str = '', updated_at: str = '') -> str:
        """Move an album row to a registered site (clear stale origin site)."""
        now = self._now()
        tags_json = json.dumps(list(tags), ensure_ascii=False) if tags else ''
        with self._lock:
            row = self.conn.execute(
                'SELECT * FROM j_albums WHERE id=?', (int(album_pk),)).fetchone()
            if row is None:
                raise ValueError(f'album row {album_pk} not found')
            clash = self.conn.execute(
                'SELECT id FROM j_albums WHERE site_name=? AND data_id=? AND id<>?',
                (site_name, data_id, int(album_pk))).fetchone()
            if clash is not None:
                raise ValueError(
                    f'target album already exists: {site_name}-{data_id} '
                    f'(pk={clash["id"]})')
            target_dir = row['directory'] if directory is None else directory
            self.conn.execute('''
              UPDATE j_albums SET site_name=?, data_id=?, category=?, title=?,
                episode_count=?, ended=?, origin_site=?, directory=?, tags=?,
                online_at=?, updated_at=?, rewash=0, orphan_checked_at='',
                last_checked_at=?, last_changed_at=?
              WHERE id=?
            ''', (site_name, data_id, category, title, episode_count,
                  int(ended), origin_site, target_dir, tags_json,
                  online_at or row['online_at'], updated_at or row['updated_at'],
                  now, now, int(album_pk)))
            # Drop failed/locked/stale episode rows so they are retried from
            # the new site; keep done episodes (their files stay on disk).
            self.conn.execute(
                "DELETE FROM j_episodes WHERE album_id=? AND status != 'done'",
                (int(album_pk),))
            self.conn.commit()
            return target_dir

    def rewrite_episode_paths(self, album_pk: int, old_dir: Path | str,
                              new_dir: Path | str) -> int:
        """Rewrite recorded episode paths after moving an album folder."""
        old = Path(old_dir)
        new = Path(new_dir)
        updated = 0
        with self._lock:
            rows = self.conn.execute(
                'SELECT episode, path FROM j_episodes WHERE album_id=?',
                (int(album_pk),)).fetchall()
            for row in rows:
                try:
                    rel = Path(row['path']).relative_to(old)
                except ValueError:
                    continue
                self.conn.execute(
                    'UPDATE j_episodes SET path=? WHERE album_id=? AND episode=?',
                    (str(new / rel), int(album_pk), row['episode']))
                updated += 1
            self.conn.commit()
        return updated

    def set_subscribe(self, site_name: str, data_id: int | str, subscribe: bool) -> bool:
        """Update the local subscription flag; False when the album is unknown."""
        with self._lock:
            cursor = self.conn.execute(
                'UPDATE j_albums SET subscribe=? WHERE site_name=? AND data_id=?',
                (1 if subscribe else 0, site_name, data_id))
            self.conn.commit()
            return cursor.rowcount > 0

    def mark_album_deleted(self, site_name: str, data_id: int | str) -> bool:
        """Soft-delete an album: keep its row/history, hide it everywhere."""
        with self._lock:
            cursor = self.conn.execute(
                'UPDATE j_albums SET deleted=1, subscribe=0 '
                'WHERE site_name=? AND data_id=?',
                (site_name, data_id))
            self.conn.commit()
            return cursor.rowcount > 0

    def mark_album_undeleted(self, site_name: str, data_id: int | str,
                             subscribe: bool | None = None) -> bool:
        """Undo a soft-delete: bring the row back to the WebUI/sync flows.

        ``subscribe`` restores the subscription flag when given; ``None``
        leaves it untouched (the delete flow cleared it to 0).
        """
        with self._lock:
            if subscribe is None:
                cursor = self.conn.execute(
                    'UPDATE j_albums SET deleted=0 '
                    'WHERE site_name=? AND data_id=?',
                    (site_name, data_id))
            else:
                cursor = self.conn.execute(
                    'UPDATE j_albums SET deleted=0, subscribe=? '
                    'WHERE site_name=? AND data_id=?',
                    (1 if subscribe else 0, site_name, data_id))
            self.conn.commit()
            return cursor.rowcount > 0

    def set_album_tags(self, site_name: str, data_id: int | str,
                       tags: list[str]) -> bool:
        """Store tags for an already-known album; False when it is unknown.

        Used for blocked albums: they are never inserted or downloaded, but an
        existing row learns its tags so it disappears from the WebUI.
        """
        payload = json.dumps(list(tags), ensure_ascii=False) if tags else ''
        with self._lock:
            cursor = self.conn.execute(
                'UPDATE j_albums SET tags=? WHERE site_name=? AND data_id=?',
                (payload, site_name, data_id))
            self.conn.commit()
            return cursor.rowcount > 0

    def set_album_directory(self, site_name: str, data_id: int | str,
                            directory: str) -> None:
        with self._lock:
            self.conn.execute(
                'UPDATE j_albums SET directory=? WHERE site_name=? AND data_id=?',
                (directory, site_name, data_id))
            self.conn.commit()

    def mark_episode(self, album_id: int, episode: int, path: str, status: str,
                     size_bytes: int = 0) -> None:
        with self._lock:
            self.conn.execute('''
              INSERT INTO j_episodes(album_id,episode,path,status,updated_at,size_bytes) VALUES(?,?,?,?,?,?)
              ON CONFLICT(album_id,episode) DO UPDATE SET path=excluded.path,status=excluded.status,
                updated_at=excluded.updated_at,size_bytes=excluded.size_bytes
            ''', (album_id, episode, path, status, self._now(), max(0, int(size_bytes))))
            self.conn.commit()

    def episode_done(self, album_id: int, episode: int) -> bool:
        with self._lock:
            row = self.conn.execute(
                'SELECT status,path FROM j_episodes WHERE album_id=? AND episode=?',
                (album_id, episode)).fetchone()
            return bool(row and row['status'] == 'done' and Path(row['path']).exists())

    def episode_row(self, album_id: int, episode: int) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(
                'SELECT * FROM j_episodes WHERE album_id=? AND episode=?',
                (album_id, episode)).fetchone()

    def episode_failed_at(self, album_id: int, episode: int) -> str | None:
        with self._lock:
            row = self.conn.execute(
                'SELECT status,updated_at FROM j_episodes WHERE album_id=? AND episode=?',
                (album_id, episode)).fetchone()
            return row['updated_at'] if row and row['status'] == 'failed' else None

    def album_row(self, site_name: str, data_id: int | str) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(
                'SELECT * FROM j_albums WHERE site_name=? AND data_id=?',
                (site_name, data_id)).fetchone()

    def album_row_by_pk(self, album_pk: int) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(
                'SELECT * FROM j_albums WHERE id=?', (album_pk,)).fetchone()

    def begin_rewash(self, album_pk: int) -> int:
        """Mark existing done episodes stale and enter rewash state 2.

        Called once when a wash actually starts (the album is subscribed or
        manually forced), so unsubscribed albums keep their normal done state
        until the operator chooses to download them.
        """
        with self._lock:
            cursor = self.conn.execute(
                "UPDATE j_episodes SET status='stale' "
                "WHERE album_id=? AND status='done'", (int(album_pk),))
            self.conn.execute(
                'UPDATE j_albums SET rewash=2 WHERE id=?', (int(album_pk),))
            self.conn.commit()
            return cursor.rowcount

    def clear_rewash(self, album_pk: int) -> None:
        """Leave rewash state once every episode has the new copy."""
        with self._lock:
            self.conn.execute(
                'UPDATE j_albums SET rewash=0 WHERE id=?', (int(album_pk),))
            self.conn.commit()

    def album_pk(self, site_name: str, data_id: int | str) -> int | None:
        row = self.album_row(site_name, data_id)
        return int(row['id']) if row else None

    def album_done_count(self, album_pk: int) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM j_episodes WHERE album_id=? AND status='done'",
                (int(album_pk),)).fetchone()
            return int(row['c'] or 0)

    def album_is_complete(self, album_pk: int, episode_count: int) -> bool:
        with self._lock:
            rows = self.conn.execute(
                'SELECT episode,path,status FROM j_episodes WHERE album_id=?',
                (album_pk,)).fetchall()
            done = {row['episode']: row['path'] for row in rows if row['status'] == 'done'}
            if episode_count < 1 or len(done) < episode_count:
                return False
            return all(number in done and Path(done[number]).exists()
                       for number in range(1, episode_count + 1))

    def unfinished_albums(self) -> list[dict]:
        with self._lock:
            return [dict(x) for x in self.conn.execute(
                'SELECT * FROM j_albums WHERE ended=0 AND deleted=0 ORDER BY id')]

    def albums_with_directory(self) -> list[dict]:
        """Every album row that points at a folder (migration check)."""
        with self._lock:
            return [dict(x) for x in self.conn.execute(
                "SELECT * FROM j_albums WHERE directory <> '' AND deleted=0 "
                'ORDER BY id')]

    # ---- WebUI query methods ----

    _ALBUM_FROM = '''
      FROM j_albums a
      LEFT JOIN (
        SELECT album_id,
          SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_count,
          SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_count
        FROM j_episodes GROUP BY album_id
      ) e ON a.id = e.album_id
    '''

    # Whitelisted sort keys for the WebUI album list.  Each value lists the
    # columns compared in order.  ``auto`` prefers the source's update time
    # and falls back to its release time; ``updated`` sorts by update time
    # with release time as the tie-break.  Rows without a site time always
    # sort last, in both directions.
    _ALBUM_ORDERS = {
        'auto': ("COALESCE(NULLIF(a.updated_at, ''), NULLIF(a.online_at, ''))",),
        'updated': ("NULLIF(a.updated_at, '')", "NULLIF(a.online_at, '')"),
        'online': ("NULLIF(a.online_at, '')",),
    }

    @classmethod
    def _album_order(cls, order: str, descending: bool) -> str:
        """Build a whitelisted ORDER BY clause for one sort direction."""
        exprs = cls._ALBUM_ORDERS.get((order or 'auto').lower(),
                                      cls._ALBUM_ORDERS['auto'])
        direction = 'DESC' if descending else 'ASC'
        # ``expr IS NULL`` is 0 for real values and 1 for missing ones, so
        # albums without the site time stay at the bottom in both directions.
        parts = [f'({expr} IS NULL) ASC' for expr in exprs]
        parts += [f'{expr} {direction}' for expr in exprs]
        parts.append(f'a.id {direction}')
        return ', '.join(parts)

    def _album_where(self, category: str | None, status: str | None,
                     search: str | None, origin: str | None,
                     subscribe: bool | None = None,
                     deleted: str | None = None) -> tuple[str, list]:
        """Shared WHERE clause for the WebUI album list and its count."""
        where = ['1=1']
        # ``deleted`` filter: None/'' = normal albums only (default),
        # 'false' = normal only, 'true' = only soft-deleted, 'all' = both.
        if (deleted or '').lower() == 'true':
            where.append('a.deleted = 1')
        elif (deleted or '').lower() == 'all':
            pass
        else:
            where.append('a.deleted = 0')
        params: list = []
        blocked_sql, blocked_params = self._blocked_clause('a')
        site_sql, site_params = self._registered_sites_clause('a')
        if site_sql:
            blocked_sql += f' AND {site_sql}'
            blocked_params += site_params
        where.append(blocked_sql)
        params.extend(blocked_params)
        if category:
            where.append('a.category = ?')
            params.append(category)
        if search:
            where.append('a.title LIKE ?')
            params.append(f'%{search}%')
        if origin == 'original':
            where.append("a.origin_site != ''")
        elif origin == 'non_original':
            where.append("a.origin_site = ''")
        if subscribe is True:
            where.append('a.subscribe = 1')
        elif subscribe is False:
            where.append('a.subscribe = 0')
        if status == 'done':
            where.append('a.ended = 1 AND COALESCE(e.done_count, 0) >= a.episode_count'
                         ' AND a.episode_count > 0')
        elif status == 'failed':
            where.append('COALESCE(e.failed_count, 0) > 0')
        elif status == 'downloading':
            where.append('(a.ended = 0 OR COALESCE(e.done_count, 0) < a.episode_count)')
        return ' AND '.join(where), params

    def all_albums(self, category: str | None = None,
                   status: str | None = None,
                   search: str | None = None,
                   origin: str | None = None,
                   subscribe: bool | None = None,
                   order: str = 'auto',
                   descending: bool = True,
                   limit: int | None = None,
                   offset: int = 0,
                   deleted: str | None = None) -> list[dict]:
        where, params = self._album_where(category, status, search, origin,
                                          subscribe, deleted)
        order_sql = self._album_order(order, descending)
        query = ('SELECT a.*, COALESCE(e.done_count, 0) AS done_count, '
                 'COALESCE(e.failed_count, 0) AS failed_count'
                 + self._ALBUM_FROM + f' WHERE {where} ORDER BY {order_sql}')
        if limit is not None:
            query += ' LIMIT ? OFFSET ?'
            params += [int(limit), max(0, int(offset))]
        with self._lock:
            return [dict(row) for row in self.conn.execute(query, params)]

    def count_albums(self, category: str | None = None,
                     status: str | None = None,
                     search: str | None = None,
                     origin: str | None = None,
                     subscribe: bool | None = None,
                     deleted: str | None = None) -> int:
        where, params = self._album_where(category, status, search, origin,
                                          subscribe, deleted)
        query = 'SELECT COUNT(*) AS c' + self._ALBUM_FROM + f' WHERE {where}'
        with self._lock:
            return self.conn.execute(query, params).fetchone()['c']

    def album_with_episodes(self, site_name: str, data_id: int | str) -> dict | None:
        if self.registered_sites and site_name not in self.registered_sites:
            return None
        album = self.album_row(site_name, data_id)
        if not album or self._row_blocked(album):
            return None
        album_pk = int(album['id'])
        with self._lock:
            result = dict(album)
            result['tags'] = _parse_tags(result.get('tags') or '')
            episodes = self.conn.execute(
                'SELECT episode, path, status, updated_at, size_bytes '
                'FROM j_episodes WHERE album_id=? ORDER BY episode',
                (album_pk,)).fetchall()
            result['episodes'] = [dict(e) for e in episodes]
            done = sum(1 for e in episodes if e['status'] == 'done')
            failed = sum(1 for e in episodes if e['status'] == 'failed')
            result['done_count'] = done
            result['failed_count'] = failed
            return result

    def dashboard_stats(self) -> dict:
        blocked, blocked_params = self._blocked_clause()
        blocked_a, blocked_a_params = self._blocked_clause('a')
        site_sql, site_params = self._registered_sites_clause()
        site_sql_a, site_params_a = self._registered_sites_clause('a')
        if site_sql:
            blocked += f' AND {site_sql}'
            blocked_params += site_params
        if site_sql_a:
            blocked_a += f' AND {site_sql_a}'
            blocked_a_params += site_params_a
        with self._lock:
            albums = self.conn.execute(
                f'SELECT COUNT(*) AS c FROM j_albums WHERE {blocked} '
                f'AND deleted=0', blocked_params).fetchone()['c']
            total = self.conn.execute(
                f'SELECT COALESCE(SUM(episode_count), 0) AS c FROM j_albums '
                f'WHERE {blocked} AND deleted=0', blocked_params).fetchone()['c']
            done = self.conn.execute(
                f'''SELECT COUNT(*) AS c FROM j_episodes e
                    JOIN j_albums a ON a.id = e.album_id
                    WHERE e.status='done' AND {blocked_a} AND a.deleted=0''',
                blocked_a_params).fetchone()['c']
            failed = self.conn.execute(
                f'''SELECT COUNT(*) AS c FROM j_episodes e
                    JOIN j_albums a ON a.id = e.album_id
                    WHERE e.status='failed' AND {blocked_a} AND a.deleted=0''',
                blocked_a_params).fetchone()['c']
            ended = self.conn.execute(
                f'SELECT COUNT(*) AS c FROM j_albums WHERE ended=1 '
                f'AND {blocked} AND deleted=0', blocked_params).fetchone()['c']
            complete = self.conn.execute(f'''
                SELECT COUNT(*) AS c FROM j_albums a
                JOIN (SELECT album_id, SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS d
                      FROM j_episodes GROUP BY album_id) e ON e.album_id = a.id
                WHERE a.episode_count > 0 AND e.d >= a.episode_count
                  AND {blocked_a} AND a.deleted=0
            ''', blocked_a_params).fetchone()['c']
            bytes_total = self.conn.execute(
                f'''SELECT COALESCE(SUM(e.size_bytes), 0) AS c FROM j_episodes e
                    JOIN j_albums a ON a.id = e.album_id
                    WHERE e.status='done' AND {blocked_a} AND a.deleted=0''',
                blocked_a_params).fetchone()['c']
            categories = [row['category'] for row in self.conn.execute(
                f'SELECT DISTINCT category FROM j_albums WHERE {blocked} '
                f'AND deleted=0 ORDER BY category', blocked_params)]
            sites = [row['site_name'] for row in self.conn.execute(
                f'SELECT DISTINCT site_name FROM j_albums WHERE {blocked} '
                f'AND deleted=0 ORDER BY site_name', blocked_params)]
            subscribed = self.conn.execute(
                f'SELECT COUNT(*) AS c FROM j_albums WHERE subscribe=1 '
                f'AND {blocked} AND deleted=0', blocked_params).fetchone()['c']
            return {
                'albums': albums,
                'subscribed_albums': subscribed,
                'total_episodes': total,
                'done_episodes': done,
                'failed_episodes': failed,
                'ended_albums': ended,
                'complete_albums': complete,
                'downloaded_bytes': bytes_total,
                'categories': categories,
                'sites': sites,
            }

    def episode_stats(self, album_id: int) -> dict:
        """Per-album counters plus the most recent episode activity."""
        with self._lock:
            row = self.conn.execute('''
                SELECT
                  SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                  MAX(CASE WHEN status='done' THEN updated_at END) AS last_done_at,
                  COALESCE(SUM(CASE WHEN status='done' THEN size_bytes ELSE 0 END), 0) AS bytes
                FROM j_episodes WHERE album_id=?
            ''', (album_id,)).fetchone()
            return {
                'done': row['done'] or 0,
                'failed': row['failed'] or 0,
                'last_done_at': row['last_done_at'],
                'downloaded_bytes': row['bytes'] or 0,
            }

    def albums_with_failed(self, site_name: str | None = None,
                           data_id: int | str | None = None) -> list[dict]:
        """Albums that currently have at least one failed episode.

        ``site_name``/``data_id`` narrow the result to one album; the WebUI
        uses the unfiltered form to retry every failure from the dashboard.
        ``failed_count`` is included so callers can report the episode total.
        """
        clauses = ["e.status='failed'"]
        params: list = []
        if site_name is not None:
            clauses.append('a.site_name=?')
            params.append(site_name)
        if data_id is not None:
            clauses.append('a.data_id=?')
            params.append(data_id)
        where = ' AND '.join(clauses)
        blocked_sql, blocked_params = self._blocked_clause('a')
        site_sql, site_params = self._registered_sites_clause('a')
        if site_sql:
            blocked_sql += f' AND {site_sql}'
            blocked_params += site_params
        params += blocked_params
        query = f'''
          SELECT a.*, (
            SELECT COUNT(*) FROM j_episodes f
            WHERE f.album_id=a.id AND f.status='failed'
          ) AS failed_count
          FROM j_albums a
          WHERE EXISTS (SELECT 1 FROM j_episodes e
                        WHERE e.album_id=a.id AND {where})
            AND {blocked_sql} AND a.deleted=0
          ORDER BY a.id
        '''
        with self._lock:
            return [dict(row) for row in self.conn.execute(query, params)]

    def reset_failed(self, site_name: str | None = None,
                     data_id: int | str | None = None) -> int:
        """Drop failed episode rows; site/data_id narrow it to one album."""
        clauses = ["status='failed'"]
        params: list = []
        if site_name is not None:
            clauses.append('album_id IN (SELECT id FROM j_albums WHERE site_name=?)')
            params.append(site_name)
        if data_id is not None:
            clauses.append('album_id IN (SELECT id FROM j_albums WHERE data_id=?)')
            params.append(data_id)
        with self._lock:
            cur = self.conn.execute(
                'DELETE FROM j_episodes WHERE ' + ' AND '.join(clauses), params)
            self.conn.commit()
            return cur.rowcount

    def _album_where_site(self, site: str | None,
                          filters: dict) -> tuple[str, list]:
        """Build the shared WHERE clause and append the site filter."""
        extra = {'deleted': filters['deleted']} if 'deleted' in filters else {}
        where, params = self._album_where(
            filters.get('category'), filters.get('status'),
            filters.get('search'), filters.get('origin'),
            filters.get('subscribe'), **extra)
        if site:
            where += ' AND a.site_name = ?'
            params = [*params, site]
        return where, params

    def all_albums_site(self, *, site: str | None = None,
                        order: str = 'auto', descending: bool = True,
                        limit: int | None = None, offset: int = 0,
                        **filters) -> list[dict]:
        """Like :meth:`all_albums`, adding an optional site_name filter."""
        if not site:
            return self.all_albums(order=order, descending=descending,
                                   limit=limit, offset=offset, **filters)
        where, params = self._album_where_site(site, filters)
        order_sql = self._album_order(order, descending)
        query = ('SELECT a.*, COALESCE(e.done_count, 0) AS done_count, '
                 'COALESCE(e.failed_count, 0) AS failed_count'
                 + self._ALBUM_FROM + f' WHERE {where} ORDER BY {order_sql}')
        if limit is not None:
            query += ' LIMIT ? OFFSET ?'
            params += [int(limit), max(0, int(offset))]
        with self._lock:
            return [dict(row) for row in self.conn.execute(query, params)]

    def count_albums_site(self, *, site: str | None = None,
                          **filters) -> int:
        """Like :meth:`count_albums`, adding an optional site_name filter."""
        if not site:
            return self.count_albums(**filters)
        where, params = self._album_where_site(site, filters)
        query = 'SELECT COUNT(*) AS c' + self._ALBUM_FROM + f' WHERE {where}'
        with self._lock:
            return self.conn.execute(query, params).fetchone()['c']

    def close(self) -> None:
        with self._lock:
            self.conn.close()
