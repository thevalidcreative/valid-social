"""Accounts, posts and history in one SQLite file. No secrets are stored here."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .errors import Duplicate, UsageProblem
from .models import Account, Options, Part
from .paths import data_dir

# waiting     queued, or a draft
# sending     a process is publishing it right now
# published   live
# failed      definitely not (fully) live
# uncertain   may be live; a person has to look
# needs_you   assisted: prepared, waiting for the person to press publish
# missed      its time passed long ago while nothing was running
# cancelled
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    name TEXT PRIMARY KEY, platform TEXT NOT NULL, method TEXT NOT NULL,
    remote_id TEXT NOT NULL, handle TEXT NOT NULL, settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (name TEXT PRIMARY KEY, accounts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
    draft INTEGER NOT NULL, due_at TEXT, options TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    account TEXT NOT NULL, platform TEXT NOT NULL, identity TEXT NOT NULL,
    assisted INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL, fingerprint TEXT NOT NULL, again INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'waiting',
    done TEXT NOT NULL DEFAULT '[]', checkpoint TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
    error TEXT, hint TEXT, url TEXT, owner TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_fingerprint ON deliveries(identity, fingerprint);
CREATE INDEX IF NOT EXISTS by_post ON deliveries(post_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Statuses that mean this exact content is, or might be, live.
_LIVE = "('sending', 'published', 'uncertain')"


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else None


@dataclass
class Delivery:
    """One post on its way to one account."""

    id: int
    post_id: int
    account: str
    platform: str
    identity: str
    assisted: bool
    parts: tuple[Part, ...]
    fingerprint: str
    again: bool
    status: str
    done: list[dict[str, str]]
    checkpoint: dict[str, Any]
    attempts: int
    retry_at: str | None
    error: str | None
    hint: str | None
    url: str | None
    owner: str | None
    updated_at: str
    options: Options = field(default_factory=Options)
    due_at: str | None = None
    draft: bool = False

    def to_dict(self) -> dict[str, Any]:
        """The shape used in --json output."""
        return {
            "account": self.account,
            "platform": self.platform,
            "status": self.status,
            "url": self.url,
            "urls": [d["url"] for d in self.done if d.get("url")],
            "parts_published": len(self.done),
            "parts_total": len(self.parts),
            "attempts": self.attempts,
            "error": self.error,
            "hint": self.hint,
            "updated_at": self.updated_at,
        }


class Store:
    def __init__(self) -> None:
        path = data_dir() / "valid-social.db"
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # Accounts and groups

    def save_account(self, account: Account) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO accounts VALUES (?, ?, ?, ?, ?, ?)",
            (
                account.name,
                account.platform,
                account.method,
                account.remote_id,
                account.handle,
                json.dumps(account.settings),
            ),
        )

    def accounts(self) -> dict[str, Account]:
        rows = self.db.execute("SELECT * FROM accounts ORDER BY name")
        return {
            r["name"]: Account(
                r["name"],
                r["platform"],
                r["method"],
                r["remote_id"],
                r["handle"],
                json.loads(r["settings"]),
            )
            for r in rows
        }

    def delete_account(self, name: str) -> None:
        self.db.execute("DELETE FROM accounts WHERE name = ?", (name,))
        for group, members in self.groups().items():
            if name in members:
                self.save_group(group, [m for m in members if m != name])

    def groups(self) -> dict[str, list[str]]:
        rows = self.db.execute("SELECT * FROM groups ORDER BY name")
        return {r["name"]: json.loads(r["accounts"]) for r in rows}

    def save_group(self, name: str, accounts: list[str]) -> None:
        if accounts:
            self.db.execute(
                "INSERT OR REPLACE INTO groups VALUES (?, ?)", (name, json.dumps(accounts))
            )
        else:
            self.db.execute("DELETE FROM groups WHERE name = ?", (name,))

    # Posts

    def add_post(
        self,
        targets: list[tuple[Account, tuple[Part, ...], str]],
        options: Options,
        *,
        draft: bool,
        due_at: datetime | None,
        again: bool,
    ) -> int:
        """Save a post for several accounts, refusing content already on its way."""
        with self.transaction():
            if not again:
                for account, _, fingerprint in targets:
                    self._refuse_duplicate(account.identity, fingerprint, None, queued=not draft)
            cursor = self.db.execute(
                "INSERT INTO posts (created_at, draft, due_at, options) VALUES (?, ?, ?, ?)",
                (stamp(now()), int(draft), stamp(due_at), json.dumps(options.to_dict())),
            )
            post_id = cursor.lastrowid
            assert post_id is not None
            for account, parts, fingerprint in targets:
                self.db.execute(
                    "INSERT INTO deliveries (post_id, account, platform, identity, assisted,"
                    " content, fingerprint, again, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        post_id,
                        account.name,
                        account.platform,
                        account.identity,
                        int(account.assisted),
                        json.dumps([p.to_dict() for p in parts]),
                        fingerprint,
                        int(again),
                        stamp(now()),
                    ),
                )
        return post_id

    def find_duplicate(
        self, identity: str, fingerprint: str, ignore: int | None, *, queued: bool
    ) -> sqlite3.Row | None:
        """Another copy of this content that is, might be, or is about to be live."""
        also = " OR (d.status IN ('waiting', 'needs_you') AND p.draft = 0)" if queued else ""
        row = self.db.execute(
            "SELECT d.* FROM deliveries d JOIN posts p ON p.id = d.post_id"
            " WHERE d.identity = ? AND d.fingerprint = ? AND d.id IS NOT ?"
            f" AND (d.status IN {_LIVE} OR d.done != '[]'{also}) ORDER BY d.id DESC LIMIT 1",
            (identity, fingerprint, ignore),
        ).fetchone()
        return row  # type: ignore[no-any-return]

    def _refuse_duplicate(
        self, identity: str, fingerprint: str, ignore: int | None, *, queued: bool
    ) -> None:
        row = self.find_duplicate(identity, fingerprint, ignore, queued=queued)
        if row is None:
            return
        post, status = row["post_id"], row["status"]
        words = {
            "published": "is already published",
            "sending": "is being published right now",
            "uncertain": "may already be published",
            "waiting": "is already in the queue",
            "needs_you": "is already waiting for you to publish it",
        }.get(status, "is already partly published")
        hint = (
            f"Continue that one with: valid-social retry {post}"
            if status in ("failed", "cancelled")
            else f"See it with: valid-social show {post}. To post it a second time, add --again."
        )
        raise Duplicate(f"The same post {words} on '{row['account']}' (post {post}).", hint)

    def deliveries(
        self, where: str = "1", args: tuple[Any, ...] = (), limit: int | None = None
    ) -> list[Delivery]:
        rows = self.db.execute(
            "SELECT d.*, p.options, p.due_at, p.draft FROM deliveries d"
            f" JOIN posts p ON p.id = d.post_id WHERE {where} ORDER BY d.post_id, d.id",
            args,
        ).fetchall()
        found = [_delivery(r) for r in rows]
        if limit is not None:
            keep = set(sorted({d.post_id for d in found})[-limit:]) if limit else set()
            found = [d for d in found if d.post_id in keep]
        return found

    def post(self, post_id: int) -> list[Delivery]:
        found = self.deliveries("d.post_id = ?", (post_id,))
        if not found:
            raise UsageProblem(
                f"There is no post {post_id}.", "List posts with: valid-social history"
            )
        return found

    def delivery(self, delivery_id: int) -> Delivery:
        return self.deliveries("d.id = ?", (delivery_id,))[0]

    def schedule(self, post_id: int, due_at: datetime | None) -> None:
        """Turn a draft, queued or missed post into one due at this time."""
        with self.transaction():
            for d in self.deliveries("d.post_id = ?", (post_id,)):
                if not d.again and d.status in ("waiting", "missed"):
                    self._refuse_duplicate(d.identity, d.fingerprint, d.id, queued=True)
            self.db.execute(
                "UPDATE posts SET draft = 0, due_at = ? WHERE id = ?", (stamp(due_at), post_id)
            )
            self.db.execute(
                "UPDATE deliveries SET status = 'waiting', retry_at = NULL, updated_at = ?"
                " WHERE post_id = ? AND status IN ('waiting', 'missed')",
                (stamp(now()), post_id),
            )

    def cancel(self, post_id: int) -> int:
        cursor = self.db.execute(
            "UPDATE deliveries SET status = 'cancelled', updated_at = ? WHERE post_id = ?"
            " AND status IN ('waiting', 'needs_you', 'missed', 'failed')",
            (stamp(now()), post_id),
        )
        return cursor.rowcount

    def update(self, delivery_id: int, **values: Any) -> None:
        for key in ("done", "checkpoint"):
            if key in values:
                values[key] = json.dumps(values[key])
        values["updated_at"] = stamp(now())
        columns = ", ".join(f"{k} = ?" for k in values)
        self.db.execute(
            f"UPDATE deliveries SET {columns} WHERE id = ?", (*values.values(), delivery_id)
        )

    def claim(self, delivery: Delivery, owner: str) -> bool:
        """Take a delivery for publishing. Only one process can win."""
        with self.transaction():
            if not delivery.again:
                self._refuse_duplicate(
                    delivery.identity, delivery.fingerprint, delivery.id, queued=False
                )
            cursor = self.db.execute(
                "UPDATE deliveries SET status = 'sending', owner = ?, attempts = attempts + 1,"
                " error = NULL, hint = NULL, retry_at = NULL, updated_at = ?"
                " WHERE id = ? AND status = ?",
                (owner, stamp(now()), delivery.id, delivery.status),
            )
        return cursor.rowcount == 1

    def due(self, moment: datetime) -> list[Delivery]:
        at = stamp(moment)
        return self.deliveries(
            "p.draft = 0 AND p.due_at <= ?"
            " AND ((d.status = 'waiting' AND d.retry_at IS NULL)"
            " OR (d.status IN ('waiting', 'uncertain') AND d.retry_at <= ?))",
            (at, at),
        )

    def used_media(self) -> set[str]:
        """Media still needed by something that is not finished."""
        pending = self.deliveries("d.status NOT IN ('published', 'cancelled')")
        return {m.source for d in pending for p in d.parts for m in p.media}

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def _delivery(row: sqlite3.Row) -> Delivery:
    return Delivery(
        id=row["id"],
        post_id=row["post_id"],
        account=row["account"],
        platform=row["platform"],
        identity=row["identity"],
        assisted=bool(row["assisted"]),
        parts=tuple(Part.from_dict(p) for p in json.loads(row["content"])),
        fingerprint=row["fingerprint"],
        again=bool(row["again"]),
        status=row["status"],
        done=json.loads(row["done"]),
        checkpoint=json.loads(row["checkpoint"]),
        attempts=row["attempts"],
        retry_at=row["retry_at"],
        error=row["error"],
        hint=row["hint"],
        url=row["url"],
        owner=row["owner"],
        updated_at=row["updated_at"],
        options=Options.from_dict(json.loads(row["options"])),
        due_at=row["due_at"],
        draft=bool(row["draft"]),
    )
