from __future__ import annotations

import os
from pathlib import Path


def strip_image_fill(data: bytes) -> bytes:
    """Cut trailing fill bytes after the image's true terminator.

    Ciphertexts decrypted with AES NoPadding are block-aligned with repeated
    LF/NUL bytes after the real image end; some downloads carry trailing junk
    too.  Cutting at the format terminator makes the result byte-exact.
    """
    if data.startswith(b'\xff\xd8\xff'):
        end = data.rfind(b'\xff\xd9')
        return data[:end + 2] if end >= 0 else data
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        end = data.rfind(b'IEND\xaeB`\x82')
        return data[:end + 8] if end >= 0 else data
    return data.rstrip(b'\x00\n\r')


def image_kind(data: bytes) -> str:
    data = strip_image_fill(data)
    if data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9'):
        return 'jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n') and data.endswith(b'IEND\xaeB`\x82'):
        return 'png'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    return ''


def write_image(data: bytes, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + '.part')
    partial.write_bytes(data)
    os.replace(partial, destination)
    return image_kind(data)


def valid_cover(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < 4096:
        return False
    try:
        return bool(image_kind(path.read_bytes()))
    except OSError:
        return False
