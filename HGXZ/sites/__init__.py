from __future__ import annotations

from .base import AlbumRef, Category, EpisodeLockedError, IAiShortVideoSite
from .huangguo import HuangGuoAI
from .hub51 import Hub51AI
from .xiangjiao import XiangJiaoAI

# Registry of available site adapters.  Every registered site runs on each
# sync task; config.json no longer selects one.
SITE_TYPES: dict[str, type[IAiShortVideoSite]] = {
    'huangguo': HuangGuoAI,
    '51hub': Hub51AI,
    'xiangjiao': XiangJiaoAI,
}


def create_sites() -> list[IAiShortVideoSite]:
    """Instantiate every registered site adapter, in registry order."""
    return [site_cls.from_config({}) for site_cls in SITE_TYPES.values()]


__all__ = ['AlbumRef', 'Category', 'EpisodeLockedError', 'IAiShortVideoSite', 'HuangGuoAI',
           'Hub51AI', 'XiangJiaoAI', 'SITE_TYPES',
           'create_sites']
