"""Where the tool keeps its data. Set VALID_SOCIAL_HOME to move it."""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs


def data_dir() -> Path:
    override = os.environ.get("VALID_SOCIAL_HOME")
    base = (
        Path(override).expanduser()
        if override
        else Path(platformdirs.user_data_dir("valid-social", appauthor=False))
    )
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def sub_dir(name: str) -> Path:
    path = data_dir() / name
    path.mkdir(exist_ok=True, mode=0o700)
    return path
