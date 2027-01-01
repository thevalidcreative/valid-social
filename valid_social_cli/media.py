"""Inspecting media, and resizing or converting it to what a platform accepts."""

from __future__ import annotations

import contextlib
import hashlib
import shutil
import struct
import subprocess
import tempfile
import warnings
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

from PIL import Image, ImageOps

from .errors import UsageProblem

MB = 1_000_000
MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}
EXTENSION = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
}


@dataclass(frozen=True)
class ImageRule:
    formats: tuple[str, ...]
    max_bytes: int
    max_side: int = 4096
    max_pixels: int = 0
    # Narrowest and widest width:height the platform accepts.
    ratio: tuple[float, float] | None = None


@dataclass(frozen=True)
class VideoRule:
    max_bytes: int
    min_seconds: float = 0
    max_seconds: float = 0
    formats: tuple[str, ...] = ("video/mp4",)


@dataclass(frozen=True)
class Info:
    kind: str  # "image", "gif" (animated) or "video"
    mime: str
    size: int
    width: int = 0
    height: int = 0
    seconds: float = 0
    has_metadata: bool = False


@dataclass(frozen=True)
class Prepared:
    path: Path
    info: Info
    alt: str
    changes: tuple[str, ...] = ()


def inspect(path: Path) -> Info:
    """Work out what a file really is from its contents, not its name."""
    if not path.is_file():
        raise UsageProblem(f"There is no file at {path}.", "Check the path and spelling.")
    size = path.stat().st_size
    with path.open("rb") as file:
        head = file.read(16)
        if head[4:8] == b"ftyp":
            brand = head[8:12]
            if brand in (b"heic", b"heix", b"mif1", b"avif", b"heif"):
                raise UsageProblem(
                    f"{path.name} is a HEIC or AVIF photo, which cannot be read here.",
                    "Export it as JPEG or PNG first.",
                )
            mime = "video/quicktime" if brand == b"qt  " else "video/mp4"
            width, height, seconds = _mp4_details(file, size)
            return Info("video", mime, size, width, height, seconds)
        if head[:4] == b"\x1aE\xdf\xa3":
            return Info("video", "video/webm", size)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                mime = MIME.get(image.format or "", f"image/{(image.format or 'x').lower()}")
                frames = getattr(image, "n_frames", 1)
                width, height = image.size
                if image.getexif().get(0x0112, 1) in (5, 6, 7, 8):
                    width, height = height, width
                metadata = bool(image.getexif()) or "xmp" in image.info
                kind = "gif" if image.format == "GIF" and frames > 1 else "image"
                return Info(kind, mime, size, width, height, has_metadata=metadata)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise UsageProblem(f"{path.name} has too many pixels to open safely.") from exc
    except (OSError, SyntaxError, ValueError) as exc:
        raise UsageProblem(
            f"{path.name} is not an image or video this tool can read.",
            "Use JPEG, PNG, WebP, GIF, MP4, MOV or WebM.",
        ) from exc


def _mp4_details(file: BinaryIO, size: int) -> tuple[int, int, float]:
    """Width, height and length from an MP4 or MOV header. Zero when unknown."""
    width = height = 0
    seconds = 0.0

    def walk(start: int, end: int, depth: int = 0) -> None:
        nonlocal width, height, seconds
        position = start
        while position + 8 <= end and depth < 4:
            file.seek(position)
            header = file.read(8)
            if len(header) < 8:
                return
            length, name = struct.unpack(">I4s", header)
            body = position + 8
            if length == 1:
                length = struct.unpack(">Q", file.read(8))[0]
                body += 8
            elif length == 0:
                length = end - position
            if length < 8:
                return
            if name in (b"moov", b"trak"):
                walk(body, min(position + length, end), depth + 1)
            elif name == b"mvhd":
                data = file.read(32)
                scale, duration = (
                    struct.unpack(">IQ", data[20:32])
                    if data[0] == 1
                    else struct.unpack(">II", data[12:20])
                )
                seconds = duration / scale if scale else 0
            elif name == b"tkhd":
                data = file.read(min(length - 8, 104))
                matrix, (w, h) = data[-44:-8], struct.unpack(">II", data[-8:])
                if w and h:
                    turned = struct.unpack(">i", matrix[:4])[0] == 0
                    width, height = (h >> 16, w >> 16) if turned else (w >> 16, h >> 16)
            position += length

    with contextlib.suppress(struct.error, IndexError, OSError):
        walk(0, size)
    return width, height, seconds


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def image_changes(info: Info, rule: ImageRule) -> list[str]:
    """What ``prepare_image`` would do, in plain words."""
    changes = []
    if info.mime not in rule.formats:
        changes.append(f"convert to {_target(rule).split('/')[1].upper()}")
    if _too_large(info.width, info.height, rule):
        changes.append("make smaller")
    elif info.size > rule.max_bytes:
        changes.append(f"compress to under {rule.max_bytes / MB:g} MB")
    if _ratio_off(info, rule):
        changes.append("add borders to fit the allowed shape")
    if info.has_metadata:
        changes.append("remove location and camera data")
    return changes


def _target(rule: ImageRule) -> str:
    return "image/jpeg" if "image/jpeg" in rule.formats else rule.formats[0]


def _too_large(width: int, height: int, rule: ImageRule) -> bool:
    return max(width, height) > rule.max_side or bool(
        rule.max_pixels and width * height > rule.max_pixels
    )


def _ratio_off(info: Info, rule: ImageRule) -> bool:
    if not rule.ratio or not info.height:
        return False
    return not rule.ratio[0] - 0.001 <= info.width / info.height <= rule.ratio[1] + 0.001


def prepare_image(path: Path, alt: str, rule: ImageRule, folder: Path) -> Prepared:
    """Return the file itself if it is fine, or a converted copy in ``folder``."""
    info = inspect(path)
    changes = image_changes(info, rule)
    if not changes:
        return Prepared(path, info, alt)
    with Image.open(path) as opened:
        source_format = MIME.get(opened.format or "")
        image: Image.Image = ImageOps.exif_transpose(opened)
        icc = opened.info.get("icc_profile")
        transparent = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
        image = image.convert("RGBA" if transparent else "RGB")

    if _ratio_off(info, rule) and rule.ratio:
        image = _pad(image, rule.ratio)
    scale = min(1.0, rule.max_side / max(image.size))
    if rule.max_pixels:
        scale = min(scale, (rule.max_pixels / (image.width * image.height)) ** 0.5)
    if scale < 1:
        image = _resize(image, scale)

    # Keep PNG when it fits: it suits screenshots and keeps transparency.
    if source_format == "image/png" and "image/png" in rule.formats:
        data = _encode(image, "PNG", icc)
        if len(data) <= rule.max_bytes:
            return _write(data, "image/png", path, alt, folder, changes)
    if image.mode == "RGBA":
        white = Image.new("RGB", image.size, "white")
        white.paste(image, mask=image.getchannel("A"))
        image = white
    target = _target(rule)
    encoder = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[target]
    while True:
        for quality in (92, 85, 75):
            data = _encode(image, encoder, icc, quality)
            if len(data) <= rule.max_bytes:
                return _write(data, target, path, alt, folder, changes)
        image = _resize(image, 0.8)


def _resize(image: Image.Image, scale: float) -> Image.Image:
    size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _pad(image: Image.Image, ratio: tuple[float, float]) -> Image.Image:
    low, high = ratio
    current = image.width / image.height
    if current < low:
        size = (round(image.height * low), image.height)
    else:
        size = (image.width, round(image.width / high))
    background = Image.new("RGB", size, "white")
    offset = ((size[0] - image.width) // 2, (size[1] - image.height) // 2)
    background.paste(image, offset, image if image.mode == "RGBA" else None)
    return background


def _encode(image: Image.Image, encoder: str, icc: bytes | None, quality: int = 92) -> bytes:
    out = BytesIO()
    if encoder == "PNG":
        image.save(out, "PNG", optimize=True, icc_profile=icc)
    else:
        image.save(out, encoder, quality=quality, icc_profile=icc)
    return out.getvalue()


def _write(
    data: bytes, mime: str, original: Path, alt: str, folder: Path, changes: list[str]
) -> Prepared:
    name = hashlib.sha256(data).hexdigest()[:12]
    path = folder / f"{original.stem[:40]}-{name}{EXTENSION[mime]}"
    path.write_bytes(data)
    return Prepared(path, inspect(path), alt, tuple(changes))


def video_problem(info: Info, rule: VideoRule) -> str | None:
    if info.size > rule.max_bytes:
        return f"is {info.size / MB:.0f} MB; the limit is {rule.max_bytes / MB:g} MB"
    if info.seconds and rule.max_seconds and info.seconds > rule.max_seconds + 0.5:
        return f"lasts {_length(info.seconds)}; the limit is {_length(rule.max_seconds)}"
    if info.seconds and info.seconds < rule.min_seconds:
        return f"lasts {info.seconds:.1f} seconds; the minimum is {rule.min_seconds:g}"
    return None


def _length(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"


def can_convert_video() -> bool:
    return shutil.which("ffmpeg") is not None


def prepare_video(path: Path, alt: str, rule: VideoRule, folder: Path) -> Prepared:
    info = inspect(path)
    if info.mime in rule.formats:
        return Prepared(path, info, alt)
    if not can_convert_video():
        raise UsageProblem(
            f"{path.name} needs converting to MP4.", "Install ffmpeg, or export it as MP4."
        )
    target = folder / f"{path.stem[:40]}-{fingerprint(path)[:12]}.mp4"
    command = [
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(path.resolve()),
        "-map_metadata", "-1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1", "-c:a", "aac",
        "-movflags", "+faststart", str(target),
    ]  # fmt: skip
    result = subprocess.run(  # noqa: S603  a fixed program, with no shell
        command, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise UsageProblem(f"ffmpeg could not convert {path.name}.", "Export it as MP4 instead.")
    return Prepared(target, inspect(target), alt, ("convert to MP4",))


def work_folder() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="valid-social-")
