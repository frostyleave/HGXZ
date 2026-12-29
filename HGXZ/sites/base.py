from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..core import Album


@dataclass(frozen=True)
class Category:
    """One category (ranking list) from ``site.categories``."""

    name: str
    path: str
    library: str


@dataclass(frozen=True)
class AlbumRef:
    """An album found on a ranking page.

    ``is_origin`` is the ranking source's own origin flag (e.g. 51hub's
    ``is_original``).  ``None`` means the source does not expose one, and the
    adapter falls back to the detail page badge.  The ranking flag wins when
    present: some original shows carry no badge on the detail page.

    ``album`` is the full metadata when the ranking itself already carries it
    (the category JSON API does).  The pipeline then skips the detail-page
    request entirely; ``None`` means the adapter must fetch ``fetch_album``.
    """

    id: int | str
    is_origin: bool | None = None
    album: Album | None = None
    # Optional title used by search results before the detail page is fetched.
    title: str = ''


class EpisodeLockedError(RuntimeError):
    """Episode requires payment/login and cannot be downloaded right now."""


class IAiShortVideoSite(ABC):
    """Contract between the sync pipeline and one AI short-video site.

    Everything that depends on a site's HTML/API lives behind this interface:
    ranking discovery, detail-page parsing, cover retrieval/decryption and
    episode downloads.  The business pipeline (``Archiver``) only talks to this
    interface and never imports a concrete site module.
    """

    @classmethod
    @abstractmethod
    def from_config(cls, config: dict) -> IAiShortVideoSite:
        """Build the adapter from the ``site`` section of config.json."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable site identifier, e.g. ``huangguo``.

        Required: it is written to ``Album.site_name`` and decides which site
        owns an album row and may download its episodes.
        """

    @property
    @abstractmethod
    def studio(self) -> str:
        """Studio name written to NFO files (static per implementation)."""

    @property
    @abstractmethod
    def categories(self) -> list[Category]:
        """Ranking categories this site discovers (static per implementation)."""

    @property
    @abstractmethod
    def base_url(self) -> str:
        """Currently active site host."""

    @property
    @abstractmethod
    def base_urls(self) -> list[str]:
        """Active host followed by failover candidates."""

    @abstractmethod
    def refresh(self) -> None:
        """Re-resolve line/domain information before a sync task."""

    @abstractmethod
    def discover(self, category: Category) -> list[AlbumRef]:
        """Scrape a category's ranking pages and return every album found."""

    def discover_pages(self, category: Category) -> Iterator[list[AlbumRef]]:
        """Yield the ranking one page at a time.

        The sync pipeline consumes this to persist each page before the next
        one is fetched.  Adapters that can page incrementally override it;
        the default keeps ``discover()`` semantics as a single page.
        """
        yield self.discover(category)

    @abstractmethod
    def fetch_album(self, album_id: int | str, category: Category, *,
                    is_origin: bool | None = None) -> Album:
        """Fetch and parse the album detail page.

        ``is_origin`` is the ranking flag from :meth:`discover`; when ``None``
        the adapter decides from the detail page itself.
        """

    @abstractmethod
    def save_cover(self, album_id: int | str, destination: Path,
                   fallback_url: str = '') -> str:
        """Fetch, decode and write the album cover.

        ``fallback_url`` is the plain ``og:image`` URL from the detail page.
        Returns the label of the source that succeeded.
        """

    @abstractmethod
    def download_episode(self, album_id: int | str, episode: int, destination: Path,
                         *, minimum_duration: float = 3.0,
                         timeout: float | None = 1800.0) -> dict:
        """Download one episode into ``destination`` and return media info."""

    def locked_episodes(self, album_id: int | str) -> dict[int, str]:
        """Map episode number -> reason for episodes requiring payment/login.

        The pipeline uses this to skip locked episodes before trying to
        download them (and to clear stale failure records for them).
        """
        return {}

    def search_albums(self, keyword: str) -> list[AlbumRef]:
        """Search the site by title keyword; adapters without search return []"""
        return []
