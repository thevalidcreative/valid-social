"""The content of a post, independent of any platform."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Media:
    """An image or video: a local file, or a public web address."""

    source: str
    alt: str = ""

    @property
    def is_url(self) -> bool:
        return self.source.startswith(("https://", "http://"))

    @property
    def path(self) -> Path:
        return Path(self.source)

    @property
    def name(self) -> str:
        return self.source.rsplit("/", 1)[-1] if self.is_url else self.path.name

    def to_dict(self) -> dict[str, str]:
        return {"source": self.source, "alt": self.alt}


@dataclass(frozen=True)
class Part:
    """One post. A thread has several parts."""

    text: str
    media: tuple[Media, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "media": [m.to_dict() for m in self.media]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Part:
        return cls(data["text"], tuple(Media(**m) for m in data["media"]))


@dataclass(frozen=True)
class Options:
    """Settings only some platforms use."""

    title: str = ""
    privacy: str = "public"
    tags: tuple[str, ...] = ()
    made_for_kids: bool = False
    language: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "privacy": self.privacy,
            "tags": list(self.tags),
            "made_for_kids": self.made_for_kids,
            "language": self.language,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Options:
        return cls(**{**data, "tags": tuple(data.get("tags", ()))})


@dataclass(frozen=True)
class Post:
    """What the person wrote, plus optional versions per platform or account."""

    parts: tuple[Part, ...]
    versions: dict[str, tuple[Part, ...]] = field(default_factory=dict)
    options: Options = field(default_factory=Options)
    split: bool = False

    def parts_for(self, account: str, platform: str) -> tuple[Part, ...]:
        """The version for this account, else its platform, else the main text.

        A version without media of its own keeps the main post's media.
        """
        version = self.versions.get(account) or self.versions.get(platform)
        if not version:
            return self.parts
        if any(p.media for p in version):
            return version
        media = tuple(m for p in self.parts for m in p.media)
        if len(version) == len(self.parts):
            return tuple(Part(v.text, p.media) for v, p in zip(version, self.parts, strict=True))
        return (Part(version[0].text, media), *version[1:])


@dataclass(frozen=True)
class Account:
    """A connected account. Secrets are never held here."""

    name: str
    platform: str
    method: str = "api"  # "api" or "assisted"
    remote_id: str = ""
    handle: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    from_env: bool = False

    @property
    def assisted(self) -> bool:
        return self.method == "assisted"

    @property
    def identity(self) -> str:
        """Stays the same if the account is renamed or removed and added again."""
        return f"{self.platform}:{self.remote_id or self.name}"
