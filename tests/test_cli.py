"""The commands, as a person or a script uses them."""

from __future__ import annotations

import io
import json
import re

import httpx
import pytest

from valid_social_cli import assisted, main
from valid_social_cli.ui import UI

STATUSES = r"https://m\.test/api/v1/statuses"


@pytest.fixture
def typed(monkeypatch):
    """Pretend to be a terminal where these answers are typed."""

    def prepare(*answers: str) -> None:
        waiting = iter(answers)
        monkeypatch.setattr(UI, "interactive", property(lambda self: not self.json))
        monkeypatch.setattr("builtins.input", lambda prompt="": next(waiting))
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(waiting))

    return prepare


def test_post_prints_the_link(cli, mastodon):
    result = cli("post", "Hello", "--yes")
    assert result.code == 0
    assert "https://m.test/@me/1" in result.out


def test_json_is_only_json(cli, mastodon):
    data = cli("post", "Hello [b] 🎉", "--yes", "--json").json
    assert data["ok"] is True
    assert data["text"] == "Hello [b] 🎉"
    assert data["deliveries"][0]["url"] == "https://m.test/@me/1"


def test_nothing_is_published_without_a_yes(cli, mastodon, web):
    result = cli("post", "Hello")
    assert result.code == 2
    assert "--yes" in result.err
    assert not web.calls


def test_dry_run_touches_nothing(cli, mastodon, web, store, picture, home):
    result = cli("post", "Hello", "--media", picture(), "--dry-run")
    assert result.code == 0
    assert "Nothing was published" in result.out
    assert not web.calls
    assert not store.deliveries()
    assert not (home / "media").exists()


def test_dry_run_reports_problems_and_repeats(cli, mastodon):
    assert cli("post", "a" * 501, "--dry-run").code == 2
    data = cli("post", "a" * 501, "--dry-run", "--json").json
    assert "limit is 500" in data["accounts"][0]["problems"][0]["message"]
    cli("post", "Hi", "--yes")
    assert cli("post", "Hi", "--dry-run", "--json").json["already_posted"] == ["mastodon"]


def test_duplicate_is_an_error_with_a_next_step(cli, mastodon):
    cli("post", "Hi", "--yes")
    error = cli("post", "Hi", "--yes", "--json").json["error"]
    assert error["code"] == "duplicate"
    assert "--again" in error["hint"]
    assert cli("post", "Hi", "--yes", "--again").code == 0


def test_a_version_for_each_platform(cli, mastodon, connect, web):
    web.on("POST", r"https://api\.linkedin\.com/rest/posts", (201, {}, {"x-restli-id": "urn:1"}))
    later = "2999-01-01T00:00:00+00:00"
    connect("linkedin", secrets={"access_token": "t" * 9, "expires_at": later})
    result = cli(
        "post", "Long", "--for", "mastodon=Short", "--to", "mastodon", "-t", "linkedin", "--yes"
    )
    assert result.code == 0, result.out
    assert web.sent("POST", STATUSES)[0].json["status"] == "Short"
    assert web.sent("POST", r".*/rest/posts")[0].json["commentary"] == "Long"


def test_partial_failure_then_retry(cli, mastodon, connect, web):
    web.on("POST", r"https://n\.test/api/v1/statuses", (422, {"error": "Too spicy"}))
    connect("mastodon", "second", secrets={"access_token": "other-tok"}, server="https://n.test")
    result = cli("post", "Hi", "--to", "mastodon", "--to", "second", "--yes")
    assert result.code == 3
    assert "Too spicy" in result.out
    assert "valid-social retry 1" in result.out
    web.on("POST", r"https://n\.test/api/v1/statuses", {"id": "9", "url": "https://n.test/9"})
    assert cli("retry", "1").code == 0
    assert len(web.sent("POST", STATUSES)) == 1
    assert cli("retry", "1").code == 2


def test_unclear_and_resolve(cli, connect, web):
    later = "2999-01-01T00:00:00+00:00"
    connect("x", secrets={"access_token": "t" * 9, "refresh_token": "r" * 9, "expires_at": later})
    web.on("POST", r"https://api\.x\.com/2/tweets", httpx.ReadTimeout("x"))
    result = cli("post", "Hi", "--yes")
    assert result.code == 4
    assert "may or may not be live" in result.out
    assert cli("retry", "1").code == 4
    assert cli("resolve", "1", "--not-published").code == 0
    web.on("POST", r"https://api\.x\.com/2/tweets", {"data": {"id": "1"}})
    assert cli("retry", "1").code == 0


def test_thread_from_text_and_split(cli, mastodon, web):
    assert cli("post", "One\n---\nTwo", "--yes").code == 0
    assert cli("post", "word " * 200, "--split", "--yes").code == 0
    assert len(web.sent("POST", STATUSES)) == 2 + 2


def test_text_from_a_pipe(cli, mastodon, web, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("From a pipe\n"))
    assert cli("post", "-", "--yes").code == 0
    assert web.calls[-1].json["status"] == "From a pipe"


def test_private_posts_are_never_published_publicly_by_surprise(cli, connect):
    connect("linkedin")
    result = cli("post", "Secret", "--privacy", "private", "--yes")
    assert result.code == 2
    assert "always public" in result.out


def test_draft_queue_reschedule_cancel(cli, mastodon, web):
    assert "draft 1" in cli("post", "Idea", "--draft").out
    assert "Idea" in cli("drafts").out
    assert cli("publish", "1", "--yes").code == 0
    queued = cli("post", "Soon", "--at", "+2h", "--yes")
    assert queued.code == 0
    assert "only while" in queued.out
    assert "Soon" in cli("queue").out
    assert cli("run").code == 0
    assert "Nothing is due" in cli("run").out
    assert cli("reschedule", "2", "--at", "+3d").code == 0
    assert cli("cancel", "2").code == 0
    assert cli("cancel", "2").code == 2
    assert "empty" in cli("queue").out
    assert len(web.sent("POST", STATUSES)) == 1


def test_run_publishes_what_is_due(cli, mastodon, store):
    cli("post", "Now-ish", "--at", "+1m", "--yes")
    store.db.execute("UPDATE posts SET due_at = '2000-01-01T00:00:00+00:00'")
    assert cli("run", "--json").json["deliveries"][0]["status"] == "missed"
    cli("post", "Again", "--at", "+1m", "--yes")
    from datetime import timedelta

    from valid_social_cli.store import now, stamp

    store.db.execute("UPDATE posts SET due_at = ?", (stamp(now() - timedelta(minutes=5)),))
    data = cli("run", "--json").json
    assert [d["status"] for d in data["deliveries"]] == ["published"]


def test_history_and_show(cli, mastodon):
    cli("post", "Hello", "--yes")
    assert "https://m.test/@me/1" in cli("history").out
    assert cli("history", "--json").json["posts"][0]["id"] == 1
    assert "| Hello" in cli("show", "1").out
    assert cli("show", "99").code == 2


def test_stats(cli, mastodon, web):
    cli("post", "Hello", "--yes")
    web.on("GET", r"https://m\.test/api/v1/statuses/1", {"favourites_count": 3})
    assert cli("stats", "1", "--json").json["results"][0]["stats"]["likes"] == 3


def test_markdown_file(cli, mastodon, web, tmp_path, picture):
    picture("cat.jpg")
    web.on("POST", r"https://m\.test/api/v2/media", {"id": "5"})
    (tmp_path / "post.md").write_text(
        "---\nto: mastodon\nversions:\n  x: Short\n---\nFirst ![A cat](cat.jpg)\n\n---\n\nSecond\n",
        encoding="utf-8",
    )
    result = cli("post", "--file", tmp_path / "post.md", "--yes")
    assert result.code == 0, result.out + result.err
    first, second = web.sent("POST", STATUSES)
    assert first.json["status"] == "First"
    assert first.json["media_ids"] == ["5"]
    assert second.json["status"] == "Second"
    assert b"A cat" in web.sent("POST", r".*/media")[0].body


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("---\ntitle: a: b\n---\nx", "not valid YAML"),
        ("---\nwhen: now\n---\nx", "do not exist: when"),
        ("---\nat: 2027-01-05\n---\nx", "not a date and time"),
        ("---\nat: 2001-01-05 10:00\n---\nx", "in the past"),
        ("---\nprivacy: secret\n---\nx", "not a privacy setting"),
    ],
)
def test_markdown_mistakes_are_explained(cli, mastodon, tmp_path, content, message):
    (tmp_path / "p.md").write_text(content)
    result = cli("post", "-f", tmp_path / "p.md", "--yes")
    assert result.code == 2
    assert message in result.err


def test_import_csv(cli, mastodon, tmp_path, store):
    path = tmp_path / "posts.csv"
    path.write_text('text,to,at\n"Hello, world",mastodon,+2h\nIdea,mastodon,\n')
    assert cli("import", path, "--dry-run").code == 0
    assert not store.deliveries()
    assert cli("import", path).code == 2
    data = cli("import", path, "--yes", "--json").json
    assert [p["result"] for p in data["posts"]] == ["queued", "draft"]
    data = cli("import", path, "--yes", "--json").json
    assert [p["result"] for p in data["posts"]] == ["already_there"] * 2


def test_import_is_all_or_nothing(cli, mastodon, tmp_path, store):
    path = tmp_path / "posts.csv"
    path.write_text(f"text,to\nGood,mastodon\n{'a' * 600},mastodon\n")
    result = cli("import", path)
    assert result.code == 2
    assert "row 2" in result.out
    assert not store.deliveries()
    assert cli("import", path, "--skip-invalid").code == 3
    assert len(store.deliveries()) == 1


def test_import_folder(cli, mastodon, tmp_path):
    folder = tmp_path / "posts"
    folder.mkdir()
    (folder / "a.md").write_text("A")
    (folder / "b.md").write_text("B")
    (folder / "notes.txt").write_text("ignored")
    assert len(cli("import", folder, "--json").json["posts"]) == 2


def test_profiles_and_choosing_accounts(cli, mastodon, connect):
    connect("mastodon", "second", server="https://n.test")
    assert "Say where" in cli("post", "x", "--dry-run").err
    assert cli("profile", "set", "default", "mastodon", "second").code == 0
    data = cli("post", "x", "--dry-run", "--json").json
    assert [a["account"] for a in data["accounts"]] == ["mastodon", "second"]
    assert cli("profile", "set", "x", "second").code == 2
    assert cli("profile", "remove", "default").code == 0
    assert "No X account" in cli("post", "x", "-p", "X").err


def test_connecting_checking_and_removing(cli, typed, web, keychain):
    web.on(
        "POST",
        r"https://bsky\.social/.*createSession",
        {"accessJwt": "j" * 9, "did": "did:plc:me", "handle": "me.test"},
    )
    typed("me.test", "my-app-password")
    result = cli("account", "add", "bluesky", "--name", "work")
    assert result.code == 0, result.err
    assert "my-app-password" not in result.out + result.err
    assert keychain.saved == {("valid-social", "work:app_password"): "my-app-password"}
    assert cli("account", "check").code == 0
    assert "work" in cli("account", "list").out
    assert cli("account", "remove", "work", "--yes").code == 0
    assert keychain.saved == {}


def test_secrets_are_never_in_the_data_folder(cli, mastodon, home):
    cli("post", "Hello", "--yes")
    for path in home.rglob("*"):
        if path.is_file():
            assert b"masto-secret" not in path.read_bytes()


def test_connecting_needs_a_terminal(cli):
    result = cli("account", "add", "bluesky")
    assert result.code == 2
    assert "needs a terminal" in result.err


def test_accounts_from_the_environment(cli, web, monkeypatch):
    value = {"platform": "mastodon", "server": "https://m.test", "access_token": "env-secret-1"}
    monkeypatch.setenv("VALID_SOCIAL_ACCOUNT_CI_BOT", json.dumps(value))
    web.on("POST", STATUSES, (403, {"error": "bad env-secret-1"}))
    result = cli("post", "Hi", "--to", "ci-bot", "--yes")
    assert result.code == 1
    assert "env-secret-1" not in result.out + result.err
    assert web.calls[-1].headers["authorization"] == "Bearer env-secret-1"
    monkeypatch.setenv("VALID_SOCIAL_ACCOUNT_CI_BOT", "env-secret-1")
    assert "env-secret-1" not in cli("post", "Hi").err


def test_plain_file_keychains_are_refused(cli):
    import keyring
    from keyring.backends import null

    keyring.set_keyring(null.Keyring())
    assert cli("doctor").code == 1


def test_interactive_post(cli, mastodon, typed, web):
    typed("Hello", "there", "END", "", "y")
    assert cli("post").code == 0
    assert web.calls[-1].json["status"] == "Hello\nthere"
    typed("n")
    result = cli("post", "Other")
    assert result.code == 130
    assert len(web.calls) == 1


def test_assisted_post(cli, typed, monkeypatch, picture, home):
    opened = []
    monkeypatch.setattr(assisted.webbrowser, "open", opened.append)
    monkeypatch.setattr(assisted, "copy_text", lambda text: False)
    assert cli("account", "add", "tiktok").code == 0
    typed("y", "n")
    result = cli("post", "Look", "--media", picture())
    assert result.code == 0, result.out
    assert opened == ["https://www.tiktok.com/upload"]
    folder = re.search(r"Files to add: (.+)", result.out)[1]
    assert str(home) in folder
    assert "Needs you" in cli("queue").out
    typed("y", "y", "https://www.tiktok.com/@me/video/1")
    assert cli("publish", "1").code == 0
    assert "video/1" in cli("history").out


def test_assisted_without_a_person_waits(cli):
    cli("account", "add", "instagram", "--assisted", "--name", "me")
    result = cli("post", "x", "--to", "me", "--yes")
    assert result.code == 2
    assert "needs an image or video" in result.out


def test_prepare_for_instagram(cli, picture, tmp_path):
    result = cli("prepare", picture("a.png", size=(3000, 1000)), "--for", "instagram", "--json")
    made = result.json["file"]
    assert made.endswith(".jpg")


def test_text_cannot_control_the_terminal(cli, mastodon):
    result = cli("post", "a\x1b[2Jb", "--dry-run")
    assert "\x1b" not in result.out


def test_works_where_symbols_cannot_be_shown(mastodon, monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr("sys.stdout", out)
    assert main.run_command(["post", "Hé 🎉", "--yes"]) == 0
    out.flush()
    assert b"OK mastodon: Published" in out.buffer.getvalue()


def test_usage_errors(cli):
    assert cli("post", "--nope").code == 2
    assert cli("nope").code == 2
    assert cli("show", "abc", "--json").json["ok"] is False
    assert cli("--version").out.startswith("valid-social ")


def test_importing_again_after_the_time_has_passed(cli, mastodon, tmp_path, monkeypatch):
    path = tmp_path / "posts.csv"
    path.write_text("text,at\nHello,+2h\n")
    assert cli("import", path, "--yes").code == 0
    path.write_text("text,at\nHello,2001-01-01 09:00\n")
    data = cli("import", path, "--yes", "--json").json
    assert data["posts"][0]["result"] == "already_there"


def test_accounts_not_reached_before_ctrl_c_can_be_finished(cli, mastodon, connect, web):
    def stop(call):
        raise KeyboardInterrupt

    web.on("POST", r"https://a\.test/api/v1/statuses", stop)
    connect("mastodon", "a", secrets={"access_token": "other-tok"}, server="https://a.test")
    assert cli("post", "Hi", "--to", "a", "--to", "mastodon", "--yes").code == 130
    listed = cli("queue").out
    assert "Unclear" in listed
    assert "valid-social publish 1" in listed
    assert cli("publish", "1", "--yes").code == 0
    assert len(web.sent("POST", STATUSES)) == 1
