from __future__ import annotations

from .base import Category
from .hg.site import HgPlatformSite


class HuangGuoAI(HgPlatformSite):
    """黄果短剧 (huangguoai) adapter."""

    NAME = 'huangguo'
    BASE_URL = 'https://huangguoai.com'
    STUDIO = '黄果短剧'
    REQUEST_INTERVAL = 2.0
    TIMEOUT = 30
    LINE_PAGES = ('https://huangguoai.ai/', 'https://huangguoai.com/go-home/')
    CATEGORIES = (
        Category('AI短剧', '/ai-duanju/', 'AI短剧'),
        Category('AI漫剧', '/ai-manju/', 'AI漫剧'),
    )
    ORIGIN_BADGES = ('原创',)
    # Same platform as 51hub: the category JSON API returns full album
    # metadata, so discovery no longer needs the HTML panel.  ``latest``
    # preserves the ordering of the old ``data-channel-panel="latest"``
    # scrape; if a mirror lacks the endpoint, discovery falls back to HTML.
    CATEGORY_API = '/api/videos/category/{slug}'
    CATEGORY_SORT = 'latest'
    USE_PLAYBACK_API = True
