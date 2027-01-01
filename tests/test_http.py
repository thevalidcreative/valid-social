import httpx
import pytest

from valid_social_cli.errors import AuthProblem, Rejected, Temporary, Uncertain
from valid_social_cli.http import Http

URL = "https://a.test/x"


def client(secrets=()):
    return Http("Site", lambda: list(secrets))


def test_reads_are_retried(web, waits):
    web.on("GET", URL, 503, httpx.ReadTimeout("slow"), {"ok": 1})
    assert client().json("GET", URL) == {"ok": 1}
    assert waits == [1, 2]


@pytest.mark.parametrize("reply", [httpx.ReadTimeout("slow"), httpx.WriteError("cut"), 502, 200])
def test_a_publish_that_may_have_arrived_is_never_repeated(web, reply):
    web.on("POST", URL, reply)
    with pytest.raises(Uncertain):
        client().json("POST", URL, commit=True)
    assert len(web.calls) == 1


def test_a_publish_that_never_connected_is_retried(web):
    web.on("POST", URL, httpx.ConnectError("no"), {"id": "1"})
    assert client().json("POST", URL, commit=True) == {"id": "1"}


def test_short_limits_are_waited_for_and_long_ones_reported(web, waits):
    web.on("GET", URL, (429, {}, {"Retry-After": "7"}), {"ok": 1})
    client().json("GET", URL)
    assert waits == [7]
    web.on("GET", URL, (429, {}, {"Retry-After": "3600"}))
    with pytest.raises(Temporary) as caught:
        client().json("GET", URL)
    assert caught.value.retry_at is not None


def test_errors_use_the_platforms_words_but_never_show_secrets(web):
    web.on("GET", URL, (400, {"error": {"message": "bad token sekrit-value"}}))
    with pytest.raises(Rejected) as caught:
        client(["sekrit-value"]).json("GET", URL)
    assert "bad token [hidden]" in caught.value.message


def test_meta_error_codes(web):
    web.on("GET", URL, (400, {"error": {"code": 190, "message": "expired"}}))
    with pytest.raises(AuthProblem):
        client().json("GET", URL)
    web.on("GET", URL, (400, {"error": {"code": 4, "message": "slow down"}}))
    with pytest.raises(Temporary):
        client().json("GET", URL)


def test_redirects_are_refused(web):
    web.on("GET", URL, (302, {}, {"Location": "https://evil.test"}))
    with pytest.raises(Rejected):
        client().send("GET", URL)
    assert len(web.calls) == 1
