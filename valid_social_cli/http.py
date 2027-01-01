"""One HTTP client for every platform: retries, limits and safe error messages."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from . import __version__
from .errors import AuthProblem, Rejected, Temporary, Uncertain

# Tests replace these two. Nothing else in the package opens a connection.
transport: httpx.BaseTransport | None = None
sleep: Callable[[float], None] = time.sleep

ATTEMPTS = 4
LONGEST_WAIT = 30.0


class Http:
    def __init__(self, platform: str, secrets: Callable[[], list[str]] = list) -> None:
        self.platform = platform
        self._secrets = secrets
        self._client = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(60.0, connect=15.0),
            headers={"User-Agent": f"valid-social/{__version__}"},
            # A redirect could carry a token to another site.
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def send(
        self,
        method: str,
        url: str,
        *,
        commit: bool = False,
        allow: tuple[int, ...] = (),
        build: Callable[[], dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request, retrying only when that cannot publish something twice.

        ``commit`` marks the request that makes a post public. Once it may have
        reached the platform it is never repeated here: the caller gets
        ``Uncertain``. ``build`` supplies fresh arguments for each attempt, which
        file uploads need.
        """
        for attempt in range(1, ATTEMPTS + 1):
            last = attempt == ATTEMPTS
            try:
                response = self._request(method, url, kwargs, build() if build else {})
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Never reached the platform, so a retry is always safe.
                if last:
                    raise Temporary(
                        f"Could not connect to {self.platform}.",
                        "Check your internet connection, then try again.",
                    ) from exc
                sleep(2.0 ** (attempt - 1))
                continue
            except httpx.TransportError as exc:
                if commit:
                    raise self._uncertain() from exc
                if last:
                    raise Temporary(f"The connection to {self.platform} kept failing.") from exc
                sleep(2.0 ** (attempt - 1))
                continue

            status = response.status_code
            if status < 400 or status in allow:
                if status >= 300 and status not in allow:
                    raise Rejected(f"{self.platform} sent an unexpected redirect.")
                return response
            if status == 429:
                wait = _retry_after(response)
                if not last and wait is not None and wait <= LONGEST_WAIT:
                    sleep(wait)
                    continue
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=wait or 900)
                raise Temporary(
                    f"{self.platform} says you have reached its limit for now.",
                    f"Try again after {retry_at.astimezone():%H:%M on %d %b}.",
                    retry_at,
                )
            if status >= 500 or status == 408:
                if commit:
                    raise self._uncertain()
                if last:
                    raise Temporary(f"{self.platform} is having problems (error {status}).")
                sleep(2.0 ** (attempt - 1))
                continue
            reason = self.clean(explain(response))
            meta_code = _meta_code(response)
            if meta_code in (4, 17, 32, 613):
                raise Temporary(f"{self.platform} says you have reached its limit for now.")
            if status == 401 or meta_code == 190:
                raise AuthProblem(f"{self.platform} did not accept the saved login: {reason}")
            if status == 402:
                raise Rejected(f"{self.platform} needs payment or more credits: {reason}")
            raise Rejected(f"{self.platform} refused this (error {status}): {reason}")
        raise AssertionError("unreachable")

    def _request(
        self, method: str, url: str, kwargs: dict[str, Any], built: dict[str, Any]
    ) -> httpx.Response:
        try:
            return self._client.request(method, url, **kwargs, **built)
        finally:
            for entry in built.get("files", {}).values():
                if hasattr(entry[1], "close"):
                    entry[1].close()

    def json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        commit = bool(kwargs.get("commit"))
        response = self.send(method, url, **kwargs)
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            if commit:
                raise self._uncertain()
            raise Temporary(f"{self.platform} sent a reply that could not be read.")
        return data

    def clean(self, message: str) -> str:
        for secret in self._secrets():
            message = message.replace(secret, "[hidden]")
        return message[:400]

    def _uncertain(self) -> Uncertain:
        return Uncertain(
            f"The connection to {self.platform} failed just as the post was being published, "
            "so it may or may not be live."
        )


def explain(response: httpx.Response) -> str:
    """The platform's own words, whichever of the common shapes it uses."""
    try:
        data = response.json()
    except ValueError:
        return "no reason given"
    if not isinstance(data, dict):
        return "no reason given"
    error = data.get("error")
    if isinstance(error, dict):
        text = error.get("error_user_msg") or error.get("message")
        if text:
            return str(text)
    for key in ("error_description", "detail", "message", "error_message"):
        if isinstance(data.get(key), str) and data[key]:
            return str(data[key])
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        text = errors[0].get("message") or errors[0].get("detail")
        if text:
            return str(text)
    return str(error or data.get("title") or "no reason given")


def _meta_code(response: httpx.Response) -> int | None:
    """Meta reports expired logins (190) and rate limits as ordinary 400 errors."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, int) else None


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds to wait, from any of the headers the platforms use."""
    now = datetime.now(timezone.utc)
    value = response.headers.get("retry-after")
    if value:
        if value.isdigit():
            return float(value)
        try:
            return max(0.0, (parsedate_to_datetime(value) - now).total_seconds())
        except (ValueError, TypeError):
            pass
    for header in ("x-rate-limit-reset", "ratelimit-reset", "x-ratelimit-reset"):
        value = response.headers.get(header)
        if not value:
            continue
        try:
            moment = (
                datetime.fromtimestamp(int(value), timezone.utc)
                if value.isdigit()
                else datetime.fromisoformat(value.replace("Z", "+00:00"))
            )
            return max(0.0, (moment - now).total_seconds())
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    return None
