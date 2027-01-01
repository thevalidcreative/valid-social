"""Publishing. The one rule above all others: never publish the same thing twice."""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import filelock

from .checks import prepare
from .errors import AuthProblem, Duplicate, Rejected, Temporary, Uncertain, ValidSocialError
from .http import Http
from .media import Prepared, work_folder
from .models import Account
from .paths import sub_dir
from .platforms import get_adapter
from .platforms.base import Adapter, PartContext, Session
from .store import Delivery, Store, now, stamp
from .vault import Credentials, env_account, env_accounts

MAX_ATTEMPTS = 5
BACKOFF = (1, 5, 15, 60)  # minutes
MISSED_AFTER = timedelta(hours=24)

Progress = Callable[[str, str], None]


def all_accounts(store: Store) -> dict[str, Account]:
    """Connected accounts, plus any given in environment variables."""
    accounts = store.accounts()
    for name, data in env_accounts().items():
        adapter = get_adapter(data["platform"])
        accounts[name] = env_account(name, {**data, "platform": adapter.key}, adapter.secret_fields)
    return accounts


def open_session(account: Account) -> Session:
    adapter = get_adapter(account.platform)
    values = None
    if account.from_env:
        data = env_accounts()[account.name]
        values = {k: str(v) for k, v in data.items() if k in adapter.secret_fields}
    creds = Credentials(account.name, values)
    return Session(account, creds, Http(adapter.label, creds.known_values))


@dataclass
class _Failure:
    status: str
    message: str
    hint: str | None
    retry_at: datetime | None = None


class Publisher:
    """Publishes deliveries while holding a lock that shows this process is alive."""

    def __init__(self, store: Store, progress: Progress = lambda account, text: None) -> None:
        self.store = store
        self.progress = progress
        self.owner = uuid.uuid4().hex
        self._lock = filelock.FileLock(_lock_path(self.owner))

    def __enter__(self) -> Publisher:
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()
        with contextlib.suppress(OSError):
            _lock_path(self.owner).unlink()

    def recover(self) -> None:
        """Settle anything a crashed process left half done."""
        for d in self.store.deliveries("d.status = 'sending'"):
            if d.owner == self.owner:
                continue
            lock = filelock.FileLock(_lock_path(d.owner or "unknown"))
            try:
                lock.acquire(timeout=0)
            except filelock.Timeout:
                continue  # that process is still working
            try:
                # It may have finished between our reading the list and getting the lock.
                if self.store.delivery(d.id).status == "sending":
                    self._interrupted(d)
            finally:
                lock.release()
                with contextlib.suppress(OSError):
                    _lock_path(d.owner or "unknown").unlink()

    def _interrupted(self, d: Delivery) -> None:
        d = self.store.delivery(d.id)
        if "committing" in d.checkpoint:
            self.store.update(
                d.id,
                status="uncertain",
                error="The tool was stopped while this was being published, "
                "so it may or may not be live.",
                hint=_uncertain_hint(get_adapter(d.platform), d),
                retry_at=None,
            )
        else:
            self.store.update(
                d.id,
                status="failed",
                error="The tool was stopped before this was published.",
                hint=f"Try again with: valid-social retry {d.post_id}",
            )

    def publish(self, d: Delivery, *, auto: bool = False) -> Delivery:
        """Publish or continue one delivery. ``auto`` lets failures be retried later."""
        adapter = get_adapter(d.platform)
        if d.assisted:
            hint = f"When you are ready: valid-social publish {d.post_id}"
            self.store.update(d.id, status="needs_you", hint=hint)
            return self.store.delivery(d.id)
        if d.status == "uncertain" and not adapter.can_resume(d.checkpoint):
            self.store.update(d.id, retry_at=None, hint=_uncertain_hint(adapter, d))
            return self.store.delivery(d.id)
        try:
            if not self.store.claim(d, self.owner):
                return self.store.delivery(d.id)  # another process has it
        except Duplicate as exc:
            self.store.update(d.id, status="failed", error=exc.message, hint=exc.hint)
            return self.store.delivery(d.id)
        d = self.store.delivery(d.id)
        try:
            self._send(adapter, d)
        except ValidSocialError as exc:
            self._failed(adapter, d, exc, auto)
        except (KeyboardInterrupt, SystemExit):
            self._interrupted(d)
            raise
        except Exception as exc:
            # A bug or a reply in an unknown shape. The type is enough to report it,
            # and unlike the message it cannot contain anything private.
            problem = ValidSocialError(
                f"Something unexpected went wrong ({type(exc).__name__}).",
                "Please report this at https://github.com/thevalidcreative/valid-social/issues",
            )
            if "committing" in d.checkpoint:
                problem = Uncertain(
                    f"{adapter.label} gave a reply this tool does not understand, "
                    "so the post may or may not be live."
                )
            self._failed(adapter, d, problem, auto)
        return self.store.delivery(d.id)

    def _send(self, adapter: Adapter, d: Delivery) -> None:
        account = all_accounts(self.store).get(d.account)
        if account is None:
            raise AuthProblem(
                f"The account '{d.account}' is no longer connected.",
                f"Connect it again: valid-social account add {d.platform} --name {d.account}",
            )
        if account.identity != d.identity:
            raise Rejected(
                f"'{d.account}' is now a different account from the one this post was made for.",
                "Write the post again for the account you want.",
            )
        if d.done and not d.done[-1].get("id") and len(d.done) < len(d.parts):
            raise Rejected(
                "The rest of this thread cannot be attached, because the address of the "
                "previous part is not known.",
                "Publish the remaining parts as a new post.",
            )
        session = open_session(account)
        try:
            self.progress(d.account, "signing in")
            adapter.start(session)
            limits = adapter.limits_for(account)
            for index in range(len(d.done), len(d.parts)):
                part = d.parts[index]
                where = f"part {index + 1} of {len(d.parts)}: " if len(d.parts) > 1 else ""
                self.progress(d.account, f"{where}publishing")
                with work_folder() as folder:
                    ready: list[Prepared] = []
                    if part.media and not limits.media_from_web:
                        ready = prepare(part, limits, Path(folder))
                    ctx = PartContext(
                        part=part,
                        media=ready,
                        options=d.options,
                        key=self._key(d, index),
                        previous=d.done,
                        checkpoint=d.checkpoint,
                        save=lambda values: self.store.update(d.id, checkpoint=values),
                        progress=partial(self._say, d.account, where),
                    )
                    result = adapter.publish_part(session, ctx)
                d.done.append(result)
                d.checkpoint = {}
                # One statement, so a crash cannot separate the two.
                self.store.update(d.id, done=d.done, checkpoint={}, url=d.done[0].get("url"))
            self.store.update(d.id, status="published", error=None, hint=None, retry_at=None)
        finally:
            session.http.close()

    def _say(self, account: str, where: str, text: str) -> None:
        self.progress(account, where + text)

    def _key(self, d: Delivery, index: int) -> str:
        install = self.store.get_meta("install")
        if install is None:
            self.store.set_meta("install", uuid.uuid4().hex)
            install = self.store.get_meta("install")
        return hashlib.sha256(f"{install}:{d.id}:{index}".encode()).hexdigest()

    def _failed(self, adapter: Adapter, d: Delivery, exc: ValidSocialError, auto: bool) -> None:
        unsure = isinstance(exc, Uncertain) or bool(d.checkpoint.get("uncertain"))
        may_retry = auto and d.attempts < MAX_ATTEMPTS
        later = None
        if may_retry and isinstance(exc, (Temporary, Uncertain)):
            wait = timedelta(minutes=BACKOFF[min(d.attempts, len(BACKOFF)) - 1])
            later = max(now() + wait, getattr(exc, "retry_at", None) or now())
        if unsure:
            d.checkpoint["uncertain"] = True
            resumable = adapter.can_resume(d.checkpoint)
            message = exc.message
            if not isinstance(exc, Uncertain):
                message = f"The post may or may not be live, and checking failed: {exc.message}"
            failure = _Failure(
                "uncertain", message, _uncertain_hint(adapter, d), later if resumable else None
            )
        else:
            if isinstance(exc, Temporary):
                # Nothing was published, but finished uploads are worth keeping.
                d.checkpoint.pop("committing", None)
            else:
                d.checkpoint = {}
            failure = _Failure("waiting" if later else "failed", exc.message, exc.hint, later)
            if isinstance(exc, AuthProblem) and not exc.hint:
                failure.hint = f"Connect it again: valid-social account add --name {d.account}"
            elif not exc.hint and not later:
                failure.hint = f"Try again with: valid-social retry {d.post_id}"
        self.store.update(
            d.id,
            status=failure.status,
            error=failure.message,
            hint=failure.hint,
            retry_at=stamp(failure.retry_at),
            checkpoint=d.checkpoint,
        )

    def run_due(self) -> list[Delivery]:
        """Publish everything whose time has come."""
        self.recover()
        self.store.set_meta("last_run", stamp(now()) or "")
        results = []
        for d in self.store.due(now()):
            late = now() - datetime.fromisoformat(d.due_at or "")
            if d.attempts == 0 and late > MISSED_AFTER:
                self.store.update(
                    d.id,
                    status="missed",
                    error="Nothing was running when this was due, and that is over a day ago.",
                    hint=f"Choose a new time: valid-social reschedule {d.post_id} --at ...",
                )
                results.append(self.store.delivery(d.id))
            else:
                results.append(self.publish(d, auto=True))
        return results


def _lock_path(owner: str) -> Path:
    return sub_dir("locks") / f"publishing-{owner}.lock"


def _uncertain_hint(adapter: Adapter, d: Delivery) -> str:
    if adapter.can_resume(d.checkpoint):
        return f"Check safely, without posting twice: valid-social retry {d.post_id}"
    return (
        f"Look at your {adapter.label} profile, then run: valid-social resolve {d.post_id} "
        "--published (or --not-published)"
    )
