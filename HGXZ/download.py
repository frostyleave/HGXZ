from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from .util import display_url

LOG = logging.getLogger(__name__)

_HEADERS_UA = 'Mozilla/5.0'
_SEGMENT_ATTEMPTS = 3
_PROBE_TIMEOUT = 120
_OPENSSL_TIMEOUT = 60
_HEARTBEAT_SECONDS = 15


def _run_logged(cmd: list[str], *, label: str, timeout: float | None) -> subprocess.CompletedProcess:
    """subprocess.run with a heartbeat, so a long ffmpeg merge cannot look
    like the program silently hung."""
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace')
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=_HEARTBEAT_SECONDS)
            break
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - started
            if timeout is not None and elapsed >= timeout:
                proc.kill()
                proc.communicate()
                raise TimeoutError(f'{label} 超时 ({timeout:.0f}s)') from None
            LOG.info('%s 仍在运行 (已用 %.0f 秒)...', label, elapsed)
    elapsed = time.monotonic() - started
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd,
                                            output=stdout, stderr=stderr)
    LOG.info('%s 完成 (用时 %.1f 秒)', label, elapsed)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def probe_media(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(path)
    LOG.debug('ffprobe 探测: %s', path)
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-show_entries',
            'format=duration,size:stream=codec_type', '-of', 'json', str(path)
        ], check=True, capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or '').strip()
        raise RuntimeError(f'ffprobe 失败 (exit {exc.returncode}): {detail[-300:]}') from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'ffprobe 超时 ({_PROBE_TIMEOUT}s): {path}') from exc
    payload = json.loads(result.stdout)
    streams = payload.get('streams') or []
    info = {
        'duration': float((payload.get('format') or {}).get('duration') or 0),
        'size': int((payload.get('format') or {}).get('size') or path.stat().st_size),
        'video': sum(1 for x in streams if x.get('codec_type') == 'video'),
        'audio': sum(1 for x in streams if x.get('codec_type') == 'audio'),
    }
    LOG.debug('ffprobe 结果: %s -> %.1f 秒, %d 字节, video=%d audio=%d',
              path.name, info['duration'], info['size'], info['video'], info['audio'])
    return info


def validate_media(info: dict, minimum_duration: float = 3.0) -> bool:
    return bool(info.get('duration', 0) >= minimum_duration and info.get('video', 0) >= 1)


def _fetch(url: str, referer: str, timeout: float,
           user_agent: str = _HEADERS_UA) -> bytes:
    req = Request(url, headers={'User-Agent': user_agent, 'Referer': referer})
    started = time.monotonic()
    with urlopen(req, timeout=timeout) as response:
        data = response.read()
    LOG.debug('GET %s -> %d 字节, 用时 %.2f 秒',
              display_url(url), len(data), time.monotonic() - started)
    return data


def _attrs(line: str) -> dict:
    attrs = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', line):
        attrs[match.group(1)] = match.group(3) if match.group(3) is not None else match.group(2)
    return attrs


def _parse_m3u8(text: str, playlist_url: str) -> dict:
    """Parse a media playlist; keys may change mid-stream so each segment
    remembers the key that was active when it was listed."""
    key_uri = None
    iv = None
    sequence = 0
    duration = 0.0
    segments: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            sequence = int(line.split(':', 1)[1])
        elif line.startswith('#EXTINF:'):
            try:
                duration = float(line.split(':', 1)[1].split(',', 1)[0])
            except ValueError:
                duration = 0.0
        elif line.startswith('#EXT-X-KEY:'):
            attrs = _attrs(line)
            method = attrs.get('METHOD', 'NONE')
            if method == 'NONE':
                key_uri, iv = None, None
            elif method == 'AES-128':
                uri = attrs.get('URI', '')
                if not uri:
                    raise RuntimeError('AES-128 key without URI')
                key_uri = urljoin(playlist_url, uri)
                raw_iv = attrs.get('IV')
                iv = bytes.fromhex(raw_iv[2:]) if raw_iv else None
            else:
                raise RuntimeError(f'unsupported key method: {method}')
        elif not line.startswith('#'):
            segments.append({
                'url': urljoin(playlist_url, line),
                'key_uri': key_uri,
                'iv': iv if iv is not None else sequence.to_bytes(16, 'big'),
                'duration': duration,
            })
            duration = 0.0
            sequence += 1
    return {'segments': segments}


def _resolve_media_playlist(url: str, referer: str, timeout: float,
                            user_agent: str = _HEADERS_UA) -> tuple[str, str]:
    """Follow master playlists (multiple variants) down to a media playlist."""
    playlist_url = url
    for level in range(3):
        LOG.debug('获取 HLS 播放列表 (层级 %d): %s', level + 1, display_url(playlist_url))
        text = _fetch(playlist_url, referer, timeout, user_agent).decode('utf-8', errors='replace')
        if '#EXT-X-STREAM-INF' not in text:
            return playlist_url, text
        lines = text.splitlines()
        variant, best_bw = None, -1
        for index, line in enumerate(lines):
            if line.startswith('#EXT-X-STREAM-INF'):
                bandwidth = int(_attrs(line).get('BANDWIDTH', '0') or 0)
                if bandwidth >= best_bw and index + 1 < len(lines):
                    variant, best_bw = lines[index + 1].strip(), bandwidth
        if not variant:
            raise RuntimeError('master playlist has no variant')
        LOG.info('主播放列表: 选择码率 %d bps 的子列表', best_bw)
        playlist_url = urljoin(playlist_url, variant)
    raise RuntimeError('too many playlist levels')


def _decrypt_segment(data: bytes, key: bytes, iv: bytes) -> bytes:
    if len(data) % 16:
        raise RuntimeError(f'segment size {len(data)} not AES block aligned')
    # Decrypt via openssl (like cover.py) and strip PKCS#7 padding manually:
    # the last byte tells how many padding bytes to drop.
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / 'seg.bin'
        dst = Path(td) / 'seg.ts'
        src.write_bytes(data)
        try:
            proc = subprocess.run([
                'openssl', 'enc', '-d', '-aes-128-cbc', '-nopad',
                '-K', key.hex(), '-iv', iv.hex(),
                '-in', str(src), '-out', str(dst),
            ], capture_output=True, text=True, timeout=_OPENSSL_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f'分片 AES 解密超时 ({_OPENSSL_TIMEOUT}s)') from exc
        if proc.returncode:
            raise RuntimeError(
                f'segment AES decryption failed: {(proc.stderr or "").strip()[-300:]}')
        plain = dst.read_bytes()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    return plain


def download_hls(url: str, destination: Path, referer: str, minimum_duration: float = 3.0, timeout: float | None = 1800.0, user_agent: str = _HEADERS_UA) -> dict:
    # Fetch every HLS segment as its own short-lived request with retries
    # instead of one long ffmpeg stream: the CDN resets long connections
    # mid-transfer, but a few megabytes per request survive that fine.
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + '.part')
    partial.unlink(missing_ok=True)
    deadline = None if timeout is None else time.monotonic() + timeout
    fetch_timeout = 30.0
    LOG.info('开始下载 HLS: %s -> %s', display_url(url), destination.name)
    try:
        playlist_url, playlist_text = _resolve_media_playlist(url, referer, fetch_timeout, user_agent)
        parsed = _parse_m3u8(playlist_text, playlist_url)
        segments = parsed['segments']
        if not segments:
            raise RuntimeError('playlist has no segments')
        total_duration = sum(segment.get('duration') or 0 for segment in segments)
        LOG.info('HLS 播放列表: %d 个分片, 时长约 %.0f 秒',
                 len(segments), total_duration)
        playlist_referer = f'{urlsplit(playlist_url).scheme}://{urlsplit(playlist_url).netloc}/'
        keys: dict[str, bytes] = {}
        workdir = Path(tempfile.mkdtemp(prefix='hls-'))
        download_started = time.monotonic()
        downloaded_bytes = 0
        try:
            listing = workdir / 'concat.txt'
            with listing.open('w') as fh:
                for index, segment in enumerate(segments):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(f'HLS download exceeded {timeout}s')
                    key_uri = segment['key_uri']
                    if key_uri and key_uri not in keys:
                        LOG.debug('获取分片密钥: %s', display_url(key_uri))
                        keys[key_uri] = _fetch(key_uri, playlist_referer, fetch_timeout, user_agent)
                    data = None
                    last_error: Exception | None = None
                    seg_started = time.monotonic()
                    for attempt in range(1, _SEGMENT_ATTEMPTS + 1):
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            raise TimeoutError(f'HLS download exceeded {timeout}s')
                        try:
                            data = _fetch(segment['url'], playlist_referer,
                                          fetch_timeout if remaining is None else min(fetch_timeout, remaining),
                                          user_agent)
                            if key_uri:
                                data = _decrypt_segment(data, keys[key_uri], segment['iv'])
                            break
                        except Exception as exc:
                            last_error = exc
                            if attempt < _SEGMENT_ATTEMPTS:
                                LOG.warning('分片 %d/%d 第 %d 次尝试失败: %s',
                                            index + 1, len(segments), attempt, exc)
                                time.sleep(2 * attempt)
                    else:
                        raise RuntimeError(f'segment {index + 1}/{len(segments)} failed after {_SEGMENT_ATTEMPTS} attempts: {last_error}')
                    seg_path = workdir / f'{index:05d}.ts'
                    seg_path.write_bytes(data)
                    fh.write(f"file '{seg_path}'\n")
                    downloaded_bytes += len(data)
                    LOG.debug('分片 %d/%d: %d 字节, 用时 %.2f 秒',
                              index + 1, len(segments), len(data),
                              time.monotonic() - seg_started)
                    if (index + 1) % 10 == 0 or (index + 1) == len(segments):
                        elapsed = time.monotonic() - download_started
                        speed = downloaded_bytes / elapsed / (1024 * 1024) if elapsed else 0.0
                        LOG.info('下载进度 %d/%d 分片 (%.0f%%), 已下载 %.1fMB, %.2fMB/s, 用时 %.0f 秒',
                                 index + 1, len(segments),
                                 100 * (index + 1) / len(segments),
                                 downloaded_bytes / (1024 * 1024), speed, elapsed)
            LOG.info('开始合并 %d 个分片 (%.1fMB, 时长约 %.0f 秒)，ffmpeg 处理中...',
                     len(segments), downloaded_bytes / (1024 * 1024), total_duration)
            base_cmd = [
                'ffmpeg', '-hide_banner', '-loglevel', 'warning', '-y',
                '-analyzeduration', '100M', '-probesize', '100M',
                '-fflags', '+igndts+genpts',
                '-f', 'concat', '-safe', '0', '-i', str(listing),
                '-avoid_negative_ts', 'make_zero',
                '-map', '0',
            ]
            cmd = base_cmd + ['-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', str(partial)]
            try:
                result = _run_logged(
                    cmd, label='ffmpeg 合并',
                    timeout=None if deadline is None else max(1.0, deadline - time.monotonic()))
                stderr = result.stderr or ''
                if 'failed too many times, skipping' in stderr.lower():
                    raise RuntimeError('concat reported skipped segments')
            except subprocess.CalledProcessError as exc:
                LOG.warning('ffmpeg 直接封装失败，改用音频转码模式重试合并: %s',
                            (exc.stderr or '').strip()[-200:])
                cmd_fallback = base_cmd + ['-c:v', 'copy', '-c:a', 'aac', '-movflags', '+faststart', '-f', 'mp4', str(partial)]
                try:
                    _run_logged(
                        cmd_fallback, label='ffmpeg 合并（音频转码）',
                        timeout=None if deadline is None else max(1.0, deadline - time.monotonic()))
                except subprocess.CalledProcessError as exc2:
                    stderr = (exc2.stderr or '').strip()
                    raise RuntimeError(f'ffmpeg exited with {exc2.returncode}: {stderr[-800:]}') from exc2
        finally:
            for child in workdir.iterdir():
                child.unlink(missing_ok=True)
            workdir.rmdir()
        LOG.info('校验合并后的文件...')
        info = probe_media(partial)
        if not validate_media(info, minimum_duration):
            raise RuntimeError(f'invalid media: {info}')
        os.replace(partial, destination)
        LOG.info('HLS 下载完成: %s, %.1fMB, 时长 %.0f 秒', destination.name,
                 (info.get('size') or 0) / (1024 * 1024), info.get('duration') or 0)
        return info
    except Exception:
        partial.unlink(missing_ok=True)
        raise
