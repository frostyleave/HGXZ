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
    CATEGORY_API = None
    USE_PLAYBACK_API = True
