"""Reading and showing times."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import UsageProblem

_HINT = 'Use "2027-01-05 09:00", "tomorrow 09:00" or "+2h".'


def zone(name: str | None) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise UsageProblem(
            f"There is no time zone called '{name}'.", "Use a name such as Africa/Lagos."
        ) from exc


def parse_when(value: str | datetime, tz_name: str | None = None) -> datetime:
    """A future moment in UTC. Times without an offset are in the given or local zone."""
    tz = zone(tz_name)
    now = datetime.now(timezone.utc)
    moment = value if isinstance(value, datetime) else _read(value.strip(), now.astimezone(tz))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz) if tz else moment.astimezone()
    moment = moment.astimezone(timezone.utc)
    if moment < now - timedelta(minutes=1):
        raise UsageProblem(f"{local(moment)} is in the past.", _HINT)
    return moment


def _read(text: str, now: datetime) -> datetime:
    relative = re.fullmatch(r"\+\s*(\d{1,5})\s*([mhd])\w*", text)
    if relative:
        unit = {"m": "minutes", "h": "hours", "d": "days"}[relative[2]]
        return now + timedelta(**{unit: int(relative[1])})
    day = re.fullmatch(r"(today|tomorrow)\s+(\d{1,2}):(\d{2})", text.lower())
    try:
        if day:
            date = now.date() + timedelta(days=day[1] == "tomorrow")
            return datetime(date.year, date.month, date.day, int(day[2]), int(day[3]))
        if not re.search(r"\d{1,2}:\d{2}", text):
            raise ValueError
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise UsageProblem(f"'{text}' is not a date and time.", _HINT) from exc


def local(moment: datetime | str | None) -> str:
    if moment is None:
        return ""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    return f"{moment.astimezone():%a %d %b %Y %H:%M}"
