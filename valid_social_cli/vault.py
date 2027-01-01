"""Secrets live in the system keychain, or in an environment variable for CI.

There is deliberately no file fallback.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import keyring
import keyring.errors
from keyring.backend import KeyringBackend

from .errors import AuthProblem, UsageProblem
from .models import Account

SERVICE = "valid-social"
ENV_PREFIX = "VALID_SOCIAL_ACCOUNT_"
_UNSAFE = ("keyring.backends.fail", "keyring.backends.null", "keyrings.alt")


def _safe(backend: KeyringBackend) -> bool:
    return not type(backend).__module__.startswith(_UNSAFE)


def backend() -> KeyringBackend:
    """The first real keychain. Backends that write plain files are refused."""
    current = keyring.get_keyring()
    candidates = getattr(current, "backends", None) or [current]
    for candidate in candidates:
        if _safe(candidate):
            return candidate  # type: ignore[no-any-return]
    raise AuthProblem(
        "No system keychain is available, so logins cannot be stored safely.",
        "On Linux, install and unlock GNOME Keyring or KWallet. On a server or in CI, pass the "
        f"login in an environment variable instead ({ENV_PREFIX}<NAME>; see the README).",
    )


class Credentials:
    """Secrets for one account. Reads are cached for the length of the command."""

    def __init__(self, account: str, values: dict[str, str] | None = None) -> None:
        self.account = account
        self._fixed = values is not None
        self._cache: dict[str, str] = dict(values or {})

    def get(self, field: str) -> str:
        if field not in self._cache:
            value = None
            if not self._fixed:
                try:
                    value = backend().get_password(SERVICE, f"{self.account}:{field}")
                except keyring.errors.KeyringError as exc:
                    raise _locked() from exc
            if value is None:
                raise AuthProblem(
                    f"The saved login for '{self.account}' is missing.",
                    f"Connect it again: valid-social account add --name {self.account}",
                )
            self._cache[field] = value
        return self._cache[field]

    def has(self, field: str) -> bool:
        return field in self._cache

    def set(self, field: str, value: str) -> None:
        if not self._fixed:
            try:
                backend().set_password(SERVICE, f"{self.account}:{field}", value)
            except keyring.errors.KeyringError as exc:
                raise _locked() from exc
        self._cache[field] = value

    def reload(self) -> None:
        """Forget cached values, in case another process refreshed the login."""
        if not self._fixed:
            self._cache.clear()

    def delete(self, fields: tuple[str, ...]) -> None:
        for field in fields:
            try:
                backend().delete_password(SERVICE, f"{self.account}:{field}")
            except keyring.errors.PasswordDeleteError:
                pass
            except keyring.errors.KeyringError as exc:
                raise _locked() from exc
        self._cache.clear()

    def known_values(self) -> list[str]:
        return [v for v in self._cache.values() if len(v) >= 6]


def _locked() -> AuthProblem:
    return AuthProblem(
        "The system keychain could not be used.", "Unlock it, then run the command again."
    )


def env_accounts() -> dict[str, dict[str, Any]]:
    """Accounts given as VALID_SOCIAL_ACCOUNT_<NAME>='{"platform": "...", ...}'."""
    found: dict[str, dict[str, Any]] = {}
    for key, raw in os.environ.items():
        if not key.startswith(ENV_PREFIX) or not raw.strip():
            continue
        name = key[len(ENV_PREFIX) :].lower().replace("_", "-")
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("platform"), str):
            # Never echo the value: it holds a secret.
            raise UsageProblem(
                f"{key} is not valid.", 'It must be JSON such as {"platform": "bluesky", ...}.'
            )
        if re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            found[name] = data
    return found


def env_account(name: str, data: dict[str, Any], secret_fields: tuple[str, ...]) -> Account:
    settings = {k: v for k, v in data.items() if k not in secret_fields and k != "platform"}
    return Account(
        name=name,
        platform=data["platform"],
        remote_id=str(data.get("id", "")),
        handle=str(data.get("handle", "")),
        settings=settings,
        from_env=True,
    )
