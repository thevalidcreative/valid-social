"""LinkedIn personal profiles, through the Posts API."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import regex

from ..errors import Rejected
from ..media import ImageRule, Prepared, VideoRule
from ..models import Account
from .base import (
    Adapter,
    Identity,
    Limits,
    PartContext,
    Session,
    Setup,
    bearer,
    expires_within,
    expiry,
    quoted,
    remote_id,
    sign_in_again,
)

API = "https://api.linkedin.com"
VERSION = "202611"  # supported until at least November 2027
REDIRECT = "https://localhost:8765/callback"
_RESERVED = regex.compile(r"[\\|{}@\[\]()<>#*_~]")
_SIMPLE_TAG = regex.compile(r"(?<![\w&/#])#(?!\d+\b)([^\W_]+)(?![\w])")


def little_text(text: str) -> str:
    """Escape LinkedIn's reserved characters, keeping hashtags clickable."""
    out, last = [], 0
    for tag in _SIMPLE_TAG.finditer(text):
        out.append(_RESERVED.sub(r"\\\g<0>", text[last : tag.start()]))
        out.append("{hashtag|\\#|" + tag[1] + "}")
        last = tag.end()
    out.append(_RESERVED.sub(r"\\\g<0>", text[last:]))
    return "".join(out)


class LinkedIn(Adapter):
    key = "linkedin"
    label = "LinkedIn"
    secret_fields = ("access_token", "expires_at")
    note = "LinkedIn asks you to connect again every 60 days."
    limits = Limits(
        text=3000,
        images=20,
        image=ImageRule(
            ("image/jpeg", "image/png", "image/gif"),
            20_000_000,
            max_side=8192,
            max_pixels=36_000_000,
        ),
        video=VideoRule(500_000_000, min_seconds=3, max_seconds=1800),
        gif_bytes=20_000_000,
        alt=4086,
        video_alt=False,
    )
    guide = (
        "1. Open https://www.linkedin.com/developers/apps and create an app.",
        "2. Under Products, add 'Share on LinkedIn' and "
        "'Sign In with LinkedIn using OpenID Connect'.",
        f"3. Under Auth, add this redirect URL exactly: {REDIRECT}",
        "4. Copy the Client ID and Primary Client Secret. The secret is used once and not saved.",
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        client_id = setup.ask("Client ID").strip()
        client_secret = setup.secret("Client secret")
        code = setup.authorize(
            "https://www.linkedin.com/oauth/v2/authorization",
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "scope": "openid profile w_member_social",
            },
        )
        reply = setup.http.json(
            "POST",
            "https://www.linkedin.com/oauth/v2/accessToken",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": REDIRECT,
            },
        )
        secrets = {
            "access_token": reply["access_token"],
            "expires_at": expiry(reply.get("expires_in", 5_184_000)),
        }
        return self._identity(setup.http, secrets["access_token"]), secrets

    def _identity(self, http: Any, token: str) -> Identity:
        me = http.json("GET", f"{API}/v2/userinfo", headers={"Authorization": f"Bearer {token}"})
        return Identity(me["sub"], me.get("name", ""))

    def start(self, session: Session) -> None:
        if not session.account.from_env and expires_within(session.creds, timedelta(0)):
            raise sign_in_again(session.account.name)

    def verify(self, session: Session) -> Identity:
        self.start(session)
        return self._identity(session.http, session.creds.get("access_token"))

    def _headers(self, session: Session) -> dict[str, str]:
        return {
            **bearer(session),
            "Linkedin-Version": VERSION,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        owner = f"urn:li:person:{remote_id(self, session)}"
        body: dict[str, Any] = {
            "author": owner,
            "commentary": little_text(ctx.part.text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if ctx.media and ctx.media[0].info.kind == "video":
            video = self._video(session, ctx, owner, ctx.media[0])
            title = ctx.options.title or ctx.media[0].path.stem
            body["content"] = {"media": {"title": title, "id": video}}
        elif ctx.media:
            images = []
            for number, item in enumerate(ctx.media, 1):
                ctx.progress(f"uploading image {number} of {len(ctx.media)}")
                images.append({"id": self._image(session, owner, item), "altText": item.alt})
            body["content"] = (
                {"media": images[0]} if len(images) == 1 else {"multiImage": {"images": images}}
            )
        ctx.committing()
        response = session.http.send(
            "POST", f"{API}/rest/posts", headers=self._headers(session), json=body, commit=True
        )
        urn = response.headers["x-restli-id"]
        return {"id": urn, "url": f"https://www.linkedin.com/feed/update/{urn}/"}

    def _image(self, session: Session, owner: str, item: Prepared) -> str:
        started = session.http.json(
            "POST",
            f"{API}/rest/images?action=initializeUpload",
            headers=self._headers(session),
            json={"initializeUploadRequest": {"owner": owner}},
        )["value"]
        session.http.send(
            "PUT",
            _linkedin_address(started["uploadUrl"]),
            headers={**bearer(session), "Content-Type": item.info.mime},
            content=item.path.read_bytes(),
            timeout=300,
        )
        return str(started["image"])

    def _video(self, session: Session, ctx: PartContext, owner: str, item: Prepared) -> str:
        started = session.http.json(
            "POST",
            f"{API}/rest/videos?action=initializeUpload",
            headers=self._headers(session),
            json={
                "initializeUploadRequest": {
                    "owner": owner,
                    "fileSizeBytes": item.info.size,
                    "uploadCaptions": False,
                    "uploadThumbnail": False,
                }
            },
        )["value"]
        etags = []
        pieces = started["uploadInstructions"]
        with item.path.open("rb") as file:
            for number, piece in enumerate(pieces, 1):
                ctx.progress(f"uploading video {number} of {len(pieces)}")
                file.seek(piece["firstByte"])
                data = file.read(piece["lastByte"] - piece["firstByte"] + 1)
                response = session.http.send(
                    "PUT",
                    _linkedin_address(piece["uploadUrl"]),
                    headers={"Content-Type": "application/octet-stream"},
                    content=data,
                    timeout=300,
                )
                etags.append(response.headers["etag"])
        session.http.send(
            "POST",
            f"{API}/rest/videos?action=finalizeUpload",
            headers=self._headers(session),
            json={
                "finalizeUploadRequest": {
                    "video": started["video"],
                    "uploadToken": started.get("uploadToken", ""),
                    "uploadedPartIds": etags,
                }
            },
        )
        return str(started["video"])

    def compose_url(self, account: Account, text: str) -> str:
        return f"https://www.linkedin.com/feed/?shareActive=true&text={quoted(text)}"


def _linkedin_address(url: str) -> str:
    """Upload addresses come from the API. Never send a login anywhere else."""
    host = url.split("/")[2] if url.startswith("https://") else ""
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        raise Rejected("LinkedIn gave an upload address on another site.")
    return url
