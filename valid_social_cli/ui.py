"""Everything printed or asked, in a terminal or out of one."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

from .checks import Rendered
from .errors import UsageProblem
from .store import Delivery
from .when import local

# status: (symbol, plain symbol, style, words)
STATUS = {
    "published": ("✓", "OK", "green", "Published"),
    "failed": ("✗", "X", "red", "Failed"),
    "uncertain": ("?", "?", "yellow", "Unclear"),
    "waiting": ("•", "-", "cyan", "Waiting"),
    "sending": ("•", "-", "cyan", "Publishing"),
    "needs_you": ("→", ">", "yellow", "Needs you"),
    "missed": ("!", "!", "yellow", "Missed"),
    "cancelled": ("-", "-", "dim", "Cancelled"),
}


class UI:
    """Created for each command, so it sees the current streams and options."""

    def __init__(self, as_json: bool = False) -> None:
        self.json = as_json
        self.out = Console(highlight=False, soft_wrap=True)
        self.err = Console(highlight=False, soft_wrap=True, stderr=True)
        try:
            "✓→•".encode(self.out.encoding)
            self.plain = False
        except (UnicodeEncodeError, LookupError):
            self.plain = True

    @property
    def interactive(self) -> bool:
        return not self.json and sys.stdin.isatty() and sys.stdout.isatty()

    def say(self, text: str = "", style: str | None = None) -> None:
        """Plain text. Square brackets in posts must never be read as markup."""
        if not self.json:
            self.out.print(Text(self._safe(text), style=style or ""))

    def note(self, text: str) -> None:
        self.err.print(Text(self._safe(text), style="dim"))

    def data(self, value: Any) -> None:
        """The one JSON document a --json command prints. Ignored otherwise."""
        if not self.json:
            return
        sys.stdout.write(json.dumps(value, ensure_ascii=True, indent=2) + "\n")

    def error(self, message: str, hint: str | None, code: str, **extra: Any) -> None:
        if self.json:
            self.data(
                {"ok": False, "error": {"code": code, "message": message, "hint": hint}, **extra}
            )
            return
        self.err.print(Text.assemble(("Error: ", "bold red"), self._safe(message)))
        if hint:
            self.err.print(Text(self._safe(hint)))

    def _safe(self, text: str) -> str:
        """Drop control characters, and what this terminal cannot show."""
        text = "".join(c for c in text if c in "\n\t" or c.isprintable() or c in "\u200d\ufe0f")
        if not self.plain:
            return text
        for symbol, ascii_symbol in (("…", "..."), ("’", "'"), ("→", "->"), ("•", "-")):
            text = text.replace(symbol, ascii_symbol)
        encoding = self.out.encoding or "ascii"
        return text.encode(encoding, "replace").decode(encoding)

    # Questions

    def ask(self, question: str, default: str | None = None) -> str:
        self._need_terminal()
        suffix = f" [{default}]" if default else ""
        while True:
            self.out.print(Text(f"{question}{suffix}: "), end="")
            answer = input().strip()
            if answer or default is not None:
                return answer or default or ""

    def secret(self, question: str) -> str:
        self._need_terminal()
        import getpass

        while True:
            answer = getpass.getpass(f"{question} (hidden while you type): ").strip()
            if answer:
                return answer

    def confirm(self, question: str, default: bool = False) -> bool:
        self._need_terminal()
        self.out.print(Text(f"{question} [{'Y/n' if default else 'y/N'}]: "), end="")
        answer = input().strip().lower()
        return answer.startswith("y") if answer else default

    def _need_terminal(self) -> None:
        if not self.interactive:
            raise UsageProblem("This needs an answer, but no one can be asked here.")

    # Progress

    @contextmanager
    def progress(self) -> Iterator[Callable[[str, str], None]]:
        """Live status in a terminal. Elsewhere only the results are printed."""
        if self.json or not self.err.is_terminal:
            yield lambda account, text: None
            return
        with self.err.status("Starting", spinner="line" if self.plain else "dots") as status:
            yield lambda account, text: status.update(Text(self._safe(f"{account}: {text}")))

    # Posts

    def preview(self, rendered: Sequence[Rendered]) -> None:
        for r in rendered:
            self.say()
            how = " (assisted)" if r.account.assisted else ""
            handle = f" {r.account.handle}" if r.account.handle else ""
            self.say(f"{r.adapter.label}{handle} as '{r.account.name}'{how}", "bold")
            for number, (part, (size, limit)) in enumerate(zip(r.parts, r.counts, strict=True), 1):
                part_name = f"Part {number} of {len(r.parts)}, " if len(r.parts) > 1 else ""
                self.say(f"  {part_name}{size:,} of {limit:,} characters", "dim")
                for line in part.text.splitlines():
                    self.say(f"  | {line}")
                for item in part.media:
                    self.say(f"  + {item.name}" + (f" - {item.alt}" if item.alt else ""))
            for note in r.notes:
                self.say(f"  Will change {note}", "cyan")
            for p in r.problems:
                word, style = ("Problem", "red") if p.blocking else ("Note", "yellow")
                self.say(f"  {word}: {p.message}", style)
                if p.hint:
                    self.say(f"    {p.hint}")
        self.say()

    def results(self, deliveries: Sequence[Delivery]) -> None:
        for d in deliveries:
            symbol, plain, style, words = STATUS[d.status]
            line = Text(f"{plain if self.plain else symbol} ", style=style)
            line.append(f"{d.account}: {words}", style=style)
            if 0 < len(d.done) < len(d.parts):
                line.append(f" ({len(d.done)} of {len(d.parts)} parts are live)")
            if d.url:
                line.append(f"  {d.url}")
            if not self.json:
                self.out.print(line)
            if d.error:
                self.say(f"    {d.error}")
            if d.retry_at and d.status in ("waiting", "uncertain"):
                self.say(f"    Will try again at {local(d.retry_at)}.")
            elif d.hint and d.status != "published":
                self.say(f"    {d.hint}")

    def table(self, columns: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
        if self.json:
            return
        table = Table(box=None, pad_edge=False, header_style="bold")
        for column in columns:
            table.add_column(column, overflow="fold")
        for row in rows:
            table.add_row(*(Text(self._safe(cell)) for cell in row))
        self.out.print(table, soft_wrap=False)


def status_words(d: Delivery) -> str:
    return STATUS[d.status][3]
