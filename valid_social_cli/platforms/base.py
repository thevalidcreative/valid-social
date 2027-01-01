"""What every platform adapter provides.

To add a platform: subclass ``Adapter``, fill in the limits, write ``connect``,
``verify`` and ``publish_part``, and add it to ``ADAPTERS`` in ``__init__``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar
from urllib.parse import quote

import filelock

from .. import http as http_module
from ..errors import AuthProblem, Temporary
from ..http import Http
from ..media import ImageRule, Prepared, VideoRule
from ..models import Account, Options, Part
from ..paths import sub_dir
from ..text import Counter, count_characters
from ..vault import Credentials

_PLAIN_IMAGES = ImageRule(("image/jpeg", "image/png"), 5_000_000)


@dataclass(frozen=True)
class Limits:
    text: int
    count: Counter = count_characters
    threads: bool = False
    images: int = 1
    image: ImageRule = _PLAIN_IMAGES
    video: VideoRule | None = None
    gif_bytes: int = 0  # 0 when animated GIFs are not supported
    mixed: bool = False  # images and video in the same post
    needs_media: bool = False
    needs_title: bool = False
    media_from_web: bool = False  # the platform fetches media from a public address
    alt: int = 1500
    privacy: tuple[str, ...] = ("public",)
    video_alt: bool = True


@dataclass(frozen=True)
class Problem:
    message: str
    hint: str | None = None
    blocking: bool = True


@dataclass(frozen=True)
class Identity:
    id: str
    handle: str
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass
class Setup:
    """How an adapter talks to the person while connecting an account."""

    say: Callable[[str], None]
    ask: Callable[..., str]
    secret: Callable[[str], str]
    authorize: Callable[[str, dict[str, str]], str]
    http: Http


@dataclass
class Session:
    """A signed-in connection to one account."""

    account: Account
    creds: Credentials
    http: Http

    @property
    def settings(self) -> dict[str, Any]:
        return self.account.settings


@dataclass
class PartContext:
    """One part of a post being published.

    ``checkpoint`` is saved to disk on every ``remember``, so an interrupted post
    can be continued without publishing anything twice.
    """

    part: Part
    media: list[Prepared]
    options: Options
    key: str  # unique to this part of this delivery, and stable across retries
    previous: list[dict[str, str]]
    checkpoint: dict[str, Any]
    save: Callable[[dict[str, Any]], None]
    progress: Callable[[str], None]

    def remember(self, **values: Any) -> None:
        self.checkpoint.update(values)
        self.save(self.checkpoint)

    def committing(self) -> None:
        """Call right before the request that makes the post public."""
        if "committing" not in self.checkpoint:
            self.remember(committing=datetime.now(timezone.utc).isoformat())

    def doubt(self) -> None:
        """Record that the publish request may have worked.

        Until the post is confirmed, every later failure counts as "may be live".
        """
        self.remember(uncertain=True)


class Adapter(ABC):
    key: ClassVar[str]
    label: ClassVar[str]
    limits: ClassVar[Limits]
    secret_fields: ClassVar[tuple[str, ...]] = ()
    guide: ClassVar[tuple[str, ...]] = ()
    note: ClassVar[str] = ""
    has_stats: ClassVar[bool] = False

    def limits_for(self, account: Account) -> Limits:
        return self.limits

    @abstractmethod
    def connect(self, setup: Setup) -> tuple[Identity, dict[str, str]]:
        """Ask for what is needed and return the account plus its secrets."""

    @abstractmethod
    def verify(self, session: Session) -> Identity:
        """Confirm the saved login works."""

    @abstractmethod
    def publish_part(self, session: Session, ctx: PartContext) -> dict[str, str]:
        """Publish one part. Returns at least ``id`` and ``url``."""

    def problems(
        self, account: Account, parts: tuple[Part, ...], options: Options
    ) -> list[Problem]:
        """Rules beyond the ones ``Limits`` can describe."""
        return []

    def can_resume(self, checkpoint: dict[str, Any]) -> bool:
        """Whether retrying an uncertain part is guaranteed not to publish it twice."""
        return False

    def start(self, session: Session) -> None:  # noqa: B027  optional
        """Sign in or refresh the login. Runs once before publishing."""

    def stats(self, session: Session, post: dict[str, str]) -> dict[str, int]:
        raise NotImplementedError

    def compose_url(self, account: Account, text: str) -> str:
        """The platform's normal page for writing a post."""
        raise NotImplementedError


def remote_id(adapter: Adapter, session: Session) -> str:
    """The account's id, looked up when it came from an environment variable."""
    if not session.account.remote_id:
        found = adapter.verify(session)
        session.account = replace(session.account, remote_id=found.id, handle=found.handle)
    return session.account.remote_id


def bearer(session: Session, field_name: str = "access_token") -> dict[str, str]:
    return {"Authorization": f"Bearer {session.creds.get(field_name)}"}


def expiry(seconds: Any) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=int(seconds))).isoformat()


def refresh(session: Session, within: timedelta, renew: Callable[[], dict[str, str]]) -> None:
    """Renew a login that expires soon. Only one process does it at a time.

    Some platforms replace the refresh token on every use, so two processes
    refreshing together would sign the person out.
    """
    if session.account.from_env:
        needed = not session.creds.has("access_token")
    else:
        needed = expires_within(session.creds, within)
    if not needed:
        return
    with filelock.FileLock(sub_dir("locks") / f"login-{session.account.name}.lock", timeout=60):
        session.creds.reload()
        if session.account.from_env or expires_within(session.creds, within):
            # The refresh token goes first: the old one may already be worthless.
            values = renew()
            for name in sorted(values, key=lambda n: n != "refresh_token"):
                session.creds.set(name, values[name])


def expires_within(creds: Credentials, within: timedelta) -> bool:
    moment = datetime.fromisoformat(creds.get("expires_at"))
    return moment - datetime.now(timezone.utc) < within


def wait_until_ready(check: Callable[[], str | None], delays: tuple[float, ...], what: str) -> None:
    """Poll until ``check`` returns None. It returns a progress word otherwise."""
    for delay in delays:
        if check() is None:
            return
        http_module.sleep(delay)
    if check() is not None:
        raise Temporary(f"{what} is still being processed.", "Try again in a few minutes.")


def quoted(text: str) -> str:
    return quote(text, safe="")


def sign_in_again(name: str) -> AuthProblem:
    return AuthProblem(
        f"The login for '{name}' has expired or was withdrawn.",
        f"Connect it again: valid-social account add --name {name}",
    )
