"""Assisted mode: everything is prepared, and the person presses publish."""

from __future__ import annotations

import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

from .checks import prepare
from .engine import all_accounts
from .models import Account
from .paths import data_dir
from .platforms import get_adapter
from .store import Delivery, Store
from .ui import UI

_CLIPBOARDS = {
    "darwin": (["pbcopy"],),
    "win32": (["clip"],),
}
_LINUX = (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"])


def copy_text(text: str) -> bool:
    """Put text on the clipboard with whatever the system provides."""
    for command in _CLIPBOARDS.get(sys.platform, _LINUX):
        program = shutil.which(command[0])
        if program is None:
            continue
        # Windows' clip reads UTF-16 when it starts with a byte order mark.
        data = text.encode("utf-16" if sys.platform == "win32" else "utf-8")
        try:
            subprocess.run(  # noqa: S603  a fixed program, with no shell
                [program, *command[1:]],
                input=data,
                check=True,
                timeout=10,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def ready_folder(post_id: int) -> Path:
    """Where the person finds the files. Visible, unlike a temporary folder."""
    return data_dir() / "ready-to-post" / f"post-{post_id}"


def walk_through(ui: UI, store: Store, d: Delivery) -> Delivery:
    """Hand over each part in turn and record what the person says happened."""
    adapter = get_adapter(d.platform)
    account = all_accounts(store).get(d.account) or Account(d.account, d.platform, "assisted")
    limits = adapter.limits_for(account)
    ui.say()
    ui.say(f"{adapter.label} as '{d.account}' (assisted)", "bold")
    for index in range(len(d.done), len(d.parts)):
        part = d.parts[index]
        if len(d.parts) > 1:
            ui.say(f"Part {index + 1} of {len(d.parts)}, as a reply to the one before.")
        if part.media:
            folder = ready_folder(d.post_id) / f"{d.account}-{index + 1}"
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            for number, item in enumerate(prepare(part, limits, folder), 1):
                target = folder / f"{number}-{item.path.name}"
                if item.path.parent == folder:
                    item.path.rename(target)
                else:
                    shutil.copyfile(item.path, target)
                if item.alt:
                    ui.say(f"  Alt text for file {number}: {item.alt}")
            ui.say(f"  Files to add: {folder}")
        if part.text:
            if copy_text(part.text):
                ui.say("  The text is on your clipboard, ready to paste.")
            else:
                ui.say("  Copy this text:")
                ui.say(part.text)
        url = adapter.compose_url(account, part.text)
        ui.say(f"  Opening {url.split('?')[0]}")
        webbrowser.open(url)
        if not ui.confirm("  Did you publish it?"):
            store.update(
                d.id,
                status="needs_you",
                hint=f"Continue when you are ready: valid-social publish {d.post_id}",
            )
            return store.delivery(d.id)
        link = ui.ask("  Its link, if you want it in your history (Enter to skip)", default="")
        d.done.append({"id": "", "url": link if link.startswith("https://") else ""})
        store.update(d.id, done=d.done, url=d.done[0]["url"])
    store.update(d.id, status="published", error=None, hint=None)
    shutil.rmtree(ready_folder(d.post_id), ignore_errors=True)
    return store.delivery(d.id)
