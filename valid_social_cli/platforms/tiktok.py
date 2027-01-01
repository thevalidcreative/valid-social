"""TikTok: assisted only.

Its Content Posting API keeps posts private until an audit passes, and its rules
say a tool for uploading to your own accounts is not an acceptable use.
"""

from __future__ import annotations

from ..errors import UsageProblem
from ..media import ImageRule, VideoRule
from ..models import Account
from .base import Adapter, Identity, Limits, PartContext, Session, Setup


class TikTok(Adapter):
    key = "tiktok"
    label = "TikTok"
    note = "Assisted only: TikTok's rules do not allow a personal tool like this to publish."
    limits = Limits(
        text=2200,
        images=35,
        image=ImageRule(("image/jpeg", "image/webp"), 20_000_000),
        video=VideoRule(4_000_000_000, formats=("video/mp4", "video/quicktime", "video/webm")),
        needs_media=True,
        video_alt=False,
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        raise self._assisted_only()

    def verify(self, session: Session) -> Identity:
        raise self._assisted_only()

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        raise self._assisted_only()

    def _assisted_only(self) -> UsageProblem:
        return UsageProblem(
            "TikTok works only in assisted mode.",
            "Add it with: valid-social account add tiktok --assisted",
        )

    def compose_url(self, account: Account, text: str) -> str:
        return "https://www.tiktok.com/upload"
