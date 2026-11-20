from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from ...cover import image_kind, strip_image_fill

# Values encoded by the site's public browser crypto worker.
_MEDIA_KEY = bytes(int(x) for x in ["102", "53", "100", "57", "54", "53", "100", "102", "55", "53", "51", "51", "54", "50", "55", "48"])
_MEDIA_IV = bytes(int(x) for x in ["57", "55", "98", "54", "48", "51", "57", "52", "97", "98", "99", "50", "102", "98", "101", "49"])


def decrypt_cover(ciphertext: bytes) -> bytes:
    if not ciphertext or len(ciphertext) % 16:
        raise ValueError('encrypted cover is empty or not AES block aligned')
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / 'cipher.bin'
        dst = Path(td) / 'plain.bin'
        src.write_bytes(ciphertext)
        proc = subprocess.run([
            'openssl', 'enc', '-d', '-aes-128-cbc', '-nopad',
            '-K', _MEDIA_KEY.hex(), '-iv', _MEDIA_IV.hex(),
            '-in', str(src), '-out', str(dst),
        ], capture_output=True, text=True)
        if proc.returncode:
            raise RuntimeError('cover AES decryption failed')
        plain = strip_image_fill(dst.read_bytes())
    if not image_kind(plain):
        raise ValueError('decrypted cover is not a supported image')
    return plain


def decode_cover(data: bytes) -> bytes:
    """Cover sources differ: the API returns AES ciphertext, ``og:image`` is
    usually a plain image.  Normalize both to plain image bytes."""
    if image_kind(data):
        return data
    return decrypt_cover(data)
