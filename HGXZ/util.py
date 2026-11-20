from __future__ import annotations

from urllib.parse import urlsplit


def display_url(url: str) -> str:
    """Host + path only: query strings can carry short-lived auth tokens."""
    parts = urlsplit(url)
    path = parts.path or '/'
    if len(path) > 120:
        path = path[:117] + '...'
    return f'{parts.scheme}://{parts.netloc}{path}'
