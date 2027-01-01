"""Counting text the way each platform does, and splitting it into threads."""

from __future__ import annotations

import unicodedata
from collections.abc import Callable

import regex

Counter = Callable[[str], int]

URL = regex.compile(r"https?://[^\s<>\"'“”]+", regex.IGNORECASE)
_TRAILING = ".,;:!?…'\"”’"
# X also turns bare domains into links. This covers common endings, not all of them.
_BARE_DOMAIN = regex.compile(
    r"(?<![\w@/.\-])(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+"
    r"(?:com|org|net|io|dev|app|co|ai|me|edu|gov|info|biz|xyz|tech|blog|shop|site|online"
    r"|uk|us|de|fr|es|it|nl|ng|ca|au|in|eu|social|so|sh|gg|tv|fm|ly|to)\b(?:/[^\s<>\"]*)?",
    regex.IGNORECASE,
)
_EMOJI = regex.compile(
    r"\p{Emoji_Presentation}|\p{Regional_Indicator}|\p{Extended_Pictographic}\uFE0F"
    r"|[#*0-9]\uFE0F?\u20E3|\p{Extended_Pictographic}\u200D"
)
_REMOTE_MENTION = regex.compile(r"(@\w[\w.\-]*)@[\w\-]+(?:\.[\w\-]+)+")
HASHTAG = regex.compile(r"(?<![\w&/#])#(?!\d+\b)(\w+)")


def graphemes(text: str) -> list[str]:
    return regex.findall(r"\X", text)


def find_urls(text: str) -> list[tuple[int, int, str]]:
    """Links with a scheme, without the punctuation that follows them."""
    found = []
    for match in URL.finditer(text):
        url = match.group()
        while url and (
            url[-1] in _TRAILING or (url[-1] == ")" and url.count("(") < url.count(")"))
        ):
            url = url[:-1]
        if len(url) > len("https://"):
            found.append((match.start(), match.start() + len(url), url))
    return found


def count_graphemes(text: str) -> int:
    return len(graphemes(text))


def count_characters(text: str) -> int:
    return len(text)


def _replace_urls(text: str, width: int) -> tuple[str, int]:
    """Remove links, returning what is left and what the links count as."""
    spans = find_urls(text)
    for start, end, _ in reversed(spans):
        text = text[:start] + text[end:]
    return text, width * len(spans)


def count_mastodon(text: str, url_width: int = 23) -> int:
    """Links have a fixed width and the server part of a mention is free."""
    rest, total = _replace_urls(text, url_width)
    return total + count_graphemes(_REMOTE_MENTION.sub(r"\1", rest))


def count_x(text: str) -> int:
    """X's weighted count: links 23, emoji 2, most non-Latin characters 2."""
    rest, total = _replace_urls(unicodedata.normalize("NFC", text), 23)
    bare = _BARE_DOMAIN.findall(rest)
    total += 23 * len(bare)
    rest = _BARE_DOMAIN.sub("", rest)
    for cluster in graphemes(rest):
        if _EMOJI.search(cluster):
            total += 2
        else:
            total += sum(1 if _light(ord(ch)) else 2 for ch in cluster)
    return total


def _light(code: int) -> bool:
    return code <= 4351 or 8192 <= code <= 8205 or 8208 <= code <= 8223 or 8242 <= code <= 8247


def x_has_link(text: str) -> bool:
    return bool(find_urls(text) or _BARE_DOMAIN.search(text))


def count_threads(text: str) -> int:
    """Threads counts each emoji as its number of UTF-8 bytes."""
    return sum(len(c.encode()) if _EMOJI.search(c) else len(c) for c in graphemes(text))


def hashtags(text: str) -> list[str]:
    return [m.group(1) for m in HASHTAG.finditer(text)]


def split_text(text: str, limit: int, count: Counter) -> list[str]:
    """Split into pieces that fit, preferring paragraph, then sentence, then word breaks."""
    pieces: list[str] = []
    rest = text.strip()
    while rest and count(rest) > limit:
        cut = _best_cut(rest, limit, count)
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest or not pieces:
        pieces.append(rest)
    return pieces


def _best_cut(text: str, limit: int, count: Counter) -> int:
    breaks = [m.start() for m in regex.finditer(r"\s+", text) if m.start()]
    fitting = []
    for position in breaks:
        if count(text[:position].rstrip()) > limit:
            break
        fitting.append(position)
    if not fitting:  # one enormous word
        size = 0
        for cluster in graphemes(text):
            if size and count(text[: size + len(cluster)]) > limit:
                break
            size += len(cluster)
        return size
    longest = fitting[-1]
    for pattern in (r"\n\s*\n", r"(?<=[.!?…][\"'”’)]?)\s", r"\n"):
        ends = [m.start() for m in regex.finditer(pattern, text[: longest + 2])]
        good = [e for e in ends if longest * 0.5 <= e <= longest]
        if good:
            return int(good[-1])
    return longest
