"""Mastodon, on any server."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from ..errors import Rejected, Uncertain, UsageProblem
from ..media import ImageRule, VideoRule
from ..models import Account
from ..oauth import REDIRECT, pkce
from ..text import count_mastodon
from .base import (
    Adapter,
    Identity,
    Limits,
    PartContext,
    Session,
    Setup,
    bearer,
    quoted,
    wait_until_ready,
)

SCOPES = "read:accounts read:statuses write:statuses write:media"
_IMAGES = ("image/jpeg", "image/png", "image/webp", "image/gif")


def server_address(text: str) -> str:
    """Accept ``mastodon.social``, a full address or ``@me@mastodon.social``."""
    text = text.strip().rstrip("/")
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    if "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if not parts.hostname or (parts.scheme != "https" and not local):
        raise UsageProblem("That is not a Mastodon server address.", "Try mastodon.social")
    return f"{parts.scheme}://{parts.netloc}"


class Mastodon(Adapter):
    key = "mastodon"
    label = "Mastodon"
    secret_fields = ("access_token",)
    has_stats = True
    limits = Limits(
        text=500,
        count=count_mastodon,
        threads=True,
        images=4,
        image=ImageRule(_IMAGES, 16_000_000, max_side=8192, max_pixels=33_177_600),
        video=VideoRule(99_000_000, formats=("video/mp4", "video/quicktime", "video/webm")),
        gif_bytes=16_000_000,
        privacy=("public", "unlisted", "private"),
    )
    guide = ("Nothing to register. Your browser opens so you can approve access.",)

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        server = server_address(setup.ask("Server (such as mastodon.social)"))
        app = setup.http.json(
            "POST",
            f"{server}/api/v1/apps",
            data={
                "client_name": "Valid-Social",
                "redirect_uris": REDIRECT,
                "scopes": SCOPES,
                "website": "https://github.com/thevalidcreative/valid-social",
            },
        )
        verifier, challenge = pkce()
        code = setup.authorize(
            f"{server}/oauth/authorize",
            {
                "response_type": "code",
                "client_id": app["client_id"],
                "redirect_uri": REDIRECT,
                "scope": SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        token = setup.http.json(
            "POST",
            f"{server}/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": app["client_id"],
                "client_secret": app["client_secret"],
                "redirect_uri": REDIRECT,
                "scope": SCOPES,
                "code_verifier": verifier,
            },
        )["access_token"]
        return self._identity(setup.http, server, token), {"access_token": token}

    def _identity(self, http: Any, server: str, token: str) -> Identity:
        me = http.json(
            "GET",
            f"{server}/api/v1/accounts/verify_credentials",
            headers={"Authorization": f"Bearer {token}"},
        )
        host = urlsplit(server).netloc
        settings = {"server": server, "limits": self._server_limits(http, server)}
        return Identity(f"{me['id']}@{host}", f"@{me['username']}@{host}", settings)

    def _server_limits(self, http: Any, server: str) -> dict[str, Any]:
        """This server's own limits, saved so checks work offline."""
        response = http.send("GET", f"{server}/api/v2/instance", allow=(404,))
        if response.status_code == 404:
            return {}
        config = response.json().get("configuration", {})
        statuses, media = config.get("statuses", {}), config.get("media_attachments", {})
        found = {
            "text": statuses.get("max_characters"),
            "images": statuses.get("max_media_attachments"),
            "url": statuses.get("characters_reserved_per_url"),
            "image_bytes": media.get("image_size_limit"),
            "image_pixels": media.get("image_matrix_limit"),
            "video_bytes": media.get("video_size_limit"),
            "alt": media.get("description_limit"),
            "types": media.get("supported_mime_types"),
        }
        return {k: v for k, v in found.items() if v}

    def _server(self, account: Account) -> str:
        server = account.settings.get("server")
        if not server:
            raise UsageProblem(f"The account '{account.name}' needs a 'server' setting.")
        return server_address(server)

    def verify(self, session: Session) -> Identity:
        server = self._server(session.account)
        return self._identity(session.http, server, session.creds.get("access_token"))

    def limits_for(self, account: Account) -> Limits:
        own = account.settings.get("limits") or {}
        base = self.limits
        assert base.video
        types = own.get("types") or [*base.image.formats, *base.video.formats]
        return replace(
            base,
            text=own.get("text", base.text),
            count=partial(count_mastodon, url_width=own.get("url", 23)),
            images=own.get("images", base.images),
            alt=own.get("alt", base.alt),
            gif_bytes=own.get("image_bytes", base.gif_bytes),
            image=replace(
                base.image,
                formats=tuple(f for f in _IMAGES if f in types) or base.image.formats,
                max_bytes=own.get("image_bytes", base.image.max_bytes),
                max_pixels=own.get("image_pixels", base.image.max_pixels),
            ),
            video=replace(
                base.video,
                formats=tuple(f for f in base.video.formats if f in types) or ("video/mp4",),
                max_bytes=own.get("video_bytes", base.video.max_bytes),
            ),
        )

    def can_resume(self, checkpoint: dict[str, Any]) -> bool:
        # Mastodon remembers our idempotency key for up to an hour.
        started = checkpoint.get("committing")
        if not started or "media_ids" not in checkpoint:
            return False
        age = datetime.now(timezone.utc) - datetime.fromisoformat(started)
        return age < timedelta(minutes=45)

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        server = self._server(session.account)
        if "media_ids" not in ctx.checkpoint:
            ctx.remember(media_ids=self._upload(session, server, ctx))
        body: dict[str, Any] = {"status": ctx.part.text, "visibility": ctx.options.privacy}
        if ctx.checkpoint["media_ids"]:
            body["media_ids"] = ctx.checkpoint["media_ids"]
        if ctx.options.language:
            body["language"] = ctx.options.language
        if ctx.previous:
            body["in_reply_to_id"] = ctx.previous[-1]["id"]
        ctx.committing()
        for attempt in (1, 2, 3):
            try:
                reply = session.http.json(
                    "POST",
                    f"{server}/api/v1/statuses",
                    headers={**bearer(session), "Idempotency-Key": ctx.key},
                    json=body,
                    commit=True,
                )
                return {"id": str(reply["id"]), "url": reply.get("url") or reply.get("uri", "")}
            except Uncertain:
                ctx.doubt()
                # Safe: the same key returns the first post instead of making another.
                if attempt == 3:
                    raise
        raise AssertionError("unreachable")

    def _upload(self, session: Session, server: str, ctx: PartContext) -> list[str]:
        ids = []
        for number, item in enumerate(ctx.media, 1):
            ctx.progress(f"uploading {number} of {len(ctx.media)}")

            def files(item: Any = item) -> dict[str, Any]:
                return {"files": {"file": (item.path.name, item.path.open("rb"), item.info.mime)}}

            response = session.http.send(
                "POST",
                f"{server}/api/v2/media",
                headers=bearer(session),
                data={"description": item.alt} if item.alt else {},
                build=files,
                timeout=600,
            )
            media_id = str(response.json()["id"])
            if response.status_code == 202:
                ctx.progress("processing media")
                self._wait(session, server, media_id)
            ids.append(media_id)
        return ids

    def _wait(self, session: Session, server: str, media_id: str) -> None:
        def check() -> str | None:
            response = session.http.send(
                "GET", f"{server}/api/v1/media/{media_id}", headers=bearer(session), allow=(206,)
            )
            return "processing" if response.status_code == 206 else None

        wait_until_ready(check, (1.0, 2.0, 3.0) + (5.0,) * 60, "The media")

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        server = self._server(session.account)
        response = session.http.send(
            "GET", f"{server}/api/v1/statuses/{post['id']}", headers=bearer(session), allow=(404,)
        )
        if response.status_code == 404:
            raise Rejected("Mastodon no longer has this post.")
        data = response.json()
        return {
            "likes": data.get("favourites_count", 0),
            "replies": data.get("replies_count", 0),
            "reposts": data.get("reblogs_count", 0),
        }

    def compose_url(self, account: Account, text: str) -> str:
        server = account.settings.get("server")
        base = server_address(server) if server else "https://mastodon.social"
        return f"{base}/share?text={quoted(text)}"
