"""Each adapter against a simulation of its platform's documented API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from conftest import make_video

from valid_social_cli import checks
from valid_social_cli.engine import Publisher
from valid_social_cli.errors import AuthProblem
from valid_social_cli.http import Http
from valid_social_cli.models import Media, Options, Part, Post
from valid_social_cli.platforms import get_adapter
from valid_social_cli.platforms.base import Setup

LATER = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()
SOON = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()


@pytest.fixture
def send(store):
    """Publish through the real checks and engine."""

    def run(account, *parts, options=None, retry=None):
        if retry is None:
            made = [p if isinstance(p, Part) else Part(p) for p in parts]
            rendered = checks.render(Post(tuple(made), options=options or Options()), account)
            assert not rendered.blocked, rendered.problems
            mark = checks.fingerprint(rendered.parts, options or Options())
            kept = checks.keep_media(rendered.parts)
            post_id = store.add_post(
                [(account, kept, mark)], options or Options(), draft=False, due_at=None, again=False
            )
            retry = store.post(post_id)[0]
        with Publisher(store) as publisher:
            return publisher.publish(retry)

    return run


# Bluesky


@pytest.fixture
def bluesky(connect, web):
    account = connect("bluesky", secrets={"app_password": "app-pass"}, remote_id="did:plc:me")
    web.on(
        "POST",
        r"https://bsky\.social/xrpc/com\.atproto\.server\.createSession",
        {
            "accessJwt": "jwt-token",
            "did": "did:plc:me",
            "handle": "me.test",
            "didDoc": {"service": [{"id": "#atproto_pds", "serviceEndpoint": "https://pds.test"}]},
        },
    )
    records = {}

    def create(call):
        body = call.json
        assert body["collection"] == "app.bsky.feed.post"
        assert call.headers["authorization"] == "Bearer jwt-token"
        uri = f"at://did:plc:me/app.bsky.feed.post/{body['rkey']}"
        records[body["rkey"]] = body["record"]
        return {"uri": uri, "cid": f"cid-{len(records)}"}

    def get(call):
        rkey = call.query["rkey"]
        if rkey not in records:
            return 400, {"error": "RecordNotFound", "message": "no"}
        return {"uri": f"at://did:plc:me/app.bsky.feed.post/{rkey}", "cid": "cid-found"}

    web.on("POST", r"https://pds\.test/xrpc/com\.atproto\.repo\.createRecord", create)
    web.on("GET", r"https://pds\.test/xrpc/com\.atproto\.repo\.getRecord", get)
    return SimpleNamespace(account=account, records=records, create=create)


CREATE = r"https://pds\.test/xrpc/com\.atproto\.repo\.createRecord"


def test_bluesky_thread_with_links_and_tags(bluesky, send, web):
    web.on(
        "GET",
        r"https://pds\.test/xrpc/com\.atproto\.identity\.resolveHandle",
        {"did": "did:plc:friend"},
    )
    result = send(bluesky.account, "Héy #tag https://a.test/x. @friend.test", "Second", "Third")
    assert result.status == "published", result.error
    assert result.url.startswith("https://bsky.app/profile/me.test/post/")
    first, second, third = bluesky.records.values()
    found = {f["features"][0]["$type"].split("#")[1]: f["index"] for f in first["facets"]}
    data = first["text"].encode()
    shown = {k: data[i["byteStart"] : i["byteEnd"]].decode() for k, i in found.items()}
    assert shown == {"tag": "#tag", "link": "https://a.test/x", "mention": "@friend.test"}
    assert second["reply"]["root"] == second["reply"]["parent"]
    assert third["reply"]["root"] == second["reply"]["root"]
    assert third["reply"]["parent"]["cid"] == "cid-2"


def test_bluesky_images_with_alt_text(bluesky, send, web, picture):
    web.on(
        "POST",
        r"https://pds\.test/xrpc/com\.atproto\.repo\.uploadBlob",
        {"blob": {"$type": "blob", "ref": {"$link": "x"}}},
    )
    media = tuple(
        Media(str(picture(f"{i}.jpg", color=(i * 9, 0, 0))), f"Alt {i}") for i in range(5)
    )
    result = send(bluesky.account, Part("Pictures", media[:2]))
    assert result.status == "published", result.error
    (record,) = bluesky.records.values()
    assert record["embed"]["$type"] == "app.bsky.embed.images"
    assert record["embed"]["images"][1]["alt"] == "Alt 1"
    assert record["embed"]["images"][0]["aspectRatio"] == {"width": 800, "height": 600}
    send(bluesky.account, Part("More", media))
    assert list(bluesky.records.values())[1]["embed"]["$type"] == "app.bsky.embed.gallery"


def test_bluesky_video(bluesky, send, web, tmp_path):
    web.on(
        "GET",
        r"https://pds\.test/xrpc/com\.atproto\.server\.getServiceAuth",
        {"token": "video-jwt"},
    )
    web.on(
        "POST",
        r"https://video\.bsky\.app/xrpc/app\.bsky\.video\.uploadVideo",
        {"jobId": "j1", "state": "JOB_STATE_CREATED"},
    )
    web.on(
        "GET",
        r"https://video\.bsky\.app/xrpc/app\.bsky\.video\.getJobStatus",
        {"jobStatus": {"jobId": "j1", "state": "JOB_STATE_ENCODING", "progress": 40}},
        {"jobStatus": {"jobId": "j1", "state": "JOB_STATE_COMPLETED", "blob": {"ref": "v"}}},
    )
    clip = make_video(tmp_path / "clip.mp4")
    result = send(bluesky.account, Part("Clip", (Media(str(clip), "A clip"),)))
    assert result.status == "published", result.error
    upload = web.sent("POST", r".*uploadVideo")[0]
    assert upload.body == clip.read_bytes()
    assert upload.headers["authorization"] == "Bearer video-jwt"
    (record,) = bluesky.records.values()
    assert record["embed"]["video"] == {"ref": "v"}
    assert record["embed"]["aspectRatio"] == {"width": 1280, "height": 720}


def test_bluesky_lost_reply_is_found_not_posted_twice(bluesky, send, web):
    def lost(call):
        bluesky.create(call)
        raise httpx.ReadTimeout("lost")

    web.on("POST", CREATE, lost)
    assert send(bluesky.account, "Once").status == "published"
    assert len(bluesky.records) == 1
    assert len(web.sent("POST", CREATE)) == 1


def test_bluesky_unclear_post_can_be_retried_safely(bluesky, send, web):
    def lost(call):
        bluesky.create(call)
        raise httpx.ReadTimeout("lost")

    web.on("POST", CREATE, lost)
    web.on("GET", r"https://pds\.test/xrpc/com\.atproto\.repo\.getRecord", 503)
    result = send(bluesky.account, "Once")
    assert result.status == "uncertain"
    web.routes.pop(0)
    again = send(bluesky.account, retry=result)
    assert again.status == "published"
    assert len(bluesky.records) == 1


# Mastodon

STATUSES = r"https://m\.test/api/v1/statuses"


def test_mastodon_thread_with_media(mastodon, send, web, picture):
    web.on("POST", r"https://m\.test/api/v2/media", (202, {"id": "77"}))
    web.on("GET", r"https://m\.test/api/v1/media/77", (206, {"id": "77"}), {"id": "77"})
    options = Options(privacy="unlisted", language="en")
    part = Part("One", (Media(str(picture()), "A teal box"),))
    result = send(mastodon, part, "Two", options=options)
    assert result.status == "published", result.error
    assert [d["url"] for d in result.done] == ["https://m.test/@me/1", "https://m.test/@me/2"]
    first, second = web.sent("POST", STATUSES)
    assert first.json == {
        "status": "One",
        "visibility": "unlisted",
        "media_ids": ["77"],
        "language": "en",
    }
    assert second.json["in_reply_to_id"] == "1"
    assert first.headers["idempotency-key"] != second.headers["idempotency-key"]
    assert b"A teal box" in web.sent("POST", r".*/media")[0].body


def test_mastodon_repeats_the_same_key(mastodon, send, web):
    web.on("POST", STATUSES, httpx.ReadTimeout("x"), {"id": "5", "url": "https://m.test/5"})
    assert send(mastodon, "Hi").url == "https://m.test/5"
    first, second = web.sent("POST", STATUSES)
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]


def test_mastodon_stays_unclear_when_a_later_check_is_refused(mastodon, send, web):
    web.on("POST", STATUSES, httpx.ReadTimeout("x"), (429, {}, {"Retry-After": "900"}))
    result = send(mastodon, "Hi")
    assert result.status == "uncertain"


def test_mastodon_uses_the_servers_own_limits(connect):
    account = connect("mastodon", server="https://m.test", limits={"text": 5000, "images": 9})
    limits = get_adapter("mastodon").limits_for(account)
    assert (limits.text, limits.images) == (5000, 9)


# X


@pytest.fixture
def x(connect, web):
    secrets = {"access_token": "x-access", "refresh_token": "x-refresh", "expires_at": LATER}
    web.on("POST", r"https://api\.x\.com/2/tweets", (201, {"data": {"id": "42", "text": "t"}}))
    return connect("x", secrets=secrets, client_id="client")


def test_x_post_and_reply(x, send, web):
    result = send(x, "One", "Two")
    assert result.url == "https://x.com/x/status/42"
    first, second = web.sent("POST", r".*/tweets")
    assert first.json == {"text": "One"}
    assert second.json["reply"] == {"in_reply_to_tweet_id": "42"}


def test_x_unclear_post_is_never_repeated(x, send, web):
    web.on("POST", r"https://api\.x\.com/2/tweets", httpx.ReadTimeout("x"))
    result = send(x, "One")
    assert result.status == "uncertain"
    assert "resolve" in result.hint
    assert send(x, retry=result).status == "uncertain"
    assert len(web.sent("POST", r".*/tweets")) == 1


def test_x_login_is_refreshed_and_replaced(x, send, web, keychain):
    keychain.saved["valid-social", "x:expires_at"] = SOON
    web.on(
        "POST",
        r"https://api\.x\.com/2/oauth2/token",
        {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 7200},
    )
    assert send(x, "One").status == "published"
    assert web.sent("POST", r".*/tweets")[0].headers["authorization"] == "Bearer new-access"
    assert keychain.saved["valid-social", "x:refresh_token"] == "new-refresh"


def test_x_expired_login_says_what_to_do(x, send, web, keychain):
    keychain.saved["valid-social", "x:expires_at"] = SOON
    web.on("POST", r"https://api\.x\.com/2/oauth2/token", (400, {"error": "invalid_request"}))
    result = send(x, "One")
    assert result.status == "failed"
    assert result.hint == "Connect it again: valid-social account add --name x"


def test_x_image_and_video(x, send, web, picture, tmp_path):
    upload = r"https://api\.x\.com/2/media/upload"
    web.on("POST", upload, {"data": {"id": "9"}})
    web.on("POST", r"https://api\.x\.com/2/media/metadata", {"data": {}})
    assert send(x, Part("Pic", (Media(str(picture()), "Alt"),))).status == "published"
    assert web.sent("POST", r".*/metadata")[0].json["metadata"]["alt_text"]["text"] == "Alt"
    assert web.sent("POST", r".*/tweets")[0].json["media"] == {"media_ids": ["9"]}

    web.on("POST", upload + "/initialize", {"data": {"id": "10"}})
    web.on("POST", upload + "/10/append", {"data": {}})
    web.on("POST", upload + "/10/finalize", {"data": {"processing_info": {"state": "pending"}}})
    web.on("GET", upload, {"data": {"processing_info": {"state": "succeeded"}}})
    clip = make_video(tmp_path / "clip.mp4")
    assert send(x, Part("Clip", (Media(str(clip)),))).status == "published"
    assert web.sent("POST", r".*/initialize")[0].json["total_bytes"] == clip.stat().st_size


def test_x_price_is_shown(x):
    plain = checks.render(Post((Part("Hi"),)), x).problems[0].message
    linked = checks.render(Post((Part("Hi https://a.test"),)), x).problems[0].message
    assert "$0.015" in plain
    assert "$0.200" in linked


# LinkedIn


@pytest.fixture
def linkedin(connect, web):
    web.on(
        "POST",
        r"https://api\.linkedin\.com/rest/posts",
        (201, {}, {"x-restli-id": "urn:li:share:7"}),
    )
    secrets = {"access_token": "li-token", "expires_at": LATER}
    return connect("linkedin", secrets=secrets, remote_id="abc")


def test_linkedin_joins_parts_and_escapes(linkedin, send, web):
    result = send(linkedin, "One (1)", "Two")
    assert result.url == "https://www.linkedin.com/feed/update/urn:li:share:7/"
    (call,) = web.sent("POST", r".*/posts")
    assert call.json["commentary"] == "One \\(1\\)\n\nTwo"
    assert call.json["author"] == "urn:li:person:abc"
    assert call.headers["linkedin-version"]


def test_linkedin_images_and_video(linkedin, send, web, picture, tmp_path):
    web.on(
        "POST",
        r"https://api\.linkedin\.com/rest/images",
        {"value": {"uploadUrl": "https://www.linkedin.com/up/1", "image": "urn:li:image:1"}},
    )
    web.on("PUT", r"https://www\.linkedin\.com/up/.*", (201, {}, {"etag": "tag"}))
    pictures = (Media(str(picture("a.jpg")), "A"), Media(str(picture("b.jpg", color="red")), "B"))
    assert send(linkedin, Part("Pics", pictures)).status == "published"
    images = web.sent("POST", r".*/posts")[0].json["content"]["multiImage"]["images"]
    assert [i["altText"] for i in images] == ["A", "B"]

    clip = make_video(tmp_path / "clip.mp4", seconds=10)
    clip.write_bytes(clip.read_bytes() + b"x" * 80_000)
    size = clip.stat().st_size
    web.on(
        "POST",
        r"https://api\.linkedin\.com/rest/videos",
        {
            "value": {
                "video": "urn:li:video:1",
                "uploadToken": "",
                "uploadInstructions": [
                    {"uploadUrl": "https://www.linkedin.com/up/2", "firstByte": 0, "lastByte": 49},
                    {
                        "uploadUrl": "https://www.linkedin.com/up/3",
                        "firstByte": 50,
                        "lastByte": size - 1,
                    },
                ],
            }
        },
        {},
    )
    assert send(linkedin, Part("Clip", (Media(str(clip)),))).status == "published"
    sent = web.sent("PUT", r".*/up/[23]")
    assert b"".join(c.body for c in sent) == clip.read_bytes()
    final = web.sent("POST", r".*/videos")[1]
    assert final.json["finalizeUploadRequest"]["uploadedPartIds"] == ["tag", "tag"]


def test_linkedin_never_sends_a_login_to_another_site(linkedin, send, web, picture):
    web.on(
        "POST",
        r"https://api\.linkedin\.com/rest/images",
        {"value": {"uploadUrl": "https://linkedin.com.evil.test/x", "image": "i"}},
    )
    assert send(linkedin, Part("Pic", (Media(str(picture())),))).status == "failed"
    assert not web.sent("PUT", ".*")


# Facebook Pages


@pytest.fixture
def facebook(connect, web):
    web.on("POST", r"https://graph\.facebook\.com/v27\.0/99/feed", {"id": "99_1"})
    return connect("facebook", secrets={"access_token": "page-token"}, remote_id="99")


def test_facebook_link_and_photos(facebook, send, web, picture):
    assert send(facebook, "Read https://a.test/x").url == "https://www.facebook.com/99_1"
    assert web.sent("POST", r".*/feed")[0].form["link"] == "https://a.test/x"
    web.on("POST", r"https://graph\.facebook\.com/v27\.0/99/photos", {"id": "p1"})
    send(facebook, Part("Pic", (Media(str(picture()), "Alt"),)))
    form = web.sent("POST", r".*/feed")[1].form
    assert json.loads(form["attached_media[0]"]) == {"media_fbid": "p1"}
    upload = web.sent("POST", r".*/photos")[0]
    assert b'name="published"\r\n\r\nfalse' in upload.body


def test_facebook_video(facebook, send, web, tmp_path):
    web.on("POST", r"https://graph-video\.facebook\.com/v27\.0/99/videos", {"id": "v1"})
    clip = make_video(tmp_path / "clip.mp4")
    result = send(facebook, Part("Clip", (Media(str(clip)),)))
    assert result.url == "https://www.facebook.com/99/videos/v1"


# Threads and Instagram


@pytest.fixture
def threads(connect, web):
    secrets = {"access_token": "th-token", "expires_at": LATER}
    web.on("POST", r"https://graph\.threads\.com/v1\.0/8/threads", {"id": "c1"})
    web.on("GET", r"https://graph\.threads\.com/v1\.0/c1", {"status": "FINISHED"})
    web.on("POST", r"https://graph\.threads\.com/v1\.0/8/threads_publish", {"id": "p1"})
    web.on("GET", r"https://graph\.threads\.com/v1\.0/p1", {"permalink": "https://threads/p1"})
    return connect("threads", secrets=secrets, remote_id="8")


PUBLISH = r"https://graph\.threads\.com/v1\.0/8/threads_publish"


def test_threads_carousel_and_reply(threads, send, web):
    media = (Media("https://cdn.test/a.jpg", "A"), Media("https://cdn.test/b.mp4", "B"))
    result = send(threads, Part("One", media), "Two")
    assert result.status == "published", result.error
    assert result.url == "https://threads/p1"
    image, video, carousel, reply = (c.form for c in web.sent("POST", r".*/8/threads"))
    assert image["media_type"] == "IMAGE"
    assert image["alt_text"] == "A"
    assert video["video_url"] == "https://cdn.test/b.mp4"
    assert carousel["children"] == "c1,c1"
    assert reply["reply_to_id"] == "p1"


def test_threads_lost_reply_returns_the_existing_post(threads, send, web):
    web.on("POST", PUBLISH, httpx.ReadTimeout("lost"), {"id": "p1"})
    status = r"https://graph\.threads\.com/v1\.0/c1"
    web.on("GET", status, {"status": "FINISHED"}, {"status": "FINISHED"}, {"status": "PUBLISHED"})
    result = send(threads, "One")
    assert result.status == "published"
    assert result.url == "https://threads/p1"


def test_threads_processing_error_is_explained(threads, send, web):
    web.on(
        "GET",
        r"https://graph\.threads\.com/v1\.0/c1",
        {"status": "ERROR", "error_message": "FAILED_DOWNLOADING_VIDEO"},
    )
    result = send(threads, "One")
    assert result.status == "failed"
    assert "FAILED_DOWNLOADING_VIDEO" in result.error
    assert not web.sent("POST", PUBLISH)


def test_threads_token_is_renewed_but_a_failed_renewal_does_not_block(threads, send, web, keychain):
    keychain.saved["valid-social", "threads:expires_at"] = (
        datetime.now(timezone.utc) + timedelta(days=20)
    ).isoformat()
    renew = r"https://graph\.threads\.com/refresh_access_token"
    web.on("GET", renew, 500)
    assert send(threads, "One").status == "published"
    web.on("GET", renew, {"access_token": "renewed-token", "expires_in": 5184000})
    assert send(threads, "Two").status == "published"
    assert keychain.saved["valid-social", "threads:access_token"] == "renewed-token"


def test_local_files_are_refused_with_a_way_forward(threads, picture):
    shown = checks.render(Post((Part("x", (Media(str(picture()), "a"),)),)), threads)
    assert shown.blocked
    assert "public https address" in shown.problems[0].message


@pytest.fixture
def instagram(connect, web):
    base = r"https://graph\.instagram\.com/v27\.0"
    web.on("POST", base + "/5/media", {"id": "c1"})
    web.on("GET", base + "/c1", {"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"})
    web.on("POST", base + "/5/media_publish", {"id": "m1"})
    web.on("GET", base + "/m1", {"permalink": "https://instagram/p/m1"})
    secrets = {"access_token": "ig-token", "expires_at": LATER}
    return connect("instagram", secrets=secrets, remote_id="5")


def test_instagram_photo_and_reel(instagram, send, web):
    result = send(instagram, Part("Hi", (Media("https://cdn.test/a.jpg", "Alt"),)))
    assert result.url == "https://instagram/p/m1", result.error
    send(instagram, Part("Reel", (Media("https://cdn.test/a.mp4"),)))
    photo, reel = (c.form for c in web.sent("POST", r".*/5/media"))
    assert photo == {"image_url": "https://cdn.test/a.jpg", "alt_text": "Alt", "caption": "Hi"}
    assert reel["media_type"] == "REELS"


def test_instagram_rules(instagram):
    def problems(text, source="https://cdn.test/a.jpg"):
        shown = checks.render(Post((Part(text, (Media(source, "a"),)),)), instagram)
        return [p.message for p in shown.problems if p.blocking]

    assert not problems("ok")
    assert "30 hashtags" in problems(" ".join(f"#t{i}x" for i in range(31)))[0]
    assert "only JPEG" in problems("ok", "https://cdn.test/a.png")[0]
    assert checks.render(Post((Part("no media"),)), instagram).blocked


# YouTube

UPLOAD = r"https://www\.googleapis\.com/upload/youtube/v3/videos"
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos/session1"


@pytest.fixture
def youtube(connect, web):
    secrets = {
        "access_token": "yt-access",
        "refresh_token": "yt-refresh",
        "client_secret": "yt-client",
        "expires_at": LATER,
    }
    web.on("POST", UPLOAD, (200, {}, {"Location": SESSION}))
    web.on("PUT", SESSION, (201, {"id": "vid"}))
    return connect("youtube", secrets=secrets, client_id="c")


@pytest.fixture
def clip(tmp_path):
    path = make_video(tmp_path / "clip.mp4")
    return path, Part("About it", (Media(str(path)),))


TITLE = Options(title="My clip", privacy="unlisted", tags=("a", "b"))


def test_youtube_upload(youtube, send, web, clip):
    path, part = clip
    result = send(youtube, part, options=TITLE)
    assert result.url == "https://youtu.be/vid", result.error
    begun = web.sent("POST", UPLOAD)[0].json
    assert begun["snippet"] == {"title": "My clip", "description": "About it", "tags": ["a", "b"]}
    assert begun["status"] == {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False}
    assert web.sent("PUT", SESSION)[0].body == path.read_bytes()


def test_youtube_continues_a_broken_upload(youtube, send, web, clip):
    path, part = clip
    web.on(
        "PUT",
        SESSION,
        httpx.WriteError("cut"),
        (308, {}, {"Range": "bytes=0-999"}),
        (201, {"id": "vid"}),
    )
    assert send(youtube, part, options=TITLE).url == "https://youtu.be/vid"
    last = web.sent("PUT", SESSION)[-1]
    size = path.stat().st_size
    assert last.headers["content-range"] == f"bytes 1000-{size - 1}/{size}"
    assert last.body == path.read_bytes()[1000:]
    assert len(web.sent("POST", UPLOAD)) == 1


def test_youtube_forgotten_upload_is_not_started_again(youtube, send, web, clip):
    _, part = clip
    web.on("PUT", SESSION, httpx.ReadTimeout("lost"), 503)
    result = send(youtube, part, options=TITLE)
    assert result.status == "uncertain"
    web.on("PUT", SESSION, 404)
    assert send(youtube, retry=result).status == "uncertain"
    assert len(web.sent("POST", UPLOAD)) == 1


def test_youtube_rules(youtube, clip):
    _, part = clip
    messages = [p.message for p in checks.render(Post((part,)), youtube).problems if p.blocking]
    assert messages == ["YouTube needs a title."]


# Connecting


def setup_for(platform, answers, code="code"):
    asked = iter(answers)
    sent = {}

    def authorize(url, params):
        sent.update(params, url=url)
        return code

    label = get_adapter(platform).label
    setup = Setup(
        say=lambda text: None,
        ask=lambda question, default=None: next(asked),
        secret=lambda question: next(asked),
        authorize=authorize,
        http=Http(label),
    )
    return setup, sent


def test_connecting_mastodon(web):
    web.on("POST", r"https://m\.test/api/v1/apps", {"client_id": "i", "client_secret": "s"})
    web.on("POST", r"https://m\.test/oauth/token", {"access_token": "tok"})
    web.on(
        "GET",
        r"https://m\.test/api/v1/accounts/verify_credentials",
        {"id": "3", "username": "me"},
    )
    web.on(
        "GET",
        r"https://m\.test/api/v2/instance",
        {"configuration": {"statuses": {"max_characters": 1000}}},
    )
    setup, sent = setup_for("mastodon", ["@me@m.test"])
    identity, secrets = get_adapter("mastodon").connect(setup)
    assert identity.handle == "@me@m.test"
    assert identity.settings["limits"] == {"text": 1000}
    assert secrets == {"access_token": "tok"}
    assert sent["code_challenge_method"] == "S256"


def test_connecting_x(web):
    web.on(
        "POST",
        r"https://api\.x\.com/2/oauth2/token",
        {"access_token": "a", "refresh_token": "r", "expires_in": 7200},
    )
    web.on("GET", r"https://api\.x\.com/2/users/me", {"data": {"id": "1", "username": "me"}})
    setup, sent = setup_for("x", ["client"])
    identity, secrets = get_adapter("x").connect(setup)
    assert identity.settings == {"client_id": "client"}
    assert set(secrets) == set(get_adapter("x").secret_fields)
    assert "offline.access" in sent["scope"]


def test_connecting_linkedin_keeps_no_client_secret(web):
    web.on(
        "POST",
        r"https://www\.linkedin\.com/oauth/v2/accessToken",
        {"access_token": "a", "expires_in": 5184000},
    )
    web.on("GET", r"https://api\.linkedin\.com/v2/userinfo", {"sub": "abc", "name": "Me"})
    setup, _ = setup_for("linkedin", ["client", "client-secret"])
    identity, secrets = get_adapter("linkedin").connect(setup)
    assert identity.id == "abc"
    assert "client-secret" not in secrets.values()


def test_connecting_facebook_keeps_only_the_page_token(web):
    web.on(
        "GET",
        r"https://graph\.facebook\.com/v27\.0/oauth/access_token",
        {"access_token": "long-user"},
    )
    web.on(
        "GET",
        r"https://graph\.facebook\.com/v27\.0/me/accounts",
        {
            "data": [
                {"id": "1", "name": "One", "access_token": "p1"},
                {"id": "2", "name": "Two", "access_token": "p2"},
            ]
        },
    )
    setup, _ = setup_for("facebook", ["app", "app-secret", "short", "2"])
    identity, secrets = get_adapter("facebook").connect(setup)
    assert (identity.id, secrets) == ("2", {"access_token": "p2"})


@pytest.mark.parametrize(
    ("platform", "address", "reply"),
    [
        ("threads", r"https://graph\.threads\.com/v1\.0/me", {"id": "1", "username": "me"}),
        (
            "instagram",
            r"https://graph\.instagram\.com/v27\.0/me",
            {"user_id": "1", "username": "me"},
        ),
    ],
)
def test_connecting_with_a_token(web, platform, address, reply):
    web.on("GET", address, reply)
    setup, _ = setup_for(platform, ["tok"])
    identity, secrets = get_adapter(platform).connect(setup)
    assert (identity.id, identity.handle) == ("1", "@me")
    assert secrets["access_token"] == "tok"


def test_connecting_youtube(web):
    web.on(
        "POST",
        r"https://oauth2\.googleapis\.com/token",
        {"access_token": "a", "refresh_token": "r", "expires_in": 3600},
    )
    web.on(
        "GET",
        r"https://www\.googleapis\.com/youtube/v3/channels",
        {"items": [{"id": "ch", "snippet": {"title": "Me"}}]},
    )
    setup, sent = setup_for("youtube", ["client", "secret"])
    identity, secrets = get_adapter("youtube").connect(setup)
    assert identity.id == "ch"
    assert sent["access_type"] == "offline"
    assert set(secrets) == set(get_adapter("youtube").secret_fields)


def test_connecting_bluesky_with_a_wrong_password(web):
    web.on("POST", r"https://bsky\.social/.*createSession", (401, {"error": "AuthFactor"}))
    setup, _ = setup_for("bluesky", ["me.test", "wrong"])
    with pytest.raises(AuthProblem, match="did not accept"):
        get_adapter("bluesky").connect(setup)


def test_a_reply_in_an_unknown_shape_is_unclear_not_failed(x, send, web):
    web.on("POST", r"https://api\.x\.com/2/tweets", (201, {"surprise": True}))
    result = send(x, "One")
    assert result.status == "uncertain"


# Results


@pytest.mark.parametrize(
    ("platform", "address", "reply", "expected"),
    [
        (
            "x",
            r"https://api\.x\.com/2/tweets/1",
            {"data": {"public_metrics": {"like_count": 2, "impression_count": 50}}},
            {"likes": 2, "views": 50},
        ),
        (
            "facebook",
            r"https://graph\.facebook\.com/v27\.0/1",
            {"reactions": {"summary": {"total_count": 4}}},
            {"likes": 4, "replies": 0, "reposts": 0},
        ),
        (
            "instagram",
            r"https://graph\.instagram\.com/v27\.0/1",
            {"like_count": 5, "comments_count": 1},
            {"likes": 5, "replies": 1},
        ),
        (
            "youtube",
            r"https://www\.googleapis\.com/youtube/v3/videos",
            {"items": [{"statistics": {"viewCount": "9", "likeCount": "1"}}]},
            {"views": 9, "likes": 1, "replies": 0},
        ),
    ],
)
def test_results(connect, web, platform, address, reply, expected):
    from valid_social_cli.engine import open_session

    account = connect(platform, secrets={"access_token": "a" * 8, "expires_at": LATER})
    web.on("GET", address, reply)
    assert get_adapter(platform).stats(open_session(account), {"id": "1"}) == expected


def test_bluesky_results(bluesky, web):
    from valid_social_cli.engine import open_session

    web.on("GET", r"https://pds\.test/.*getPosts", {"posts": [{"likeCount": 3}]})
    adapter, session = get_adapter("bluesky"), open_session(bluesky.account)
    adapter.start(session)
    assert adapter.stats(session, {"id": "at://x"})["likes"] == 3
