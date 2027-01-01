"""Facebook Pages, Threads and Instagram, which share Meta's conventions."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..errors import AuthProblem, Rejected, Uncertain, UsageProblem, ValidSocialError
from ..media import ImageRule, VideoRule
from ..models import Account, Media, Options, Part
from ..text import count_threads, find_urls, hashtags
from .base import (
    Adapter,
    Identity,
    Limits,
    PartContext,
    Problem,
    Session,
    Setup,
    bearer,
    expires_within,
    expiry,
    quoted,
    refresh,
    remote_id,
    sign_in_again,
    wait_until_ready,
)

GRAPH_VERSION = "v27.0"
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
GRAPH_VIDEO = f"https://graph-video.facebook.com/{GRAPH_VERSION}"
INSTAGRAM = f"https://graph.instagram.com/{GRAPH_VERSION}"
THREADS = "https://graph.threads.com/v1.0"
_VIDEO_ENDINGS = (".mp4", ".mov", ".m4v")


def is_video(media: Media) -> bool:
    return media.source.lower().split("?")[0].endswith(_VIDEO_ENDINGS)


class FacebookPage(Adapter):
    key = "facebook"
    label = "Facebook Page"
    secret_fields = ("access_token",)
    has_stats = True
    note = "Pages only. Facebook has no official way to publish to a personal profile."
    limits = Limits(
        text=63_206,
        images=10,
        image=ImageRule(("image/jpeg", "image/png"), 10_000_000),
        video=VideoRule(1_000_000_000),
        alt=1000,
        video_alt=False,
    )
    guide = (
        "1. Open https://developers.facebook.com/apps, create a Business app and stay its admin.",
        "2. Open https://developers.facebook.com/tools/explorer and choose your app.",
        "3. Add the permissions pages_show_list, pages_read_engagement, pages_manage_posts.",
        "4. Generate a User access token, approving the Page you want.",
        "The app secret and user token are used once and not saved. Only the Page's token is kept.",
    )

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        app_id = setup.ask("App ID").strip()
        app_secret = setup.secret("App secret")
        short = setup.secret("User access token")
        token = setup.http.json(
            "GET",
            f"{GRAPH}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short,
            },
        )["access_token"]
        pages = setup.http.json(
            "GET", f"{GRAPH}/me/accounts", params={"access_token": token, "limit": "100"}
        )["data"]
        if not pages:
            raise Rejected(
                "That login manages no Pages.",
                "Generate the token again and approve the Page you want to post to.",
            )
        page = pages[0]
        if len(pages) > 1:
            for number, item in enumerate(pages, 1):
                setup.say(f"  {number}. {item['name']}")
            answer = setup.ask("Page number", default="1")
            if not answer.isdigit() or not 1 <= int(answer) <= len(pages):
                raise UsageProblem("That is not one of the numbers listed.")
            page = pages[int(answer) - 1]
        return Identity(page["id"], page["name"]), {"access_token": page["access_token"]}

    def verify(self, session: Session) -> Identity:
        me = session.http.json(
            "GET", f"{GRAPH}/me", headers=bearer(session), params={"fields": "id,name"}
        )
        return Identity(me["id"], me["name"])

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        page = remote_id(self, session)
        if ctx.media and ctx.media[0].info.kind == "video":
            return self._video(session, ctx, page)
        body = {"message": ctx.part.text}
        for number, item in enumerate(ctx.media):
            ctx.progress(f"uploading image {number + 1} of {len(ctx.media)}")
            fields = {"published": "false"}
            if item.alt:
                fields["alt_text_custom"] = item.alt
            photo = session.http.json(
                "POST",
                f"{GRAPH}/{page}/photos",
                headers=bearer(session),
                data=fields,
                files={"source": (item.path.name, item.path.read_bytes(), item.info.mime)},
                timeout=300,
            )
            body[f"attached_media[{number}]"] = f'{{"media_fbid":"{photo["id"]}"}}'
        links = find_urls(ctx.part.text)
        if links and not ctx.media:
            body["link"] = links[0][2]
        ctx.committing()
        post_id = session.http.json(
            "POST", f"{GRAPH}/{page}/feed", headers=bearer(session), data=body, commit=True
        )["id"]
        return {"id": post_id, "url": f"https://www.facebook.com/{post_id}"}

    def _video(self, session: Session, ctx: PartContext, page: str) -> dict[str, str]:
        item = ctx.media[0]
        ctx.progress("uploading video")
        fields = {"description": ctx.part.text}
        if ctx.options.title:
            fields["title"] = ctx.options.title
        ctx.committing()
        video_id = session.http.json(
            "POST",
            f"{GRAPH_VIDEO}/{page}/videos",
            headers=bearer(session),
            data=fields,
            build=lambda: {
                "files": {"source": (item.path.name, item.path.open("rb"), item.info.mime)}
            },
            timeout=900,
            commit=True,
        )["id"]
        return {"id": video_id, "url": f"https://www.facebook.com/{page}/videos/{video_id}"}

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        fields = "reactions.summary(total_count).limit(0),comments.summary(total_count).limit(0)"
        if "_" in post["id"]:
            fields += ",shares"
        data = session.http.json(
            "GET", f"{GRAPH}/{post['id']}", headers=bearer(session), params={"fields": fields}
        )

        def total(name: str) -> int:
            return int(data.get(name, {}).get("summary", {}).get("total_count", 0))

        return {
            "likes": total("reactions"),
            "replies": total("comments"),
            "reposts": data.get("shares", {}).get("count", 0),
        }

    def compose_url(self, account: Account, text: str) -> str:
        return "https://www.facebook.com/"


class _Container(Adapter):
    """Threads and Instagram publish in two steps: make a container, then publish it."""

    secret_fields = ("access_token", "expires_at")
    api: str
    status_field: str
    publish_edge: str
    refresh_grant: str

    def start(self, session: Session) -> None:
        if session.account.from_env:
            return

        def renew() -> dict[str, str]:
            return self._renewed(session.http, session.creds.get("access_token"))

        # Tokens last 60 days and must be at least a day old to be renewed. Renewing
        # from the third day on also covers a token that was not new when pasted.
        try:
            refresh(session, timedelta(days=57), renew)
        except AuthProblem as exc:
            raise sign_in_again(session.account.name) from exc
        except ValidSocialError:
            # The current token may well still work, and is renewed next time.
            if expires_within(session.creds, timedelta(0)):
                raise sign_in_again(session.account.name) from None

    def _renewed(self, http: Any, token: str) -> dict[str, str]:
        host = self.api.rsplit("/", 1)[0]
        reply = http.json(
            "GET",
            f"{host}/refresh_access_token",
            params={"grant_type": self.refresh_grant, "access_token": token},
        )
        return {"access_token": reply["access_token"], "expires_at": expiry(reply["expires_in"])}

    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        token = setup.secret("Access token")
        identity = self._identity(setup.http, token)
        # A new token cannot be renewed for a day, so assume it will last its 60 days.
        return identity, {"access_token": token, "expires_at": expiry(59 * 86400)}

    def _identity(self, http: Any, token: str) -> Identity:
        raise NotImplementedError

    def verify(self, session: Session) -> Identity:
        self.start(session)
        return self._identity(session.http, session.creds.get("access_token"))

    def can_resume(self, checkpoint: dict[str, Any]) -> bool:
        # The container knows whether it was published.
        return "container" in checkpoint

    def _create(self, session: Session, user: str, fields: dict[str, str]) -> str:
        edge = "threads" if self.key == "threads" else "media"
        return str(
            session.http.json(
                "POST", f"{self.api}/{user}/{edge}", headers=bearer(session), data=fields
            )["id"]
        )

    def _status(self, session: Session, container: str) -> str:
        fields = self.status_field + (",error_message" if self.key == "threads" else ",status")
        data = session.http.json(
            "GET", f"{self.api}/{container}", headers=bearer(session), params={"fields": fields}
        )
        status = str(data.get(self.status_field, ""))
        if status == "ERROR":
            reason = data.get("error_message") or data.get("status") or "no reason given"
            raise Rejected(f"{self.label} could not process the post: {reason}")
        return status

    def _wait(self, session: Session, container: str) -> None:
        def check() -> str | None:
            status = self._status(session, container)
            if status == "EXPIRED":
                raise Rejected(f"{self.label} kept the post for a day, then discarded it.")
            return None if status in ("FINISHED", "PUBLISHED") else "processing"

        wait_until_ready(check, (2.0, 5.0, 10.0, 20.0, 30.0) + (60.0,) * 5, "The post")

    def _container(self, session: Session, ctx: PartContext, user: str) -> str:
        raise NotImplementedError

    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        user = remote_id(self, session)
        container = ctx.checkpoint.get("container")
        if container and self._status(session, container) == "EXPIRED":
            container = None  # never published, so start again
        if not container:
            container = self._container(session, ctx, user)
            ctx.remember(container=container)
        ctx.progress("processing")
        self._wait(session, container)
        ctx.committing()
        for attempt in (1, 2):
            if self._status(session, container) == "PUBLISHED":
                return self._already_published(session, user, container)
            try:
                post_id = session.http.json(
                    "POST",
                    f"{self.api}/{user}/{self.publish_edge}",
                    headers=bearer(session),
                    data={"creation_id": container},
                    commit=True,
                )["id"]
                return self._published(session, str(post_id))
            except Uncertain:
                ctx.doubt()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _published(self, session: Session, post_id: str) -> dict[str, str]:
        """The post is live by now, so a failure here must not look like a failed post."""
        try:
            data = session.http.json(
                "GET",
                f"{self.api}/{post_id}",
                headers=bearer(session),
                params={"fields": "permalink"},
            )
            return {"id": post_id, "url": data.get("permalink", "")}
        except Exception:
            return {"id": post_id, "url": ""}

    def _already_published(self, session: Session, user: str, container: str) -> dict[str, str]:
        raise NotImplementedError


def _web_media_problems(label: str, parts: tuple[Part, ...]) -> list[Problem]:
    return [
        Problem(
            f"{label} fetches media from the web, so {m.name} must be at a public https address.",
            f"Put the file online and use its address, or publish by hand with --assist. "
            f"'valid-social prepare' makes a copy that meets {label}'s rules.",
        )
        for part in parts
        for m in part.media
        if not m.source.startswith("https://")
    ]


class Threads(_Container):
    key = "threads"
    label = "Threads"
    api = THREADS
    status_field = "status"
    publish_edge = "threads_publish"
    refresh_grant = "th_refresh_token"
    note = "Images and video must already be at a public web address."
    limits = Limits(
        text=500,
        count=count_threads,
        threads=True,
        images=20,
        image=ImageRule(("image/jpeg", "image/png"), 8_000_000, ratio=(0.1, 10)),
        video=VideoRule(1_000_000_000, max_seconds=300),
        mixed=True,
        media_from_web=True,
        alt=1000,
    )
    guide = (
        "1. Open https://developers.facebook.com/apps and create an app with the Threads use case.",
        "2. Under App roles, add your Threads account as a Threads Tester.",
        "3. Accept the invitation in Threads: Settings, Account, Website permissions.",
        "4. Get a long-lived access token with threads_basic and threads_content_publish.",
    )

    def _identity(self, http: Any, token: str) -> Identity:
        me = http.json(
            "GET",
            f"{THREADS}/me",
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "id,username"},
        )
        return Identity(str(me["id"]), f"@{me['username']}")

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        found = _web_media_problems(self.label, parts)
        for part in parts:
            if len({url for _, _, url in find_urls(part.text)}) > 5:
                found.append(Problem("Threads allows at most 5 links in a post."))
        return found

    def _container(self, session: Session, ctx: PartContext, user: str) -> str:
        fields = {"text": ctx.part.text}
        if ctx.previous:
            fields["reply_to_id"] = ctx.previous[-1]["id"]
        media = ctx.part.media
        if not media:
            return self._create(session, user, {**fields, "media_type": "TEXT"})
        if len(media) == 1:
            return self._create(session, user, {**fields, **self._item(media[0])})
        children = []
        for item in media:
            child = self._create(session, user, {**self._item(item), "is_carousel_item": "true"})
            self._wait(session, child)
            children.append(child)
        fields.update(media_type="CAROUSEL", children=",".join(children))
        return self._create(session, user, fields)

    def _item(self, item: Media) -> dict[str, str]:
        kind = "VIDEO" if is_video(item) else "IMAGE"
        fields = {"media_type": kind, f"{kind.lower()}_url": item.source}
        if item.alt:
            fields["alt_text"] = item.alt
        return fields

    def _already_published(self, session: Session, user: str, container: str) -> dict[str, str]:
        # Documented: publishing the same container again returns the existing post.
        reply = session.http.json(
            "POST",
            f"{THREADS}/{user}/threads_publish",
            headers=bearer(session),
            data={"creation_id": container},
            commit=True,
        )
        return self._published(session, str(reply["id"]))

    def compose_url(self, account: Account, text: str) -> str:
        return f"https://www.threads.com/intent/post?text={quoted(text)}"


class Instagram(_Container):
    key = "instagram"
    label = "Instagram"
    api = INSTAGRAM
    status_field = "status_code"
    publish_edge = "media_publish"
    refresh_grant = "ig_refresh_token"
    has_stats = True
    note = (
        "Professional accounts only. Images and video must already be at a public web address. "
        "For a personal account, add it with --assisted."
    )
    limits = Limits(
        text=2200,
        images=20,
        image=ImageRule(("image/jpeg",), 8_000_000, max_side=1440, ratio=(0.8, 1.91)),
        video=VideoRule(300_000_000, min_seconds=3, max_seconds=900),
        mixed=True,
        needs_media=True,
        media_from_web=True,
        alt=1000,
        video_alt=False,
    )
    guide = (
        "1. In the Instagram app, switch to a professional (Creator or Business) account.",
        "2. Open https://developers.facebook.com/apps, create a Business app and add Instagram.",
        "3. Choose 'API setup with Instagram login' and add your account.",
        "4. Under 'Generate access tokens', generate a token that allows publishing.",
    )

    def _identity(self, http: Any, token: str) -> Identity:
        me = http.json(
            "GET",
            f"{INSTAGRAM}/me",
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "user_id,username"},
        )
        return Identity(str(me["user_id"]), f"@{me['username']}")

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        found = _web_media_problems(self.label, parts)
        for part in parts:
            if len(hashtags(part.text)) > 30:
                found.append(Problem("Instagram allows at most 30 hashtags."))
            if part.text.count("@") > 20:
                found.append(Problem("Instagram allows at most 20 @ mentions."))
            for item in part.media:
                ending = item.source.lower().split("?")[0].rsplit(".", 1)[-1]
                if ending in ("png", "webp", "gif", "heic"):
                    found.append(
                        Problem(
                            f"Instagram accepts only JPEG images, and {item.name} is not one.",
                            "Convert it with: valid-social prepare FILE --for instagram",
                        )
                    )
        return found

    def _container(self, session: Session, ctx: PartContext, user: str) -> str:
        media = ctx.part.media
        if len(media) == 1:
            if is_video(media[0]):
                fields = {"media_type": "REELS", "video_url": media[0].source}
            else:
                fields = self._image(media[0])
            return self._create(session, user, {**fields, "caption": ctx.part.text})
        children = []
        for item in media:
            fields = (
                {"media_type": "VIDEO", "video_url": item.source}
                if is_video(item)
                else self._image(item)
            )
            child = self._create(session, user, {**fields, "is_carousel_item": "true"})
            self._wait(session, child)
            children.append(child)
        return self._create(
            session,
            user,
            {"media_type": "CAROUSEL", "children": ",".join(children), "caption": ctx.part.text},
        )

    def _image(self, item: Media) -> dict[str, str]:
        fields = {"image_url": item.source}
        if item.alt:
            fields["alt_text"] = item.alt
        return fields

    def _already_published(self, session: Session, user: str, container: str) -> dict[str, str]:
        # Instagram confirms it is live but not which post it became.
        return {"id": "", "url": ""}

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        data = session.http.json(
            "GET",
            f"{INSTAGRAM}/{post['id']}",
            headers=bearer(session),
            params={"fields": "like_count,comments_count"},
        )
        return {"likes": data.get("like_count", 0), "replies": data.get("comments_count", 0)}

    def compose_url(self, account: Account, text: str) -> str:
        return "https://www.instagram.com/"
