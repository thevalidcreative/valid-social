"""Bluesky, through the AT Protocol."""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import regex

from ..errors import AuthProblem, Rejected, Uncertain, UsageProblem
from ..http import Http
from ..media import ImageRule, Prepared, VideoRule
from ..models import Account, Options, Part
from ..text import HASHTAG, count_graphemes, find_urls
from .base import (
    Adapter,
    Identity,
    Limits,
    PartContext,
    Problem,
    Session,
    Setup,
    quoted,
    wait_until_ready,
)

_MENTION = regex.compile(r"(?<![\w@])@((?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]*)")
_B32 = "234567abcdefghijklmnopqrstuvwxyz"
VIDEO_HOST = "https://video.bsky.app"
DEFAULT_SERVER = "https://bsky.social"


def new_tid() -> str:
    """A record key: 53 bits of microseconds, then 10 random bits."""
    value = (time.time_ns() // 1000) << 10 | secrets.randbelow(1024)
    return "".join(_B32[(value >> shift) & 31] for shift in range(60, -1, -5))


class Bluesky(Adapter):
    key = "bluesky"
    label = "Bluesky"
    secret_fields = ("app_password",)
    has_stats = True
    limits = Limits(
        text=300,
        count=count_graphemes,
        threads=True,
        images=10,
        image=ImageRule(("image/jpeg", "image/png", "image/webp"), 2_000_000),
        video=VideoRule(300_000_000),
    )
    guide = (
        "1. Open https://bsky.app/settings/app-passwords",
        "2. Create an app password. Don't use your main password.",
        "3. Enter your handle and the app password below.",
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        handle = setup.ask("Handle (such as you.bsky.social)").strip().lstrip("@")
        password = setup.secret("App password")
        session = self._login(setup.http, DEFAULT_SERVER, handle, password)
        return Identity(session["did"], session["handle"]), {"app_password": password}

    def _login(self, http: Http, server: str, handle: str, password: str) -> dict[str, Any]:
        try:
            return http.json(
                "POST",
                f"{server}/xrpc/com.atproto.server.createSession",
                json={"identifier": handle, "password": password},
            )
        except AuthProblem as exc:
            raise AuthProblem(
                "Bluesky did not accept that handle and app password.",
                "Create a new app password at https://bsky.app/settings/app-passwords",
            ) from exc

    def start(self, session: Session) -> None:
        server = session.settings.get("server", DEFAULT_SERVER)
        if urlsplit(server).scheme != "https":
            raise UsageProblem("The Bluesky server address must start with https://.")
        login = session.account.remote_id or session.account.handle
        if not login:
            raise UsageProblem("This Bluesky account needs a handle.")
        reply = self._login(session.http, server, login, session.creds.get("app_password"))
        self._token = reply["accessJwt"]
        self._did = reply["did"]
        self._handle = reply["handle"]
        self._server = server
        for service in (reply.get("didDoc") or {}).get("service", []):
            address = str(service.get("serviceEndpoint", ""))
            if str(service.get("id", "")).endswith("#atproto_pds") and address.startswith(
                "https://"
            ):
                self._server = address.rstrip("/")

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def verify(self, session: Session) -> Identity:
        self.start(session)
        return Identity(self._did, self._handle)

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        return [
            Problem("The text is over 3,000 bytes, Bluesky's limit.", "Shorten it.")
            for part in parts
            if len(part.text.encode()) > 3000
        ]

    def can_resume(self, checkpoint: dict[str, Any]) -> bool:
        # We choose the record's key, so we can look whether it exists.
        return "rkey" in checkpoint

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        if "committing" in ctx.checkpoint:
            existing = self._find(session, ctx.checkpoint["rkey"])
            if existing:
                return existing
        record = ctx.checkpoint.get("record")
        if record is None:
            record = self._record(session, ctx)
            # Saved together: a retry sends exactly the same record under the same key.
            ctx.remember(rkey=new_tid(), record=record)
        rkey = ctx.checkpoint["rkey"]
        ctx.committing()
        for attempt in (1, 2):
            try:
                reply = session.http.json(
                    "POST",
                    f"{self._server}/xrpc/com.atproto.repo.createRecord",
                    headers=self._auth(),
                    json={
                        "repo": self._did,
                        "collection": "app.bsky.feed.post",
                        "rkey": rkey,
                        "record": record,
                    },
                    commit=True,
                )
                return self._published(reply["uri"], reply["cid"])
            except Uncertain:
                ctx.doubt()
                existing = self._find(session, rkey)
                if existing:
                    return existing
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _published(self, uri: str, cid: str) -> dict[str, str]:
        rkey = uri.rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{self._handle}/post/{rkey}"
        return {"id": uri, "cid": cid, "url": url}

    def _find(self, session: Session, rkey: str) -> dict[str, str] | None:
        response = session.http.send(
            "GET",
            f"{self._server}/xrpc/com.atproto.repo.getRecord",
            headers=self._auth(),
            params={"repo": self._did, "collection": "app.bsky.feed.post", "rkey": rkey},
            allow=(400, 404),
        )
        data = response.json()
        if response.status_code == 200:
            return self._published(data["uri"], data["cid"])
        if data.get("error") == "RecordNotFound":
            return None
        raise Uncertain("Bluesky could not say whether the post is live.")

    def _record(self, session: Session, ctx: PartContext) -> dict[str, Any]:
        record: dict[str, Any] = {
            "$type": "app.bsky.feed.post",
            "text": ctx.part.text,
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if ctx.options.language:
            record["langs"] = [ctx.options.language]
        facets = self._facets(session, ctx.part.text)
        if facets:
            record["facets"] = facets
        if ctx.previous:
            first, last = ctx.previous[0], ctx.previous[-1]
            record["reply"] = {
                "root": {"uri": first["id"], "cid": first["cid"]},
                "parent": {"uri": last["id"], "cid": last["cid"]},
            }
        if ctx.media:
            record["embed"] = self._embed(session, ctx)
        return record

    def _facets(self, session: Session, text: str) -> list[dict[str, Any]]:
        """Links, tags and mentions, positioned by UTF-8 byte."""
        found: list[tuple[int, int, dict[str, str]]] = [
            (start, end, {"$type": "app.bsky.richtext.facet#link", "uri": url})
            for start, end, url in find_urls(text)
        ]
        links = [(start, end) for start, end, _ in found]

        def in_link(position: int) -> bool:
            return any(start <= position < end for start, end in links)

        for match in HASHTAG.finditer(text):
            if not in_link(match.start()) and count_graphemes(match[1]) <= 64:
                tag = {"$type": "app.bsky.richtext.facet#tag", "tag": match[1]}
                found.append((match.start(), match.end(), tag))
        for match in _MENTION.finditer(text):
            if in_link(match.start()):
                continue
            response = session.http.send(
                "GET",
                f"{self._server}/xrpc/com.atproto.identity.resolveHandle",
                params={"handle": match[1]},
                allow=(400, 404),
            )
            if response.status_code == 200:
                did = response.json()["did"]
                mention = {"$type": "app.bsky.richtext.facet#mention", "did": did}
                found.append((match.start(), match.end(), mention))
        return [
            {
                "index": {
                    "byteStart": len(text[:start].encode()),
                    "byteEnd": len(text[:end].encode()),
                },
                "features": [feature],
            }
            for start, end, feature in sorted(found, key=lambda f: f[0])
        ]

    def _embed(self, session: Session, ctx: PartContext) -> dict[str, Any]:
        if ctx.media[0].info.kind == "video":
            return self._video(session, ctx, ctx.media[0])
        items = []
        for number, item in enumerate(ctx.media, 1):
            ctx.progress(f"uploading image {number} of {len(ctx.media)}")
            blob = session.http.json(
                "POST",
                f"{self._server}/xrpc/com.atproto.repo.uploadBlob",
                headers={**self._auth(), "Content-Type": item.info.mime},
                content=item.path.read_bytes(),
            )["blob"]
            ratio = {"width": item.info.width, "height": item.info.height}
            items.append({"image": blob, "alt": item.alt, "aspectRatio": ratio})
        if len(items) <= 4:
            return {"$type": "app.bsky.embed.images", "images": items}
        gallery = [{"$type": "app.bsky.embed.gallery#image", **item} for item in items]
        return {"$type": "app.bsky.embed.gallery", "items": gallery}

    def _video(self, session: Session, ctx: PartContext, item: Prepared) -> dict[str, Any]:
        ctx.progress("uploading video")
        token = session.http.json(
            "GET",
            f"{self._server}/xrpc/com.atproto.server.getServiceAuth",
            headers=self._auth(),
            params={
                "aud": f"did:web:{urlsplit(self._server).hostname}",
                "lxm": "com.atproto.repo.uploadBlob",
                "exp": int(time.time()) + 1800,
            },
        )["token"]
        reply = session.http.send(
            "POST",
            f"{VIDEO_HOST}/xrpc/app.bsky.video.uploadVideo",
            params={"did": self._did, "name": f"{secrets.token_hex(8)}.mp4"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "video/mp4",
                "Content-Length": str(item.info.size),
            },
            build=lambda: {"content": _chunks(item)},
            timeout=600,
            allow=(409,),  # already processed: the reply still has the job
        ).json()
        job = reply.get("jobStatus") or reply

        def check() -> str | None:
            nonlocal job
            if job.get("blob"):
                return None
            if job.get("state") == "JOB_STATE_FAILED":
                raise Rejected(f"Bluesky could not process the video: {job.get('message', '')}")
            ctx.progress(f"processing video {job.get('progress', 0)}%")
            job = session.http.json(
                "GET",
                f"{VIDEO_HOST}/xrpc/app.bsky.video.getJobStatus",
                params={"jobId": job["jobId"]},
            )["jobStatus"]
            return None if job.get("blob") else "processing"

        wait_until_ready(check, (2.0,) * 30 + (10.0,) * 30, "The video")
        embed = {"$type": "app.bsky.embed.video", "video": job["blob"], "alt": item.alt}
        if item.info.width:
            embed["aspectRatio"] = {"width": item.info.width, "height": item.info.height}
        return embed

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        found = session.http.json(
            "GET",
            f"{self._server}/xrpc/app.bsky.feed.getPosts",
            headers=self._auth(),
            params={"uris": post["id"]},
        )["posts"]
        if not found:
            raise Rejected("Bluesky no longer has this post.")
        return {
            "likes": found[0].get("likeCount", 0),
            "replies": found[0].get("replyCount", 0),
            "reposts": found[0].get("repostCount", 0),
            "quotes": found[0].get("quoteCount", 0),
        }

    def compose_url(self, account: Account, text: str) -> str:
        return f"https://bsky.app/intent/compose?text={quoted(text)}"


def _chunks(item: Prepared) -> Any:
    with item.path.open("rb") as file:
        while chunk := file.read(1 << 20):
            yield chunk
