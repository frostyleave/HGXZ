"""Shared implementation for sites running the ``hg-*`` drama platform.

``site.py`` holds the adapter base class, ``client.py`` the HTTP/line/playback
layer, ``parser.py`` the HTML rankings/detail parsing and ``cover.py`` the
cover decryption.
"""

from __future__ import annotations

from .client import HgClient, parse_line_urls, parse_redirect_config, parse_redirect_config_url
from .cover import decode_cover, decrypt_cover
from .parser import parse_category_panel, parse_detail_html
from .site import HgPlatformSite

__all__ = [
    'HgClient', 'HgPlatformSite', 'parse_line_urls',
    'parse_redirect_config', 'parse_redirect_config_url',
    'parse_category_panel', 'parse_detail_html',
    'decode_cover', 'decrypt_cover',
]
