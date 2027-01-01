"""Reading posts from Markdown and CSV files."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from .errors import UsageProblem
from .models import Media, Options, Part, Post

_BREAK = re.compile(r"^[ \t]*---[ \t]*$", re.MULTILINE)
_IMAGE = re.compile(r"!\[([^\]]*)\]\((<[^>\n]+>|[^)\s]+)\)")
_KEYS = {
    "to", "at", "tz", "media", "versions", "title", "privacy", "tags", "language",
    "made_for_kids", "split",
}  # fmt: skip
_COLUMNS = {"text", "to", "at", "tz", "media", "alt", "title", "privacy"}
PRIVACY = ("public", "unlisted", "private")


@dataclass
class Draft:
    """A post as written in a file, before accounts are looked up."""

    post: Post
    source: str
    to: list[str] = field(default_factory=list)
    at: str | datetime | None = None
    tz: str | None = None


def privacy(value: str) -> str:
    if value.lower() not in PRIVACY:
        raise UsageProblem(f"'{value}' is not a privacy setting.", f"Use {', '.join(PRIVACY)}.")
    return value.lower()


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise UsageProblem(f"There is no file at {path}.", "Check the path and spelling.") from exc
    except IsADirectoryError as exc:
        raise UsageProblem(f"{path} is a folder.", f"Use: valid-social import {path}") from exc
    except UnicodeDecodeError as exc:
        raise UsageProblem(f"{path.name} is not UTF-8 text.", "Save it as UTF-8.") from exc
    except OSError as exc:
        raise UsageProblem(f"{path} could not be read: {exc.strerror}.") from exc


def split_parts(text: str, folder: Path | None = None) -> tuple[Part, ...]:
    """Parts of a thread, separated by a line with only ``---``.

    With a folder, Markdown images become that part's media.
    """
    parts = []
    for piece in _BREAK.split(text):
        media: list[Media] = []
        if folder is not None:
            media = [
                Media(_locate(m[2].strip("<>"), folder), m[1].strip())
                for m in _IMAGE.finditer(piece)
            ]
            piece = re.sub(r"\n{3,}", "\n\n", _IMAGE.sub("", piece))
        if piece.strip() or media:
            parts.append(Part(piece.strip(), tuple(media)))
    return tuple(parts)


def _locate(source: str, folder: Path) -> str:
    if "://" in source:
        return source
    return str((folder / Path(source).expanduser()).resolve())


def read_markdown(path: Path) -> Draft:
    text = read_text(path).replace("\r\n", "\n")
    data: dict[str, Any] = {}
    header = re.match(r"---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)", text, re.DOTALL | re.MULTILINE)
    if header:
        try:
            loaded = yaml.safe_load(header[1])
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            line = f" near line {mark.line + 2}" if mark else ""
            raise UsageProblem(
                f"The settings at the top of {path.name} are not valid YAML{line}.",
                "Put text that contains a colon in quotes.",
            ) from exc
        if loaded is not None and not isinstance(loaded, dict):
            raise UsageProblem(f"The settings at the top of {path.name} must be 'name: value'.")
        data = loaded or {}
        text = text[header.end() :]
    unknown = {str(k) for k in data} - _KEYS
    if unknown:
        raise UsageProblem(
            f"{path.name} has settings that do not exist: {', '.join(sorted(unknown))}.",
            f"Available: {', '.join(sorted(_KEYS))}.",
        )
    folder = path.resolve().parent
    parts = split_parts(text, folder)
    extra = tuple(_media_item(m, folder, path.name) for m in _listed(data.get("media")))
    if extra:
        first = parts[0] if parts else Part("")
        parts = (Part(first.text, first.media + extra), *parts[1:])
    versions = data.get("versions") or {}
    if not isinstance(versions, dict):
        raise UsageProblem(f"'versions' in {path.name} must list one text per platform.")
    return Draft(
        post=Post(
            parts=parts or (Part(""),),
            versions={str(k).lower(): split_parts(str(v), folder) for k, v in versions.items()},
            options=Options(
                title=str(data.get("title") or ""),
                privacy=privacy(str(data.get("privacy") or "public")),
                tags=tuple(str(t) for t in _listed(data.get("tags"))),
                made_for_kids=data.get("made_for_kids") is True,
                language=str(data.get("language") or ""),
            ),
            split=data.get("split") is True,
        ),
        source=path.name,
        to=[str(t) for t in _listed(data.get("to"))],
        at=_moment(data.get("at")),
        tz=str(data["tz"]) if data.get("tz") else None,
    )


def _listed(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _moment(value: Any) -> str | datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value.isoformat()  # refused later with a hint, since it has no time
    return str(value)


def _media_item(value: Any, folder: Path, name: str) -> Media:
    if isinstance(value, dict) and isinstance(value.get("path"), str):
        return Media(_locate(value["path"], folder), str(value.get("alt") or ""))
    if isinstance(value, str):
        return Media(_locate(value, folder))
    raise UsageProblem(f"Each item under 'media' in {name} needs a 'path'.")


def read_csv(path: Path) -> list[Draft]:
    reader = csv.DictReader(read_text(path).splitlines(keepends=True), strict=True)
    try:
        rows = list(reader)
    except csv.Error as exc:
        raise UsageProblem(f"{path.name} is not valid CSV: {exc}.") from exc
    names = [n.strip().lower() for n in reader.fieldnames or []]
    unknown = [n for n in names if n not in _COLUMNS and not n.startswith("text_")]
    if "text" not in names or unknown:
        what = "has no 'text' column"
        if unknown:
            what = f"has columns that do not exist: {', '.join(unknown)}"
        raise UsageProblem(
            f"{path.name} {what}.",
            f"Columns: {', '.join(sorted(_COLUMNS))}, and text_<platform> for a version.",
        )
    folder = path.resolve().parent
    drafts = []
    for number, row in enumerate(rows, 1):
        where = f"{path.name}, row {number}"
        if None in row:
            raise UsageProblem(f"{where} has too many values.", "Put text with commas in quotes.")
        cells = {k.strip().lower(): (v or "").strip() for k, v in row.items()}
        sources = [s.strip() for s in cells.get("media", "").split("|") if s.strip()]
        alts = [a.strip() for a in cells["alt"].split("|")] if cells.get("alt") else []
        if len(alts) > len(sources):
            raise UsageProblem(f"{where} has more alt texts than files.")
        alts += [""] * (len(sources) - len(alts))
        media = tuple(Media(_locate(s, folder), a) for s, a in zip(sources, alts, strict=True))
        parts = split_parts(cells["text"]) or (Part(""),)
        parts = (Part(parts[0].text, media), *parts[1:])
        drafts.append(
            Draft(
                post=Post(
                    parts=parts,
                    versions={
                        k.removeprefix("text_"): split_parts(v)
                        for k, v in cells.items()
                        if k.startswith("text_") and v
                    },
                    options=Options(
                        title=cells.get("title", ""),
                        privacy=privacy(cells.get("privacy") or "public"),
                    ),
                ),
                source=where,
                to=_listed(cells.get("to", "").replace("|", ",")),
                at=cells.get("at") or None,
                tz=cells.get("tz") or None,
            )
        )
    return drafts
