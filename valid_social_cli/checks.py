"""Working out what each account will receive, and what would stop it."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from . import media as files
from .errors import UsageProblem
from .models import Account, Media, Options, Part, Post
from .paths import sub_dir
from .platforms import get_adapter
from .platforms.base import Adapter, Limits, Problem
from .text import split_text

KEEP_SECONDS = 86_400


@dataclass
class Rendered:
    """A post as one account will receive it."""

    account: Account
    adapter: Adapter
    parts: tuple[Part, ...]
    counts: list[tuple[int, int]]
    problems: list[Problem]
    notes: list[str]

    @property
    def blocked(self) -> bool:
        return any(p.blocking for p in self.problems)


def render(post: Post, account: Account) -> Rendered:
    adapter = get_adapter(account.platform)
    limits = adapter.limits_for(account)
    label = adapter.label
    problems: list[Problem] = []
    parts = tuple(
        Part(p.text.strip(), p.media) for p in post.parts_for(account.name, account.platform)
    )
    if len(parts) > 1 and not limits.threads:
        text = "\n\n".join(p.text for p in parts if p.text)
        parts = (Part(text, tuple(m for p in parts for m in p.media)),)
        problems.append(
            Problem(f"{label} has no threads here, so the parts become one post.", blocking=False)
        )
    if post.split and limits.threads:
        parts = tuple(piece for part in parts for piece in _split(part, limits))

    counts = [(limits.count(p.text), limits.text) for p in parts]
    notes: list[str] = []
    for number, (part, (size, limit)) in enumerate(zip(parts, counts, strict=True), 1):
        where = f"Part {number}: the" if len(parts) > 1 else "The"
        if not part.text and not part.media:
            problems.append(Problem(f"{where} post is empty.", "Add text with --caption."))
        if size > limit:
            fix = f'Shorten it, or write another version with --for {account.name}="..."'
            if limits.threads:
                fix += ", or add --split to make a thread"
            problems.append(
                Problem(f"{where} text counts as {size:,} on {label}; the limit is {limit:,}.", fix)
            )
        found, changes = _check_media(part, account, limits, label)
        problems += found
        notes += changes
    if limits.needs_title and not account.assisted and not post.options.title.strip():
        problems.append(Problem(f"{label} needs a title.", 'Add one with --title "..."'))
    if not account.assisted:
        if post.options.privacy not in limits.privacy:
            problems.append(
                Problem(
                    f"{label} posts from here are always public, not {post.options.privacy}.",
                    "Publish to it separately, or with --assist.",
                )
            )
        problems += adapter.problems(account, parts, post.options)
    return Rendered(account, adapter, parts, counts, problems, notes)


def _split(part: Part, limits: Limits) -> list[Part]:
    pieces = split_text(part.text, limits.text, limits.count)
    return [Part(pieces[0], part.media), *(Part(p) for p in pieces[1:])]


def _check_media(
    part: Part, account: Account, limits: Limits, label: str
) -> tuple[list[Problem], list[str]]:
    problems: list[Problem] = []
    notes: list[str] = []
    kinds: list[str] = []
    if limits.needs_media and not part.media:
        kind = "an image or video" if limits.images else "a video"
        problems.append(Problem(f"{label} needs {kind}.", "Add one with --media FILE."))
    for item in part.media:
        if len(item.alt) > limits.alt:
            problems.append(
                Problem(
                    f"The alt text for {item.name} has {len(item.alt):,} characters; "
                    f"{label} allows {limits.alt:,}."
                )
            )
        if item.is_url:
            ending = item.source.lower().split("?")[0].rsplit(".", 1)[-1]
            kind = "video" if ending in ("mp4", "mov", "m4v", "webm") else "image"
            if account.assisted or not limits.media_from_web:
                problems.append(
                    Problem(
                        f"{label} needs the file itself, not a web address ({item.name}).",
                        "Download it, then use --media FILE.",
                    )
                )
        else:
            try:
                info = files.inspect(item.path)
            except UsageProblem as exc:
                problems.append(Problem(exc.message, exc.hint))
                continue
            kind = info.kind
            if not limits.media_from_web or account.assisted:
                found, changes = _check_file(item, info, limits, label)
                problems += found
                notes += changes
        kinds.append(kind)
        if not item.alt and (kind != "video" or limits.video_alt) and not account.assisted:
            problems.append(
                Problem(
                    f"{item.name} has no alt text for people who cannot see it.",
                    'Add it with --alt "..."',
                    blocking=False,
                )
            )
    problems += _check_mix(kinds, limits, label)
    return problems, notes


def _check_mix(kinds: list[str], limits: Limits, label: str) -> list[Problem]:
    videos, images = kinds.count("video"), len(kinds) - kinds.count("video")
    if images and not limits.images:
        return [Problem(f"{label} accepts video only.")]
    if limits.mixed:
        if len(kinds) > limits.images:
            return [Problem(f"{label} allows {limits.images} images and videos in a post.")]
        return []
    if images > limits.images:
        return [Problem(f"{label} allows {limits.images} images in a post; this has {images}.")]
    if videos > 1:
        return [Problem(f"{label} allows one video in a post; this has {videos}.")]
    if videos and images:
        return [Problem(f"{label} does not allow images and video in the same post.")]
    if "gif" in kinds and len(kinds) > 1:
        return [Problem(f"On {label}, an animated GIF has to be the only media in a post.")]
    return []


def _check_file(
    item: Media, info: files.Info, limits: Limits, label: str
) -> tuple[list[Problem], list[str]]:
    if info.kind == "video":
        if limits.video is None:
            return [Problem(f"{label} does not accept video here.")], []
        reason = files.video_problem(info, limits.video)
        if reason:
            return [Problem(f"{item.name} {reason} on {label}.")], []
        if info.mime in limits.video.formats:
            return [], []
        if not files.can_convert_video():
            hint = "Install ffmpeg, or export the video as MP4."
            return [Problem(f"{item.name} must be converted to MP4 for {label}.", hint)], []
        return [], [f"{item.name}: convert to MP4"]
    if info.kind == "gif":
        if not limits.gif_bytes:
            hint = "Convert it to MP4 first, or use a still image."
            return [Problem(f"{label} does not play animated GIFs ({item.name}).", hint)], []
        if info.size > limits.gif_bytes:
            size = limits.gif_bytes / files.MB
            return [Problem(f"{item.name} is over {label}'s {size:g} MB limit for GIFs.")], []
        return [], []
    return [], [f"{item.name}: {change}" for change in files.image_changes(info, limits.image)]


def prepare(part: Part, limits: Limits, folder: Path) -> list[files.Prepared]:
    """Converted copies of a part's files, ready to upload."""
    ready = []
    for item in part.media:
        info = files.inspect(item.path)
        if info.kind == "gif":
            ready.append(files.Prepared(item.path, info, item.alt))
        elif info.kind == "video":
            assert limits.video
            ready.append(files.prepare_video(item.path, item.alt, limits.video, folder))
        else:
            ready.append(files.prepare_image(item.path, item.alt, limits.image, folder))
    return ready


def fingerprint(parts: tuple[Part, ...], options: Options) -> str:
    """Identifies the content, wherever its files are and whatever they are called."""
    content = [
        [p.text, [m.source if m.is_url else files.fingerprint(m.path) for m in p.media]]
        for p in parts
    ]
    return hashlib.sha256(json.dumps([content, options.title]).encode()).hexdigest()


def keep_media(parts: tuple[Part, ...]) -> tuple[Part, ...]:
    """Copy files into our own folder, so moving or editing the originals is harmless."""
    return tuple(Part(p.text, tuple(_keep(m) for m in p.media)) for p in parts)


def _keep(item: Media) -> Media:
    if item.is_url:
        return item
    folder = sub_dir("media") / files.fingerprint(item.path)[:32]
    folder.mkdir(exist_ok=True, mode=0o700)
    target = folder / item.path.name
    if not target.exists():
        temporary = folder / f".{item.path.name}.part"
        shutil.copyfile(item.path, temporary)
        temporary.replace(target)
    folder.touch()
    return replace(item, source=str(target))


def clean_media(used: set[str], now: float) -> None:
    """Delete copies nothing needs. Recent ones stay: a post may be being saved."""
    needed = {Path(source).parent for source in used}
    for folder in sub_dir("media").iterdir():
        if folder not in needed and now - folder.stat().st_mtime > KEEP_SECONDS:
            with contextlib.suppress(OSError):
                shutil.rmtree(folder)
