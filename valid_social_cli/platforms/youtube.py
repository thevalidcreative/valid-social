"""YouTube uploads, through the Data API with the person's own Google project."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from ..errors import AuthProblem, Rejected, Uncertain
from ..media import Prepared, VideoRule
from ..models import Account, Options, Part
from ..oauth import REDIRECT, pkce
from .base import (
    Adapter,
    Identity,
    Limits,
    PartContext,
    Problem,
    Session,
    Setup,
    bearer,
    expiry,
    refresh,
    sign_in_again,
)

API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105  an address
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly"
)


class YouTube(Adapter):
    key = "youtube"
    label = "YouTube"
    secret_fields = ("access_token", "refresh_token", "client_secret", "expires_at")
    has_stats = True
    limits = Limits(
        text=5000,
        images=0,
        video=VideoRule(256_000_000_000, formats=("video/mp4", "video/quicktime", "video/webm")),
        needs_media=True,
        needs_title=True,
        privacy=("public", "unlisted", "private"),
        video_alt=False,
    )
    guide = (
        "1. Open https://console.cloud.google.com, create a project "
        "and enable 'YouTube Data API v3'.",
        "2. Set up the OAuth consent screen as External, then publish the app.",
        "   If it stays in 'Testing', Google signs you out every 7 days.",
        "3. Under Credentials, create an OAuth client ID of type 'Desktop app'.",
        "4. Copy the Client ID and Client secret.",
        "Google may warn that the app is unverified. That app is your own.",
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        client_id = setup.ask("Client ID").strip()
        client_secret = setup.secret("Client secret")
        verifier, challenge = pkce()
        code = setup.authorize(
            "https://accounts.google.com/o/oauth2/v2/auth",
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "scope": SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
            },
        )
        reply = setup.http.json(
            "POST",
            TOKEN,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        if "refresh_token" not in reply:
            raise AuthProblem("Google did not allow a lasting login.", "Run the command again.")
        found = self._identity(setup.http, reply["access_token"])
        return Identity(found.id, found.handle, {"client_id": client_id}), {
            "access_token": reply["access_token"],
            "refresh_token": reply["refresh_token"],
            "client_secret": client_secret,
            "expires_at": expiry(reply.get("expires_in", 3600)),
        }

    def _identity(self, http: Any, token: str) -> Identity:
        channels = http.json(
            "GET",
            f"{API}/channels",
            headers={"Authorization": f"Bearer {token}"},
            params={"part": "snippet", "mine": "true"},
        ).get("items")
        if not channels:
            raise Rejected("That Google account has no YouTube channel.")
        return Identity(channels[0]["id"], channels[0]["snippet"]["title"])

    def start(self, session: Session) -> None:
        def renew() -> dict[str, str]:
            try:
                reply = session.http.json(
                    "POST",
                    TOKEN,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": session.creds.get("refresh_token"),
                        "client_id": session.settings["client_id"],
                        "client_secret": session.creds.get("client_secret"),
                    },
                )
            except (Rejected, AuthProblem) as exc:
                raise sign_in_again(session.account.name) from exc
            return {
                "access_token": reply["access_token"],
                "expires_at": expiry(reply.get("expires_in", 3600)),
            }

        refresh(session, timedelta(minutes=10), renew)

    def verify(self, session: Session) -> Identity:
        self.start(session)
        return self._identity(session.http, session.creds.get("access_token"))

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        found = []
        if len(options.title) > 100:
            found.append(Problem("The title is over YouTube's limit of 100 characters."))
        if any(c in options.title + "".join(p.text for p in parts) for c in "<>"):
            found.append(Problem("YouTube does not allow < or > in the title or description."))
        if len(" ".join(options.tags)) > 500:
            found.append(Problem("The tags are over YouTube's limit of 500 characters."))
        audience = "made for kids" if options.made_for_kids else "not made for kids"
        found.append(
            Problem(f"The video will be {options.privacy} and marked {audience}.", blocking=False)
        )
        return found

    def can_resume(self, checkpoint: dict[str, Any]) -> bool:
        # The upload address reports whether the upload already finished.
        return "upload_url" in checkpoint

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        item = ctx.media[0]
        size = item.info.size
        url = ctx.checkpoint.get("upload_url")
        sent: int | None = 0
        if url:
            done, sent = self._progress(session, url, size)
            if done:
                return done
            if sent is None and "committing" in ctx.checkpoint:
                # Finished and forgotten look the same, so a person has to check.
                raise Uncertain("YouTube no longer knows this upload, so it may already be live.")
        if not url or sent is None:
            url, sent = self._begin(session, ctx, item), 0
            ctx.remember(upload_url=url)
        ctx.committing()
        for attempt in range(1, 6):
            try:
                reply = self._send(session, ctx, item, url, sent or 0)
                return _published(reply["id"])
            except Uncertain:
                ctx.doubt()
                if attempt == 5:
                    raise
                done, sent = self._progress(session, url, size)
                if done:
                    return done
                if sent is None:
                    raise
        raise AssertionError("unreachable")

    def _begin(self, session: Session, ctx: PartContext, item: Prepared) -> str:
        options = ctx.options
        snippet: dict[str, Any] = {"title": options.title, "description": ctx.part.text}
        if options.tags:
            snippet["tags"] = list(options.tags)
        response = session.http.send(
            "POST",
            UPLOAD,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                **bearer(session),
                "X-Upload-Content-Length": str(item.info.size),
                "X-Upload-Content-Type": item.info.mime,
            },
            json={
                "snippet": snippet,
                "status": {
                    "privacyStatus": options.privacy,
                    "selfDeclaredMadeForKids": options.made_for_kids,
                },
            },
        )
        url = response.headers["location"]
        host = urlsplit(url).hostname or ""
        if not url.startswith("https://") or not host.endswith(".googleapis.com"):
            raise Rejected("YouTube gave an upload address on another site.")
        return url

    def _send(
        self, session: Session, ctx: PartContext, item: Prepared, url: str, start: int
    ) -> dict[str, Any]:
        size = item.info.size

        def body() -> Any:
            sent = start
            with item.path.open("rb") as file:
                file.seek(start)
                while chunk := file.read(1 << 20):
                    sent += len(chunk)
                    ctx.progress(f"uploading video {sent * 100 // size}%")
                    yield chunk

        headers = {
            **bearer(session),
            "Content-Type": item.info.mime,
            "Content-Length": str(size - start),
        }
        if start:
            headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"
        return session.http.json(
            "PUT",
            url,
            headers=headers,
            build=lambda: {"content": body()},
            timeout=900,
            commit=True,
        )

    def _progress(
        self, session: Session, url: str, size: int
    ) -> tuple[dict[str, str] | None, int | None]:
        """The finished video, or how many bytes YouTube has (None: upload discarded)."""
        response = session.http.send(
            "PUT",
            url,
            headers={
                **bearer(session),
                "Content-Length": "0",
                "Content-Range": f"bytes */{size}",
            },
            allow=(308, 404, 410),
        )
        if response.status_code in (404, 410):
            return None, None
        if response.status_code == 308:
            received = response.headers.get("range", "")
            return None, int(received.rsplit("-", 1)[1]) + 1 if "-" in received else 0
        return _published(response.json()["id"]), size

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        items = session.http.json(
            "GET",
            f"{API}/videos",
            headers=bearer(session),
            params={"part": "statistics", "id": post["id"]},
        ).get("items")
        if not items:
            raise Rejected("YouTube no longer has this video.")
        data = items[0]["statistics"]
        return {
            "views": int(data.get("viewCount", 0)),
            "likes": int(data.get("likeCount", 0)),
            "replies": int(data.get("commentCount", 0)),
        }

    def compose_url(self, account: Account, text: str) -> str:
        return "https://studio.youtube.com/"


def _published(video_id: str) -> dict[str, str]:
    return {"id": video_id, "url": f"https://youtu.be/{video_id}"}
