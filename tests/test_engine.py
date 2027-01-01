"""Duplicates, crashes, retries and the queue."""

from __future__ import annotations

import threading
from datetime import timedelta

import httpx
import pytest

from valid_social_cli import checks, engine
from valid_social_cli.engine import Publisher
from valid_social_cli.errors import Duplicate
from valid_social_cli.models import Options, Part
from valid_social_cli.store import Store, now

STATUSES = r"https://m\.test/api/v1/statuses"


@pytest.fixture
def add(store):
    def run(account, *texts, due=None, again=False, draft=False):
        parts = tuple(Part(t) for t in texts)
        mark = checks.fingerprint(parts, Options())
        return store.add_post(
            [(account, parts, mark)], Options(), draft=draft, due_at=due, again=again
        )

    return run


def publish(store, post_id, **options):
    with Publisher(store) as publisher:
        return publisher.publish(store.post(post_id)[0], **options)


def test_the_same_content_is_refused(mastodon, store, add, web):
    publish(store, add(mastodon, "Hi"))
    with pytest.raises(Duplicate, match="already published"):
        add(mastodon, "Hi")
    add(mastodon, "Hi", again=True)
    add(mastodon, "Something else")


def test_renaming_or_reconnecting_an_account_does_not_reset_duplicates(
    connect, mastodon, store, add
):
    publish(store, add(mastodon, "Hi"))
    renamed = connect("mastodon", "other", remote_id=mastodon.remote_id, server="https://m.test")
    with pytest.raises(Duplicate):
        add(renamed, "Hi")


def test_two_processes_publish_it_once(mastodon, store, add, web):
    post_id = add(mastodon, "Hi")
    start = threading.Barrier(4)

    def work():
        own = Store()
        delivery = own.post(post_id)[0]
        with Publisher(own) as publisher:
            start.wait()
            publisher.publish(delivery)
        own.close()

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(web.sent("POST", STATUSES)) == 1


def test_a_failed_thread_continues_where_it_stopped(mastodon, store, add, web):
    web.on(
        "POST", STATUSES, {"id": "1", "url": "u1"}, (422, {"error": "no"}), {"id": "2", "url": "u2"}
    )
    post_id = add(mastodon, "One", "Two")
    first = publish(store, post_id)
    assert (first.status, len(first.done)) == ("failed", 1)
    with pytest.raises(Duplicate, match="partly published"):
        add(mastodon, "One", "Two")
    second = publish(store, post_id)
    assert second.status == "published"
    assert [c.json["status"] for c in web.sent("POST", STATUSES)] == ["One", "Two", "Two"]


def crash(store, post_id, checkpoint):
    """Leave things as a killed process would."""
    delivery = store.post(post_id)[0]
    assert store.claim(delivery, "dead-process")
    store.update(delivery.id, checkpoint=checkpoint)


def test_a_crash_before_publishing_can_be_retried(mastodon, store, add, web):
    post_id = add(mastodon, "Hi")
    crash(store, post_id, {})
    with Publisher(store) as publisher:
        publisher.recover()
    assert store.post(post_id)[0].status == "failed"
    assert publish(store, post_id).status == "published"


def test_a_crash_while_publishing_is_unclear(connect, store, add, web):
    x = connect("x")
    post_id = add(x, "Hi")
    crash(store, post_id, {"committing": now().isoformat()})
    with Publisher(store) as publisher:
        publisher.recover()
    assert store.post(post_id)[0].status == "uncertain"
    assert publish(store, post_id).status == "uncertain"
    assert not web.calls


def test_a_running_process_is_not_mistaken_for_a_crash(mastodon, store, add):
    post_id = add(mastodon, "Hi")
    with Publisher(store) as working:
        store.claim(store.post(post_id)[0], working.owner)
        with Publisher(store) as other:
            other.recover()
        assert store.post(post_id)[0].status == "sending"


def test_stopping_with_ctrl_c(mastodon, store, add, web):
    web.on("POST", STATUSES, KeyboardInterrupt())
    web.on("POST", STATUSES, lambda call: (_ for _ in ()).throw(KeyboardInterrupt))
    post_id = add(mastodon, "Hi")
    with pytest.raises(KeyboardInterrupt):
        publish(store, post_id)
    assert store.post(post_id)[0].status == "uncertain"


def test_queue_retries_later_then_gives_up(mastodon, store, add, web, monkeypatch):
    clock = [now()]
    monkeypatch.setattr(engine, "now", lambda: clock[0])
    web.on("POST", STATUSES, (429, {}, {"Retry-After": "120"}))
    post_id = add(mastodon, "Hi", due=clock[0] - timedelta(minutes=1))
    with Publisher(store) as publisher:
        (first,) = publisher.run_due()
        assert first.status == "waiting"
        assert first.retry_at
        assert publisher.run_due() == []
        for _ in range(4):
            clock[0] += timedelta(hours=2)
            publisher.run_due()
        assert store.post(post_id)[0].status == "failed"
        clock[0] += timedelta(hours=2)
        assert publisher.run_due() == []


def test_queue_checks_an_unclear_post_again(mastodon, store, add, web, monkeypatch):
    clock = [now()]
    monkeypatch.setattr(engine, "now", lambda: clock[0])
    web.on("POST", STATUSES, httpx.ReadTimeout("x"))
    add(mastodon, "Hi", due=clock[0])
    with Publisher(store) as publisher:
        (first,) = publisher.run_due()
        assert first.status == "uncertain"
        web.routes.pop(0)
        clock[0] += timedelta(minutes=2)
        (second,) = publisher.run_due()
    assert second.status == "published"
    assert len({c.headers["idempotency-key"] for c in web.sent("POST", STATUSES)}) == 1


def test_queue_order_future_and_missed(mastodon, store, add, web):
    add(mastodon, "Later", due=now() + timedelta(hours=1))
    add(mastodon, "Draft", draft=True)
    old = add(mastodon, "Old", due=now() - timedelta(hours=25))
    late = add(mastodon, "Late", due=now() - timedelta(hours=2))
    with Publisher(store) as publisher:
        results = {d.post_id: d.status for d in publisher.run_due()}
    assert results == {old: "missed", late: "published"}
    assert [c.json["status"] for c in web.sent("POST", STATUSES)] == ["Late"]


def test_an_account_swapped_after_queueing_is_not_used(connect, mastodon, store, add, web):
    post_id = add(mastodon, "Hi")
    connect("mastodon", remote_id="someone-else", server="https://m.test")
    result = publish(store, post_id)
    assert result.status == "failed"
    assert "different account" in result.error
    assert not web.calls


def test_kept_media_survives_changes_and_is_cleaned_up(mastodon, store, picture, home):
    import os
    import time

    path = picture()
    (part,) = checks.keep_media((Part("x", (checks.Media(str(path)),)),))
    path.unlink()
    kept = part.media[0].path
    assert kept.exists()
    checks.clean_media(set(), time.time())
    assert kept.exists(), "a fresh copy may belong to a post being saved"
    os.utime(kept.parent, (0, 0))
    checks.clean_media({str(kept)}, time.time())
    assert kept.exists()
    checks.clean_media(set(), time.time())
    assert not kept.exists()
