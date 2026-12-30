from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..core import normalize_data_id
from ..state import StateDB
from .log_handler import LogBuffer

LOG = logging.getLogger('HGXZ')

STATIC_DIR = Path(__file__).parent / 'static'

_state_db: StateDB | None = None
_log_buffer: LogBuffer | None = None
_archiver_ref: list = []
_metadata_only = False
_sync_status: dict = {'running': False, 'last_sync': None, 'last_error': None}
# Shared by the scheduled loop (cli.run_daemon) and every WebUI trigger so two
# syncs can never run at once -- they would download the same episode into the
# same ".part" file.
_sync_lock = Lock()


def try_acquire_sync() -> bool:
    """Claim the single sync slot. False means one is already running."""
    if not _sync_lock.acquire(blocking=False):
        return False
    _sync_status['running'] = True
    _sync_status['last_error'] = None
    return True


def release_sync() -> None:
    _sync_status['running'] = False
    try:
        _sync_lock.release()
    except RuntimeError:
        pass


def mark_sync_finished() -> None:
    from datetime import datetime
    _sync_status['last_sync'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def set_shared_state(state: StateDB, log_buf: LogBuffer, archiver_holder: list,
                     metadata_only: bool = False) -> None:
    global _state_db, _log_buffer, _archiver_ref, _metadata_only
    _state_db = state
    _log_buffer = log_buf
    _archiver_ref = archiver_holder
    _metadata_only = metadata_only


def _display_dir() -> Path | None:
    """Sidecar folder for albums without media (``<data>/albums``)."""
    if not _archiver_ref:
        return None
    return getattr(_archiver_ref[0], 'albums_dir', None)


def _display_poster(site_name: str, data_id: int | str) -> Path | None:
    albums_dir = _display_dir()
    if albums_dir is None:
        return None
    return albums_dir / f'{site_name}-{data_id}' / 'poster.jpg'


def _poster_sidecar_ok(site_name: str, data_id: int | str) -> bool:
    poster = _display_poster(site_name, data_id)
    return bool(poster) and _file_ok(poster)


def _file_ok(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


def create_app() -> FastAPI:
    app = FastAPI(title='HGXZ - 黄果下载', lifespan=lifespan)

    app.mount('/static', StaticFiles(directory=str(STATIC_DIR)), name='static')

    @app.get('/', response_class=HTMLResponse)
    async def index():
        return FileResponse(STATIC_DIR / 'index.html')

    @app.get('/album/{site_name}/{data_id}', response_class=HTMLResponse)
    async def album_page(site_name: str, data_id: str):
        """Serve the app shell for an album detail URL.

        The SPA owns the rendering; this route only makes detail pages
        linkable and refreshable, and gives the browser real URLs for its
        back/forward history.
        """
        return FileResponse(STATIC_DIR / 'index.html')

    @app.get('/api/dashboard')
    async def dashboard():
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        stats = _state_db.dashboard_stats()
        stats['sync'] = _sync_status
        return stats

    @app.get('/api/albums')
    async def albums(
        category: str | None = Query(None),
        site: str | None = Query(None),
        status: str | None = Query(None),
        search: str | None = Query(None),
        origin: str | None = Query(None),
        subscribe: bool | None = Query(None),
        # auto | updated | online (whitelisted in StateDB); auto sorts by the
        # site's update time when present, else by its release time.
        order: str = Query('auto'),
        # asc | desc (anything but asc means descending, the UI default).
        direction: str = Query('desc'),
        page: int | None = Query(None, ge=1),
        page_size: int = Query(40, ge=1, le=200),
        # Album visibility filter: '' (normal only) | 'true' (only deleted) |
        # 'all' (both).  Kept as a string so the tri-state survives the query.
        deleted: str | None = Query(None),
    ):
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        filters = dict(category=category, status=status, search=search,
                       origin=origin, subscribe=subscribe, deleted=deleted)
        descending = (direction or 'desc').strip().lower() != 'asc'
        if page is None:
            # Unpaginated form kept for the dashboard aggregates.
            return _state_db.all_albums_site(site=site, order=order,
                                             descending=descending, **filters)
        total = _state_db.count_albums_site(site=site, **filters)
        items = _state_db.all_albums_site(site=site, order=order,
                                          descending=descending,
                                          limit=page_size,
                                          offset=(page - 1) * page_size,
                                          **filters)
        return {'items': items, 'total': total, 'page': page,
                'page_size': page_size,
                'pages': max(1, (total + page_size - 1) // page_size)}

    @app.post('/api/albums/{site_name}/{data_id}/subscribe')
    async def set_album_subscribe(site_name: str, data_id: str,
                                  subscribe: bool = Query(...)):
        """Toggle the local subscription flag; automatic syncs download only
        subscribed albums."""
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        row = _state_db.album_row(site_name, data_id)
        if not row:
            return JSONResponse({'error': 'not found'}, 404)
        if not _state_db.set_subscribe(site_name, data_id, subscribe):
            return JSONResponse({'error': 'not found'}, 404)
        return {'site_name': site_name, 'data_id': data_id,
                'subscribe': subscribe}

    @app.get('/api/albums/{site_name}/{data_id}')
    async def album_detail(site_name: str, data_id: str):
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        result = _state_db.album_with_episodes(site_name, data_id)
        if not result:
            return JSONResponse({'error': 'not found'}, 404)
        result.update(_state_db.episode_stats(int(result['id'])))
        directory = result.get('directory') or ''
        result['poster_available'] = (
            (bool(directory) and _file_ok(Path(directory) / 'poster.jpg'))
            or _poster_sidecar_ok(site_name, data_id))
        return result

    @app.post('/api/albums/{site_name}/{data_id}/redownload')
    async def redownload_episodes(site_name: str, data_id: str,
                                  episodes: list[int] = Query(...)):
        """Queue a re-download of the selected episodes.

        Explicit user action: bypasses the subscription check and failure
        cooldown and runs even in metadata-only mode.  Each episode's existing
        file is replaced only after the new download validates.
        """
        if not _state_db or not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        row = _state_db.album_row(site_name, data_id)
        if not row or row['deleted']:
            return JSONResponse({'error': 'not found'}, 404)
        cleaned = sorted({int(n) for n in episodes if int(n) > 0})
        if not cleaned:
            return JSONResponse({'error': '未选择集数'}, 400)
        archiver = _archiver_ref[0]
        registered = {site.name for site in archiver.sites}
        if row['site_name'] not in registered:
            return JSONResponse({'error': '专辑所属站点未注册'}, 409)
        origin = (row['origin_site'] or '').strip()
        if origin and origin != row['site_name']:
            return JSONResponse({'error': '专辑归属其他站点，无法下载'}, 409)
        episode_count = int(row['episode_count'] or 0)
        invalid = [n for n in cleaned if n > episode_count]
        if invalid:
            return JSONResponse(
                {'error': f'集数超出范围（共 {episode_count} 集）'}, 400)

        def work():
            archiver.redownload_episodes(site_name, data_id, cleaned)

        if not _start_background('redownload-episodes', work):
            return JSONResponse({'error': '同步正在进行中'}, 409)
        return {'status': 'started', 'site_name': site_name,
                'data_id': data_id, 'episodes': cleaned}

    @app.post('/api/albums/{site_name}/{data_id}/delete')
    async def delete_album(site_name: str, data_id: str):
        """Soft-delete one album: remove its media files, keep the DB record.

        The sync slot is held while files are deleted so a concurrent sync
        cannot recreate the album's folder mid-removal.
        """
        if not _state_db or not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        row = _state_db.album_row(site_name, data_id)
        if not row or row['deleted']:
            return JSONResponse({'error': 'not found'}, 404)
        archiver = _archiver_ref[0]
        if not try_acquire_sync():
            return JSONResponse({'error': '同步正在进行中'}, 409)
        try:
            result = await asyncio.to_thread(
                archiver.delete_album, site_name, data_id)
            mark_sync_finished()
        except Exception as exc:
            _sync_status['last_error'] = str(exc)
            LOG.exception('删除专辑失败: %s', exc)
            return JSONResponse({'error': str(exc)}, 500)
        finally:
            release_sync()
        if not result:
            return JSONResponse({'error': 'not found'}, 404)
        LOG.info('删除专辑完成: %s', result)
        return {'status': 'deleted', **result}

    @app.post('/api/albums/{site_name}/{data_id}/undelete')
    async def undelete_album(site_name: str, data_id: str,
                             subscribe: bool = Query(False)):
        """Undo a soft-delete: restore the album row to normal lists.

        Media files removed at delete time are not recoverable; the album
        re-appears without them and a manual sync (optionally re-subscribed)
        re-downloads its episodes.
        """
        if not _state_db or not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        row = _state_db.album_row(site_name, data_id)
        if not row or not row['deleted']:
            return JSONResponse({'error': 'not found'}, 404)
        archiver = _archiver_ref[0]
        if not try_acquire_sync():
            return JSONResponse({'error': '同步正在进行中'}, 409)
        try:
            result = await asyncio.to_thread(
                archiver.undelete_album, site_name, data_id,
                subscribe=subscribe)
            mark_sync_finished()
        except Exception as exc:
            _sync_status['last_error'] = str(exc)
            LOG.exception('恢复专辑失败: %s', exc)
            return JSONResponse({'error': str(exc)}, 500)
        finally:
            release_sync()
        if not result:
            return JSONResponse({'error': 'not found'}, 404)
        LOG.info('恢复专辑完成: %s', result)
        return {'status': 'restored', **result}

    @app.get('/api/albums/{site_name}/{data_id}/poster')
    async def album_poster(site_name: str, data_id: str):
        """Serve the scraped poster so the library list can show real covers.

        Albums that never downloaded anything keep their cover in the
        ``<data>/albums/<site>-<id>`` sidecar instead of a media folder.
        """
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        data_id = normalize_data_id(data_id)
        row = _state_db.album_row(site_name, data_id)
        if not row or row['deleted']:
            return JSONResponse({'error': 'not found'}, 404)
        poster = Path(row['directory']) / 'poster.jpg' if row['directory'] else None
        if poster is None or not _file_ok(poster):
            poster = _display_poster(site_name, data_id)
        if poster is None or not _file_ok(poster):
            return JSONResponse({'error': 'not found'}, 404)
        return FileResponse(poster, media_type='image/jpeg',
                            headers={'Cache-Control': 'max-age=3600'})

    def _start_background(name: str, work):
        """Run a blocking job once, refusing to start while another is active."""
        if not try_acquire_sync():
            return False

        def _run():
            try:
                work()
                mark_sync_finished()
            except Exception as exc:
                _sync_status['last_error'] = str(exc)
                LOG.exception('%s failed: %s', name, exc)
            finally:
                release_sync()

        import threading
        threading.Thread(target=_run, daemon=True, name=name).start()
        return True

    @app.post('/api/sync')
    async def trigger_sync(site: str | None = None,
                           album_id: str | None = None):
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        album_id = (normalize_data_id(album_id)
                    if album_id is not None else None)
        archiver = _archiver_ref[0]
        if not _start_background(
                'manual-sync',
                lambda: archiver.scan(only_id=album_id, only_site=site,
                                      metadata_only=_metadata_only)):
            return JSONResponse({'error': '同步正在进行中'}, 409)
        return {'status': 'started', 'site': site, 'album_id': album_id}

    @app.post('/api/retry-failed')
    async def retry_failed(site: str | None = None,
                           album_id: str | None = None,
                           download: bool = False):
        """Clear failed rows, or (``download=true``) force a re-download.

        The reset-only form is kept for the album detail button, which only
        clears the failure mark.  The dashboard's failed-episode card asks for
        an immediate retry, so it starts a background job that bypasses both
        the subscription check and the failure cooldown.  It also downloads
        even in metadata-only mode: that is the explicit intent of the action.
        """
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        album_id = (normalize_data_id(album_id)
                    if album_id is not None else None)
        if not download:
            count = _state_db.reset_failed(site, album_id)
            return {'reset': count}
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        targets = _state_db.albums_with_failed(site, album_id)
        if not targets:
            return {'status': 'noop', 'albums': 0, 'failed_episodes': 0}
        archiver = _archiver_ref[0]
        if not _start_background(
                'retry-failed',
                lambda: archiver.retry_failed_albums(
                    site_name=site, data_id=album_id)):
            return JSONResponse({'error': '同步正在进行中'}, 409)
        return {'status': 'started', 'albums': len(targets),
                'failed_episodes': sum(int(t['failed_count'] or 0)
                                       for t in targets)}

    @app.post('/api/remove-blocked')
    async def remove_blocked():
        """Delete albums whose tags hit the configured blocklist.

        Blocks the sync slot while the media folders, sidecars and DB rows are
        removed in a worker thread; the request returns the removal summary so
        the UI can refresh immediately.
        """
        if not _state_db or not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        targets = _state_db.blocked_albums()
        if not targets:
            return {'status': 'noop', 'albums': 0, 'episodes': 0,
                    'directories': 0}
        archiver = _archiver_ref[0]
        if not try_acquire_sync():
            return JSONResponse({'error': '同步正在进行中'}, 409)
        try:
            result = await asyncio.to_thread(archiver.remove_blocked_albums)
            mark_sync_finished()
        except Exception as exc:
            _sync_status['last_error'] = str(exc)
            LOG.exception('移除标签屏蔽资源失败: %s', exc)
            return JSONResponse({'error': str(exc)}, 500)
        finally:
            release_sync()
        LOG.info('移除标签屏蔽资源完成: %s', result)
        return {'status': 'done', **result}

    @app.post('/api/scan-existing')
    async def scan_existing_api():
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]

        def work():
            from ..scanner import scan_existing
            result = scan_existing(archiver.root, archiver.state,
                                   archiver.minimum_duration)
            LOG.info('scan existing result: %s', result)

        if not _start_background('scan-existing', work):
            return JSONResponse({'error': '同步正在进行中'}, 409)
        return {'status': 'started'}

    @app.get('/api/logs')
    async def get_logs(n: int = Query(200, ge=1, le=2000)):
        if not _log_buffer:
            return []
        return _log_buffer.recent(n)

    @app.get('/api/settings')
    async def settings():
        """Read-only runtime settings for the WebUI footer/settings panel."""
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]
        return {
            'sites': [
                {
                    'name': site.name,
                    'studio': site.studio,
                    'base_url': site.base_url,
                    'base_urls': site.base_urls,
                    'categories': [c.name for c in site.categories],
                }
                for site in archiver.sites
            ],
            'media_root': str(archiver.root),
            'retries': archiver.retries,
            'minimum_duration': archiver.minimum_duration,
            'recheck_days': archiver.recheck_days,
            'failure_cooldown_hours': archiver.failure_cooldown_hours,
            'episode_timeout': archiver.episode_timeout,
            'blocked_tags': list(getattr(archiver, 'blocked_tags', [])),
        }

    @app.get('/api/sync-status')
    async def sync_status():
        return _sync_status

    @app.websocket('/ws/logs')
    async def ws_logs(websocket: WebSocket):
        if not _log_buffer:
            await websocket.close(code=1011)
            return
        await websocket.accept()
        loop, q = _log_buffer.subscribe()
        # Push whatever is already buffered so a fresh page is not blank until
        # the next log line happens to arrive.
        for entry in _log_buffer.recent(200):
            await websocket.send_json(entry)
        try:
            while True:
                try:
                    entry = await asyncio.wait_for(q.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    # Keepalive: the client reconnects if this ever fails.
                    await websocket.send_json({'level': 'PING', 'message': '',
                                               'timestamp': 0, 'keepalive': True})
                    continue
                await websocket.send_json(entry)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            LOG.debug('log websocket closed unexpectedly', exc_info=True)
        finally:
            _log_buffer.unsubscribe(loop, q)

    return app
