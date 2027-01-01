"""Connecting accounts, and grouping them into named profiles."""

from __future__ import annotations

import re
from contextlib import closing
from dataclasses import replace
from functools import partial
from typing import Annotated, Any

import typer

from .engine import all_accounts, open_session
from .errors import UsageProblem, ValidSocialError
from .http import Http
from .models import Account
from .oauth import authorize
from .platforms import ADAPTERS, ASSISTED_ONLY, get_adapter
from .platforms.base import Setup
from .store import Store
from .ui import UI
from .vault import Credentials, backend

account_app = typer.Typer(help="Connect and manage your accounts.", no_args_is_help=True)
group_app = typer.Typer(
    help="Name a set of accounts, so you can post to all of them at once.", no_args_is_help=True
)
Json = Annotated[bool, typer.Option("--json", help="Print JSON only, and never ask questions.")]
DEFAULT = "default"


def _check_name(name: str) -> str:
    name = name.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise UsageProblem(
            f"'{name}' cannot be used as a name.", "Use letters, numbers and hyphens."
        )
    return name


def find_accounts(store: Store, accounts: dict[str, Account], wanted: list[str]) -> list[Account]:
    """Turn account, profile and platform names into accounts, each once."""
    groups = store.groups()
    found: dict[str, Account] = {}
    for raw in wanted:
        name = raw.strip().lower()
        if name in accounts:
            found[name] = accounts[name]
            continue
        if name in groups:
            for member in groups[name]:
                if member not in accounts:
                    raise UsageProblem(f"The profile '{name}' uses '{member}', which is missing.")
                found[member] = accounts[member]
            continue
        try:
            platform = get_adapter(name).key
        except UsageProblem:
            known = ", ".join([*accounts, *groups]) or "none yet"
            raise UsageProblem(
                f"There is no account, profile or platform called '{raw}'.",
                f"Connected: {known}. Add one with: valid-social account add",
            ) from None
        matching = [a for a in accounts.values() if a.platform == platform]
        if not matching:
            raise UsageProblem(
                f"No {ADAPTERS[platform].label} account is connected.",
                f"Connect one with: valid-social account add {platform}",
            )
        if len(matching) > 1:
            names = ", ".join(a.name for a in matching)
            raise UsageProblem(
                f"You have several {ADAPTERS[platform].label} accounts.", f"Choose from: {names}"
            )
        found[matching[0].name] = matching[0]
    return list(found.values())


def choose_accounts(
    ui: UI | None, store: Store, accounts: dict[str, Account], wanted: list[str]
) -> list[Account]:
    """The accounts asked for, else the default profile, the only account, or a question."""
    if wanted:
        return find_accounts(store, accounts, wanted)
    if not accounts:
        raise UsageProblem(
            "No account is connected yet.", "Connect one with: valid-social account add"
        )
    if DEFAULT in store.groups():
        return find_accounts(store, accounts, [DEFAULT])
    if len(accounts) == 1:
        return list(accounts.values())
    if ui is None or not ui.interactive:
        raise UsageProblem(
            "Say where to post.",
            f"Add --to with one of: {', '.join(accounts)}. Or set a default: "
            "valid-social profile set default NAME NAME",
        )
    names = list(accounts)
    ui.say("Where should it go?")
    for number, name in enumerate(names, 1):
        ui.say(f"  {number}. {name} ({get_adapter(accounts[name].platform).label})")
    answer = ui.ask("Numbers, separated by commas")
    picked = []
    for item in re.split(r"[\s,]+", answer.strip(", ")):
        if item.isdigit() and 1 <= int(item) <= len(names):
            picked.append(names[int(item) - 1])
        else:
            picked.append(item)
    return find_accounts(store, accounts, picked)


@account_app.command("add")
def add(
    platform: Annotated[str | None, typer.Argument(help=f"One of: {', '.join(ADAPTERS)}.")] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Your own name for it, such as 'work-x'.")
    ] = None,
    assisted: Annotated[
        bool, typer.Option("--assisted", help="Prepare posts, but press publish yourself.")
    ] = False,
    browser: Annotated[
        bool, typer.Option("--browser/--no-browser", help="Open the sign-in page for you.")
    ] = True,
) -> None:
    """Connect an account, or connect one again.

    Nothing you type here is shown or logged, and logins go to your system keychain.
    """
    ui, store = UI(), Store()
    try:
        saved = store.accounts()
        name = _check_name(name) if name else None
        if platform is None and name in saved:
            platform = saved[name].platform
        if platform is None:
            if not ui.interactive:
                raise UsageProblem("Which platform?", f"Choose from: {', '.join(ADAPTERS)}")
            for key, item in ADAPTERS.items():
                ui.say(f"  {key:<10} {item.note or item.label}")
            platform = ui.ask("Platform")
        adapter = get_adapter(platform)
        if name is None:
            name = adapter.key
            if name in saved and ui.interactive:
                ui.say(f"You already have an account called '{name}'.")
                name = _check_name(
                    ui.ask("Name for this one (Enter to connect the same one again)", default=name)
                )
        if name in saved and saved[name].platform != adapter.key:
            raise UsageProblem(
                f"'{name}' is already your {get_adapter(saved[name].platform).label} account.",
                "Choose another name with --name.",
            )
        if name in store.groups():
            raise UsageProblem(f"'{name}' is already a profile.", "Choose another name.")

        if assisted or adapter.key in ASSISTED_ONLY:
            if name in saved and not saved[name].assisted:
                raise UsageProblem(
                    f"'{name}' is already connected through the official API.",
                    "Use --name to add an assisted account beside it. For one post, use --assist.",
                )
            account = Account(name, adapter.key, "assisted", handle="")
            store.save_account(account)
            ui.say(f"Added '{name}'. Posts are prepared, and you press publish.", "green")
            return
        if not ui.interactive:
            raise UsageProblem(
                "Connecting an account needs a terminal, so that logins stay out of scripts.",
                "For CI, see 'Scripts and CI' in the README.",
            )
        backend()  # before asking for anything, make sure it can be stored
        _connect(ui, store, name, adapter.key, browser, saved.get(name))
    finally:
        store.close()


def _connect(
    ui: UI, store: Store, name: str, platform: str, browser: bool, before: Account | None
) -> None:
    adapter = get_adapter(platform)
    ui.say(f"\nConnecting {adapter.label}\n", "bold")
    for line in adapter.guide:
        ui.say(line)
    if adapter.note:
        ui.say(adapter.note, "yellow")
    ui.say()
    typed: list[str] = []

    def secret(question: str) -> str:
        typed.append(ui.secret(question))
        return typed[-1]

    http = Http(adapter.label, lambda: typed)
    setup = Setup(
        say=ui.say,
        ask=ui.ask,
        secret=secret,
        authorize=partial(authorize, open_browser=browser, say=ui.say, ask=ui.ask),
        http=http,
    )
    try:
        identity, secrets = adapter.connect(setup)
    finally:
        http.close()
    account = Account(name, adapter.key, "api", identity.id, identity.handle, identity.settings)
    if (
        before
        and before.remote_id
        and before.identity != account.identity
        and not ui.confirm(
            f"'{name}' was {before.handle}. Replace it with {account.handle}?", default=False
        )
    ):
        raise UsageProblem("Nothing was changed.", "Use --name to add it beside the other one.")
    creds = Credentials(name)
    for field, value in secrets.items():
        creds.set(field, value)
    store.save_account(account)
    ui.say(f"\nConnected {identity.handle or adapter.label} as '{name}'.", "green")
    ui.say(f'Try it safely: valid-social post "Hello" --to {name} --dry-run')


def login(
    platform: Annotated[str, typer.Option("--platform", "-p", help="Platform to connect.")],
) -> None:
    """Older name for 'account add'."""
    add(platform=platform, name=None, assisted=False, browser=True)


@account_app.command("list")
def list_(as_json: Json = False) -> None:
    """List connected accounts."""
    ui = UI(as_json)
    with closing(Store()) as store:
        accounts = all_accounts(store)
        rows = []
        for a in accounts.values():
            how = "assisted" if a.assisted else "from environment" if a.from_env else "official API"
            rows.append([a.name, get_adapter(a.platform).label, a.handle, how])
        ui.data(
            {
                "ok": True,
                "accounts": [
                    {"name": a.name, "platform": a.platform, "handle": a.handle,
                     "assisted": a.assisted, "from_environment": a.from_env}
                    for a in accounts.values()
                ],
            }
        )  # fmt: skip
        if rows:
            ui.table(["Name", "Platform", "Handle", "How"], rows)
        else:
            ui.say("No accounts yet. Connect one with: valid-social account add")


@account_app.command("check")
def check(
    names: Annotated[list[str] | None, typer.Argument(help="Leave out to check all.")] = None,
    as_json: Json = False,
) -> int:
    """Sign in to each account to confirm it still works. Publishes nothing."""
    ui, store = UI(as_json), Store()
    try:
        accounts = all_accounts(store)
        chosen = find_accounts(store, accounts, names) if names else list(accounts.values())
        if not chosen:
            raise UsageProblem("No accounts yet.", "Connect one with: valid-social account add")
        results: list[dict[str, Any]] = []
        for account in chosen:
            entry: dict[str, Any] = {"name": account.name, "ok": True, "detail": account.handle}
            results.append(entry)
            if account.assisted:
                entry["detail"] = "assisted, so there is no login to check"
            else:
                session = None
                try:
                    session = open_session(account)
                    found = get_adapter(account.platform).verify(session)
                    entry["detail"] = found.handle
                    if not account.from_env:
                        # Also picks up a changed handle or new server limits.
                        settings = {**account.settings, **found.settings}
                        store.save_account(replace(account, handle=found.handle, settings=settings))
                except ValidSocialError as exc:
                    entry.update(ok=False, detail=exc.message, hint=exc.hint)
                finally:
                    if session:
                        session.http.close()
            word = "OK" if entry["ok"] else "Problem"
            ui.say(f"{word}: {account.name}. {entry['detail']}", None if entry["ok"] else "red")
            if entry.get("hint"):
                ui.say(f"  {entry['hint']}")
        ok = all(r["ok"] for r in results)
        ui.data({"ok": ok, "accounts": results})
        return 0 if ok else 1
    finally:
        store.close()


@account_app.command("remove")
def remove(
    name: Annotated[str, typer.Argument(help="The account's name.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask to confirm.")] = False,
    as_json: Json = False,
) -> None:
    """Forget an account and delete its login from the keychain."""
    ui, store = UI(as_json), Store()
    try:
        account = store.accounts().get(name.lower())
        if account is None:
            raise UsageProblem(f"There is no saved account called '{name}'.")
        if not yes:
            if not ui.interactive:
                raise UsageProblem("This needs a yes, and no one can be asked here.", "Add --yes.")
            if not ui.confirm(f"Remove '{account.name}'?"):
                raise typer.Abort
        if not account.assisted:
            Credentials(account.name).delete(get_adapter(account.platform).secret_fields)
        store.delete_account(account.name)
        ui.say(f"Removed '{account.name}'. To withdraw access fully, also remove the app in the "
               "platform's own settings.")  # fmt: skip
        ui.data({"ok": True, "removed": account.name})
    finally:
        store.close()


@group_app.command("set")
def group_set(
    name: Annotated[str, typer.Argument(help="Its name. 'default' is used when --to is left out.")],
    members: Annotated[list[str], typer.Argument(help="Accounts in it.")],
    as_json: Json = False,
) -> None:
    """Create or replace a profile: a named set of accounts."""
    ui, store = UI(as_json), Store()
    try:
        name = _check_name(name)
        accounts = all_accounts(store)
        if name in accounts or name in ADAPTERS:
            raise UsageProblem(f"'{name}' is already an account or platform.", "Choose another.")
        chosen = [a.name for a in find_accounts(store, accounts, members)]
        store.save_group(name, chosen)
        ui.say(f"'{name}' is now: {', '.join(chosen)}", "green")
        ui.data({"ok": True, "name": name, "accounts": chosen})
    finally:
        store.close()


@group_app.command("list")
def group_list(as_json: Json = False) -> None:
    """List profiles."""
    ui = UI(as_json)
    with closing(Store()) as store:
        groups = store.groups()
        ui.data({"ok": True, "profiles": groups})
        if groups:
            ui.table(["Profile", "Accounts"], [[k, ", ".join(v)] for k, v in groups.items()])
        else:
            ui.say("No profiles yet. Create one with: valid-social profile set default NAME NAME")


@group_app.command("remove")
def group_remove(
    name: Annotated[str, typer.Argument(help="The profile's name.")], as_json: Json = False
) -> None:
    """Delete a profile. Its accounts stay connected."""
    ui, store = UI(as_json), Store()
    try:
        if name.lower() not in store.groups():
            raise UsageProblem(f"There is no profile called '{name}'.")
        store.save_group(name.lower(), [])
        ui.say(f"Removed the profile '{name}'.")
        ui.data({"ok": True, "removed": name.lower()})
    finally:
        store.close()
