"""Errors the tool can explain.

The important distinction is between "definitely not published" and "might have
been published". Only the first kind may ever be retried automatically.
"""

from __future__ import annotations

from datetime import datetime


class ValidSocialError(Exception):
    """Base class. ``hint`` is the next step to show the person."""

    code = "error"
    exit_code = 1

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class UsageProblem(ValidSocialError):
    """The command or the post itself needs changing."""

    code = "invalid"
    exit_code = 2


class AuthProblem(ValidSocialError):
    """The platform refused our login."""

    code = "sign_in_needed"


class Rejected(ValidSocialError):
    """The platform refused the request. Nothing was published."""

    code = "rejected"


class Duplicate(ValidSocialError):
    """This content is already published, in progress or possibly published."""

    code = "duplicate"


class Temporary(ValidSocialError):
    """Nothing was published, and trying again later may work."""

    code = "temporary"

    def __init__(
        self, message: str, hint: str | None = None, retry_at: datetime | None = None
    ) -> None:
        super().__init__(message, hint)
        self.retry_at = retry_at


class Uncertain(ValidSocialError):
    """The connection failed after the publish request was sent."""

    code = "uncertain"
