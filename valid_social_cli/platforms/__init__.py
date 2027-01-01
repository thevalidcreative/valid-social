"""Every supported platform, by the name used on the command line."""

from __future__ import annotations

from ..errors import UsageProblem
from .base import Adapter
from .bluesky import Bluesky
from .linkedin import LinkedIn
from .mastodon import Mastodon
from .meta import FacebookPage, Instagram, Threads
from .tiktok import TikTok
from .x import X
from .youtube import YouTube

ADAPTERS: dict[str, type[Adapter]] = {
    a.key: a
    for a in (Bluesky, Mastodon, X, LinkedIn, Threads, Instagram, FacebookPage, YouTube, TikTok)
}
ASSISTED_ONLY = {"tiktok"}


def get_adapter(platform: str) -> Adapter:
    key = platform.strip().lower()
    key = {"twitter": "x", "bsky": "bluesky"}.get(key, key)
    if key not in ADAPTERS:
        raise UsageProblem(
            f"There is no platform called '{platform}'.", f"Choose from: {', '.join(ADAPTERS)}"
        )
    return ADAPTERS[key]()
