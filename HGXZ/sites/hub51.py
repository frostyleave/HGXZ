from __future__ import annotations

from .base import Category
from .hg.site import HgPlatformSite


class Hub51AI(HgPlatformSite):
    """51短剧 (51hub) adapter.

    Same ``hg-*`` platform as 黄果, but discovery uses the category JSON API
    and playback only exists on the legacy endpoint.
    """

    NAME = '51hub'
    BASE_URL = 'https://51djweb.com'
    STUDIO = '51短剧'
    REQUEST_INTERVAL = 2.0
    TIMEOUT = 30
    LINE_PAGES = ('https://gtahrkfq.cc/', 'https://51djweb.com/go-home/',)
    CATEGORIES = (
        Category('AI短剧', '/ai-duanju/', 'AI短剧'),
        Category('AI漫剧', '/ai-manju/', 'AI漫剧'),
    )
    # Detail pages mark originals with the badge "51短剧原创".
    ORIGIN_BADGES = ('51短剧原创',)
    # /api/videos/category/<slug>?sort=hot_window&is_original=0&size=100&page=N
    CATEGORY_API = '/api/videos/category/{slug}'
    CATEGORY_SORT = 'hot_window'
    # POST .../episodes/<ep>/playback returns 404 here; only the legacy
    # GET /api/videos/<id>/play?ep= endpoint works.
    USE_PLAYBACK_API = False
