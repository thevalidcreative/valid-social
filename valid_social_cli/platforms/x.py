"""X, through API v2 with the person's own developer app."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..errors import AuthProblem, Rejected, UsageProblem
from ..media import ImageRule, Prepared, VideoRule
from ..models import Account, Options, Part
from ..oauth import REDIRECT, pkce
from ..text import count_x, x_has_link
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
    quoted,
    refresh,
    remote_id,
    sign_in_again,
    wait_until_ready,
)

API = "https://api.x.com/2"
SCOPES = "tweet.read tweet.write users.read media offline.access"
CHUNK = 4_000_000
PRICE, PRICE_WITH_LINK, PRICE_ALT = 0.015, 0.20, 0.005


def estimated_cost(parts: tuple[Part, ...]) -> float:
    """US dollars, from X's price list read on 1 January 2027."""
    total = 0.0
    for part in parts:
        total += PRICE_WITH_LINK if x_has_link(part.text) else PRICE
        total += PRICE_ALT * sum(1 for m in part.media if m.alt)
    return total


class X(Adapter):
    key = "x"
    label = "X"
    secret_fields = ("access_token", "refresh_token", "expires_at")
    has_stats = True
    note = "X charges your developer account for every post."
    limits = Limits(
        text=280,
        count=count_x,
        threads=True,
        images=20,
        image=ImageRule(("image/jpeg", "image/png", "image/webp"), 5_000_000, max_side=8192),
        video=VideoRule(512_000_000, min_seconds=0.5, max_seconds=1200),
        gif_bytes=15_000_000,
        alt=1000,
        video_alt=False,
    )
    guide = (
        "1. Open https://console.x.com, create an app and buy API credits.",
        "2. In the app's authentication settings choose 'Native App', with Read and write access.",
        f"3. Add this callback address exactly: {REDIRECT}",
        "4. Copy the OAuth 2.0 Client ID.",
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        client_id = setup.ask("Client ID").strip()
        verifier, challenge = pkce()
        code = setup.authorize(
            "https://x.com/i/oauth2/authorize",
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "scope": SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        reply = setup.http.json(
            "POST",
            f"{API}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        secrets = self._tokens(reply)
        me = setup.http.json(
            "GET",
            f"{API}/users/me",
            headers={"Authorization": f"Bearer {secrets['access_token']}"},
        )["data"]
        return Identity(me["id"], f"@{me['username']}", {"client_id": client_id}), secrets

    def _tokens(self, reply: dict[str, Any]) -> dict[str, str]:
        if "refresh_token" not in reply:
            raise AuthProblem("X did not allow a lasting login.", "Approve every permission.")
        return {
            "access_token": reply["access_token"],
            "refresh_token": reply["refresh_token"],
            "expires_at": expiry(reply.get("expires_in", 7200)),
        }

    def start(self, session: Session) -> None:
        if session.account.from_env:
            raise UsageProblem(
                "X accounts cannot come from an environment variable.",
                "X replaces the login every two hours, so it must be stored in a system keychain.",
            )

        def renew() -> dict[str, str]:
            try:
                reply = session.http.json(
                    "POST",
                    f"{API}/oauth2/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": session.creds.get("refresh_token"),
                        "client_id": session.settings["client_id"],
                    },
                )
            except (Rejected, AuthProblem) as exc:
                raise sign_in_again(session.account.name) from exc
            return self._tokens(reply)

        refresh(session, timedelta(minutes=10), renew)

    def verify(self, session: Session) -> Identity:
        self.start(session)
        me = session.http.json("GET", f"{API}/users/me", headers=bearer(session))["data"]
        return Identity(me["id"], f"@{me['username']}")

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        cost = estimated_cost(parts)
        linked = any(x_has_link(p.text) for p in parts)
        why = " Posts with a link cost far more than posts without." if linked else ""
        return [Problem(f"X will charge about ${cost:.3f}.{why}", blocking=False)]

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        body: dict[str, Any] = {}
        if ctx.part.text:
            body["text"] = ctx.part.text
        if ctx.media:
            ids = [self._upload(session, ctx, item, n) for n, item in enumerate(ctx.media, 1)]
            body["media"] = {"media_ids": ids}
        if ctx.previous:
            body["reply"] = {"in_reply_to_tweet_id": ctx.previous[-1]["id"]}
        ctx.committing()
        reply = session.http.json(
            "POST", f"{API}/tweets", headers=bearer(session), json=body, commit=True
        )
        post_id = str(reply["data"]["id"])
        handle = session.account.handle.lstrip("@") or "i"
        return {"id": post_id, "url": f"https://x.com/{handle}/status/{post_id}"}

    def _upload(self, session: Session, ctx: PartContext, item: Prepared, number: int) -> str:
        ctx.progress(f"uploading {number} of {len(ctx.media)}")
        category = {"image": "tweet_image", "gif": "tweet_gif", "video": "tweet_video"}
        kind = category[item.info.kind]
        if kind == "tweet_image":
            reply = session.http.json(
                "POST",
                f"{API}/media/upload",
                headers=bearer(session),
                data={"media_category": kind},
                build=lambda: {"files": {"media": (item.path.name, item.path.read_bytes())}},
            )
            media_id = str(reply["data"]["id"])
        else:
            media_id = self._upload_chunks(session, ctx, item, kind)
        if item.alt and kind != "tweet_video":
            session.http.send(
                "POST",
                f"{API}/media/metadata",
                headers=bearer(session),
                json={"id": media_id, "metadata": {"alt_text": {"text": item.alt}}},
            )
        return media_id

    def _upload_chunks(
        self, session: Session, ctx: PartContext, item: Prepared, category: str
    ) -> str:
        started = session.http.json(
            "POST",
            f"{API}/media/upload/initialize",
            headers=bearer(session),
            json={
                "media_type": item.info.mime,
                "total_bytes": item.info.size,
                "media_category": category,
            },
        )
        media_id = str(started["data"]["id"])
        with item.path.open("rb") as file:
            index = 0
            while chunk := file.read(CHUNK):
                session.http.send(
                    "POST",
                    f"{API}/media/upload/{media_id}/append",
                    headers=bearer(session),
                    data={"segment_index": str(index)},
                    files={"media": ("chunk", chunk)},
                    timeout=300,
                )
                index += 1
                ctx.progress(f"uploading {min(100, index * CHUNK * 100 // item.info.size)}%")
        state = session.http.json(
            "POST", f"{API}/media/upload/{media_id}/finalize", headers=bearer(session)
        )["data"].get("processing_info")

        def check() -> str | None:
            nonlocal state
            if not state or state["state"] == "succeeded":
                return None
            if state["state"] == "failed":
                reason = (state.get("error") or {}).get("message", "no reason given")
                raise Rejected(f"X could not process the media: {reason}")
            ctx.progress("processing media")
            state = session.http.json(
                "GET",
                f"{API}/media/upload",
                headers=bearer(session),
                params={"command": "STATUS", "media_id": media_id},
            )["data"].get("processing_info")
            return None if not state or state["state"] == "succeeded" else "processing"

        wait_until_ready(check, (1.0, 2.0, 5.0) + (10.0,) * 60, "The media")
        return media_id

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        remote_id(self, session)
        data = session.http.json(
            "GET",
            f"{API}/tweets/{post['id']}",
            headers=bearer(session),
            params={"tweet.fields": "public_metrics"},
        ).get("data")
        if not data:
            raise Rejected("X no longer has this post.")
        metrics = data.get("public_metrics", {})
        names = {
            "like_count": "likes",
            "reply_count": "replies",
            "retweet_count": "reposts",
            "quote_count": "quotes",
            "impression_count": "views",
        }
        return {label: metrics[key] for key, label in names.items() if key in metrics}

    def compose_url(self, account: Account, text: str) -> str:
        return f"https://x.com/intent/post?text={quoted(text)}"
