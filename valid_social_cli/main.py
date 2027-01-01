"""The command line."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from . import __version__, assisted, checks
from . import accounts as account_commands
from .accounts import choose_accounts
from .content import PRIVACY, Draft, privacy, read_csv, read_markdown, split_parts
from .engine import Publisher, all_accounts, open_session
from .errors import UsageProblem, ValidSocialError
from .media import can_convert_video, inspect, prepare_image, prepare_video
from .models import Account, Media, Options, Part, Post
from .paths import data_dir
from .platforms import ADAPTERS, ASSISTED_ONLY, get_adapter
from .store import Delivery, Store, now
from .ui import UI, status_words
from .vault import backend
from .when import local, parse_when

OK, FAILED, BAD_INPUT, PARTLY, UNCLEAR = 0, 1, 2, 3, 4
WATCH_SECONDS = 30

Json = Annotated[bool, typer.Option("--json", help="Print JSON only, and never ask questions.")]
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Publish without asking to confirm.")]
DryRun = Annotated[
    bool, typer.Option("--dry-run", help="Show what would happen. Publishes and saves nothing.")
]
PostId = Annotated[int, typer.Argument(help="The post's number, from 'history' or 'queue'.")]
TimeZone = Annotated[
    str | None, typer.Option("--tz", help="Time zone for --at, such as Africa/Lagos.")
]


class App(typer.Typer):
    """A Typer app whose every failure is explained, as text or as JSON."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        sys.exit(run_command(sys.argv[1:]))


def run_command(argv: Sequence[str]) -> int:
    """Run one command line and return its exit code."""
    ui = UI("--json" in argv)
    try:
        result = typer.main.get_command(app).main(
            args=list(argv), prog_name="valid-social", standalone_mode=False
        )
        return result if isinstance(result, int) else OK
    except ValidSocialError as exc:
        ui.error(exc.message, exc.hint, exc.code)
        return exc.exit_code
    except (KeyboardInterrupt, EOFError, typer.Abort):
        if ui.json:
            ui.error("Stopped.", None, "stopped")
        else:
            ui.note("\nStopped.")
        return 130
    except BrokenPipeError:
        sys.stderr.close()
        return FAILED
    except Exception as exc:
        # Typer's own usage errors. Anything else is a bug and should be seen.
        if not hasattr(exc, "format_message"):
            raise
        context = getattr(exc, "ctx", None)
        command = context.command_path if context else "valid-social"
        ui.error(exc.format_message(), f"See: {command} --help", "invalid")
        return BAD_INPUT


app = App(
    name="valid-social",
    help="Publish your own posts to several social platforms, through their official APIs.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(account_commands.account_app, name="account")
app.add_typer(account_commands.group_app, name="profile")
app.command("login", hidden=True)(account_commands.login)


def _version(value: bool) -> None:
    if value:
        typer.echo(f"valid-social {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show the version.")
    ] = False,
) -> None:
    """Publish your own posts to several social platforms, through their official APIs."""


# Writing


@app.command()
def post(
    text: Annotated[
        str | None, typer.Argument(help="What to say. Use - to read it from a pipe.")
    ] = None,
    caption: Annotated[str | None, typer.Option("--caption", "-c", help="Same as TEXT.")] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="Read the post from a Markdown file.")
    ] = None,
    to: Annotated[
        list[str] | None,
        typer.Option("--to", "-t", help="Account, profile or platform. Repeat for more."),
    ] = None,
    platform: Annotated[list[str] | None, typer.Option("--platform", "-p", hidden=True)] = None,
    media: Annotated[
        list[str] | None, typer.Option("--media", "-m", help="Image or video. Repeat for more.")
    ] = None,
    alt: Annotated[
        list[str] | None,
        typer.Option("--alt", help="Description for each --media, in the same order."),
    ] = None,
    version: Annotated[
        list[str] | None,
        typer.Option("--for", help='Different text for one: --for x="Shorter text"'),
    ] = None,
    split: Annotated[
        bool, typer.Option("--split", help="Turn text that is too long into a thread.")
    ] = False,
    title: Annotated[str, typer.Option("--title", help="Title, for YouTube.")] = "",
    privacy_: Annotated[
        str | None, typer.Option("--privacy", help=f"{', '.join(PRIVACY)} (YouTube, Mastodon).")
    ] = None,
    at: Annotated[
        str | None,
        typer.Option("--at", help='Publish later: "2027-01-05 09:00", "tomorrow 09:00", "+2h".'),
    ] = None,
    tz: TimeZone = None,
    draft: Annotated[bool, typer.Option("--draft", help="Save it without publishing.")] = False,
    assist: Annotated[
        bool, typer.Option("--assist", help="Prepare everything, and press publish yourself.")
    ] = False,
    again: Annotated[
        bool, typer.Option("--again", help="Allow posting the same content a second time.")
    ] = False,
    dry_run: DryRun = False,
    yes: Yes = False,
    as_json: Json = False,
) -> int:
    """Write a post and publish it now, later, or as a draft.

    Separate the parts of a thread with a line containing only ---
    """
    ui = UI(as_json)
    if sum(x is not None for x in (text, caption, file)) > 1:
        raise UsageProblem("Give the text once: as TEXT, --caption or --file.")
    if draft and at:
        raise UsageProblem("A draft has no time.", "Use either --draft or --at.")
    with_store = Store()
    try:
        accounts = all_accounts(with_store)
        loaded = read_markdown(file) if file else None
        wanted = [*(to or []), *(platform or [])] or (loaded.to if loaded else [])
        when = at or (loaded.at if loaded and not draft else None)
        due = parse_when(when, tz or (loaded.tz if loaded else None)) if when else None
        chosen = choose_accounts(ui, with_store, accounts, wanted)
        if assist:
            chosen = [replace(a, method="assisted") for a in chosen]

        if loaded:
            written = loaded.post
        else:
            body = text if text is not None else caption
            if body == "-":
                body = sys.stdin.read()
            if body is None and not media:
                if not ui.interactive:
                    raise UsageProblem(
                        "There is nothing to post.", 'Add text: valid-social post "Hi"'
                    )
                body, media = _write(ui)
            written = Post(split_parts((body or "").replace("\r\n", "\n")) or (Part(""),))
        written = _with_options(
            written, media or [], alt or [], version or [], accounts, title, privacy_, split
        )
        rendered = [checks.render(written, a) for a in chosen]
        return _submit(
            ui, with_store, rendered, written.options,
            draft=draft, due=due, again=again, dry_run=dry_run, yes=yes,
        )  # fmt: skip
    finally:
        with_store.close()


def _write(ui: UI) -> tuple[str, list[str]]:
    ui.say("Write your post. Put END on its own line when you have finished.")
    lines: list[str] = []
    while (line := input("> ")).strip().upper() != "END":
        lines.append(line)
    media = []
    while path := ui.ask("Image or video to add (Enter for none)", default=""):
        cleaned = str(Path(path.strip("'\"")).expanduser())
        try:
            inspect(Path(cleaned))
            media.append(cleaned)
        except UsageProblem as exc:
            ui.say(f"{exc.message} {exc.hint or ''}", "yellow")
    return "\n".join(lines), media


def _with_options(
    written: Post,
    media: list[str],
    alts: list[str],
    versions: list[str],
    accounts: dict[str, Account],
    title: str,
    privacy_: str | None,
    split: bool,
) -> Post:
    if len(alts) > len(media):
        raise UsageProblem("There are more --alt descriptions than --media files.")
    items = tuple(
        Media(
            source if "://" in source else str(Path(source).expanduser().resolve()),
            alts[i] if i < len(alts) else "",
        )
        for i, source in enumerate(media)
    )
    first = written.parts[0]
    parts = (Part(first.text, first.media + items), *written.parts[1:])
    found = dict(written.versions)
    for entry in versions:
        name, equals, text = entry.partition("=")
        if not equals:
            raise UsageProblem(f"'{entry}' needs a name and text.", 'Use: --for x="Shorter text"')
        found[name.strip().lower()] = split_parts(text)
    known = {*accounts, *ADAPTERS}
    for name in found:
        if name not in known:
            raise UsageProblem(
                f"There is no account or platform called '{name}' to write a version for.",
                f"Available: {', '.join(sorted(known))}.",
            )
    options = replace(
        written.options,
        title=title or written.options.title,
        privacy=privacy(privacy_) if privacy_ else written.options.privacy,
    )
    return Post(parts, found, options, split or written.split)


def _rendered_json(r: checks.Rendered) -> dict[str, Any]:
    return {
        "account": r.account.name,
        "platform": r.account.platform,
        "assisted": r.account.assisted,
        "ok": not r.blocked,
        "parts": [
            {"text": p.text, "characters": size, "limit": limit,
             "media": [m.to_dict() for m in p.media]}
            for p, (size, limit) in zip(r.parts, r.counts, strict=True)
        ],
        "changes": r.notes,
        "problems": [
            {"message": p.message, "hint": p.hint, "blocking": p.blocking} for p in r.problems
        ],
    }  # fmt: skip


def _submit(
    ui: UI,
    store: Store,
    rendered: list[checks.Rendered],
    options: Options,
    *,
    draft: bool,
    due: datetime | None,
    again: bool,
    dry_run: bool,
    yes: bool,
) -> int:
    blocked = [r.account.name for r in rendered if r.blocked]
    shown = [_rendered_json(r) for r in rendered]
    if blocked or dry_run or not yes:
        ui.preview(rendered)
    if blocked:
        names = ", ".join(blocked)
        if dry_run and ui.json:
            ui.data({"ok": False, "dry_run": True, "accounts": shown})
        else:
            ui.error(
                f"Nothing was published. Fix the problems for: {names}.",
                None,
                "check_failed",
                accounts=shown,
            )
        return BAD_INPUT
    targets = [(r.account, r.parts, checks.fingerprint(r.parts, options)) for r in rendered]
    if dry_run:
        repeats = []
        for account, _, mark in targets:
            if not again and store.find_duplicate(account.identity, mark, None, queued=not draft):
                repeats.append(account.name)
        ui.data({"ok": not repeats, "dry_run": True, "already_posted": repeats, "accounts": shown})
        if repeats:
            ui.say(f"This is already posted or queued on: {', '.join(repeats)}.", "yellow")
        else:
            ui.say("Dry run: everything checks out. Nothing was published.", "green")
        return BAD_INPUT if repeats else OK
    if not draft and not yes:
        _confirm(ui, rendered, due)

    checks.clean_media(store.used_media(), time.time())
    kept = [(a, checks.keep_media(parts), mark) for a, parts, mark in targets]
    post_id = store.add_post(kept, options, draft=draft, due_at=due, again=again)
    if draft:
        ui.say(f"Saved as draft {post_id}. Publish it with: valid-social publish {post_id}")
    elif due:
        ui.say(f"Queued as post {post_id} for {local(due)}.", "green")
        _explain_queue(ui, store)
    else:
        return _publish(ui, store, post_id)
    ui.data(_post_json(store.post(post_id)))
    return OK


def _confirm(ui: UI, rendered: list[checks.Rendered], due: datetime | None) -> None:
    if not ui.interactive:
        raise UsageProblem(
            "Publishing needs a yes, and no one can be asked here.",
            "Add --yes to publish, or --dry-run to only check.",
        )
    names = ", ".join(r.account.name for r in rendered)
    when = f" at {local(due)}" if due else " now"
    if not ui.confirm(f"Publish to {names}{when}?"):
        raise typer.Abort


def _explain_queue(ui: UI, store: Store) -> None:
    last = store.get_meta("last_run")
    recent = last and (now() - datetime.fromisoformat(last)).total_seconds() < 900
    if not recent:
        ui.say(
            "Queued posts go out only while 'valid-social run --watch' is running on this "
            "computer, or a system schedule calls 'valid-social run'. Neither has run in the "
            "last 15 minutes. See: valid-social run --help",
            "yellow",
        )


def _publish(ui: UI, store: Store, post_id: int, only: Sequence[str] = ("waiting",)) -> int:
    """Publish a post's deliveries that are in the given states, and report."""
    with Publisher(store) as publisher:
        publisher.recover()
        chosen = [d for d in store.post(post_id) if d.status in only]
        if not chosen:
            raise UsageProblem(
                f"Nothing in post {post_id} can be published this way.",
                f"See its state with: valid-social show {post_id}",
            )
        for d in chosen:
            if d.assisted and ui.interactive:
                continue
            with ui.progress() as progress:
                publisher.progress = progress
                publisher.publish(d)
    for d in chosen:
        if d.assisted and ui.interactive:
            assisted.walk_through(ui, store, d)
    ids = {d.id for d in chosen}
    done = [d for d in store.post(post_id) if d.id in ids]
    ui.say()
    ui.results(done)
    code = _exit_code(done)
    ui.data({"ok": code == OK, **_post_json(store.post(post_id))})
    return code


def _exit_code(deliveries: list[Delivery]) -> int:
    statuses = {d.status for d in deliveries}
    if "uncertain" in statuses:
        return UNCLEAR
    bad = statuses & {"failed", "missed"}
    if not bad:
        return OK
    return PARTLY if statuses - bad or any(d.done for d in deliveries) else FAILED


def _post_json(deliveries: list[Delivery]) -> dict[str, Any]:
    first = deliveries[0]
    return {
        "id": first.post_id,
        "draft": first.draft,
        "due_at": first.due_at,
        "text": first.parts[0].text,
        "deliveries": [d.to_dict() for d in deliveries],
    }


@app.command("import")
def import_(
    source: Annotated[Path, typer.Argument(help="A CSV file, or a folder of Markdown files.")],
    to: Annotated[
        list[str] | None, typer.Option("--to", "-t", help="Accounts for posts that name none.")
    ] = None,
    draft: Annotated[bool, typer.Option("--draft", help="Save all as drafts.")] = False,
    skip_invalid: Annotated[
        bool,
        typer.Option("--skip-invalid", help="Import the good ones even if some have problems."),
    ] = False,
    dry_run: DryRun = False,
    yes: Yes = False,
    as_json: Json = False,
) -> int:
    """Add many posts at once: queued if they have a time, otherwise as drafts.

    Nothing is imported unless every post passes the checks. Importing the same
    file again skips the posts that are already there.
    """
    ui = UI(as_json)
    store = Store()
    try:
        accounts = all_accounts(store)
        report: list[dict[str, Any]] = []
        good: list[tuple[str, list[checks.Rendered], Options, datetime | None]] = []
        for name, load in _sources(source):
            try:
                item = load()
                chosen = choose_accounts(None, store, accounts, item.to or to or [])
                rendered = [
                    checks.render(
                        _with_options(item.post, [], [], [], accounts, "", None, False), a
                    )
                    for a in chosen
                ]
                problems = [
                    f"{r.account.name}: {p.message}"
                    for r in rendered
                    for p in r.problems
                    if p.blocking
                ]
                if not problems:
                    options = item.post.options
                    # Checked before the time, which may have passed since the first import.
                    due = None
                    if item.at and not draft and _not_there_yet(store, rendered, options):
                        due = parse_when(item.at, item.tz)
                    good.append((name, rendered, options, due))
            except ValidSocialError as exc:
                problems = [f"{exc.message} {exc.hint or ''}".strip()]
            if problems:
                report.append({"source": name, "result": "invalid", "problems": problems})
                for problem in problems:
                    ui.say(f"{name}: {problem}", "red")
        invalid = len(report)
        if not good and not invalid:
            raise UsageProblem(f"There are no posts in {source}.", "Use a .csv file or .md files.")
        if (invalid and not skip_invalid) or not good:
            ui.error(
                f"Nothing was imported: {invalid} of {invalid + len(good)} posts have problems.",
                "Fix them, or add --skip-invalid to import the rest.",
                "check_failed",
                posts=report,
            )
            return BAD_INPUT
        queued = sum(1 for g in good if g[3])
        ui.say(f"{len(good)} posts pass the checks, {queued} of them to queue.")
        if queued and not dry_run and not yes:
            if not ui.interactive:
                raise UsageProblem(
                    "Queueing needs a yes, and no one can be asked here.", "Add --yes."
                )
            if not ui.confirm(f"Queue {queued} posts to be published?"):
                raise typer.Abort
        for name, rendered, options, due in good:
            report.append({"source": name, **_import_one(store, rendered, options, due, dry_run)})
            entry = report[-1]
            what = {"queued": f"queued for {local(due)}", "draft": "saved as a draft",
                    "already_there": "already there, skipped"}[entry["result"]]  # fmt: skip
            number = f" (post {entry['id']})" if entry.get("id") else ""
            ui.say(f"{name}: {what}{number}")
        if dry_run:
            ui.say("Dry run: nothing was saved.", "green")
        elif queued:
            _explain_queue(ui, store)
        ui.data({"ok": not invalid, "dry_run": dry_run, "posts": report})
        return PARTLY if invalid else OK
    finally:
        store.close()


def _sources(source: Path) -> list[tuple[str, Callable[[], Draft]]]:
    if source.is_dir():
        files = sorted(p for p in source.iterdir() if p.suffix.lower() in (".md", ".markdown"))
        return [(p.name, lambda p=p: read_markdown(p)) for p in files]  # type: ignore[misc]
    if source.suffix.lower() == ".csv":
        return [(d.source, lambda d=d: d) for d in read_csv(source)]  # type: ignore[misc]
    return [(source.name, lambda: read_markdown(source))]


def _not_there_yet(
    store: Store, rendered: list[checks.Rendered], options: Options
) -> list[tuple[checks.Rendered, str]]:
    targets = []
    for r in rendered:
        mark = checks.fingerprint(r.parts, options)
        known = store.deliveries(
            "d.identity = ? AND d.fingerprint = ? AND d.status != 'cancelled'",
            (r.account.identity, mark),
        )
        if not known:
            targets.append((r, mark))
    return targets


def _import_one(
    store: Store,
    rendered: list[checks.Rendered],
    options: Options,
    due: datetime | None,
    dry_run: bool,
) -> dict[str, Any]:
    targets = _not_there_yet(store, rendered, options)
    if not targets:
        return {"result": "already_there"}
    result = "queued" if due else "draft"
    if dry_run:
        return {"result": result}
    kept = [(r.account, checks.keep_media(r.parts), mark) for r, mark in targets]
    post_id = store.add_post(kept, options, draft=due is None, due_at=due, again=False)
    return {"result": result, "id": post_id}


# Queue and history


def _list(ui: UI, deliveries: list[Delivery], *, empty: str) -> None:
    posts: dict[int, list[Delivery]] = {}
    for d in deliveries:
        posts.setdefault(d.post_id, []).append(d)
    ui.data({"ok": True, "posts": [_post_json(ds) for ds in posts.values()]})
    if not posts:
        ui.say(empty)
        return
    rows = []
    for number, group in posts.items():
        for d in group:
            first_line = (d.parts[0].text.splitlines() or [d.parts[0].media[0].name])[0]
            short = first_line[:37] + "..." if len(first_line) > 40 else first_line
            when = d.due_at if d.status in ("waiting", "missed") and d.due_at else d.updated_at
            state = "Draft" if d.draft and d.status == "waiting" else status_words(d)
            rows.append([str(number), local(when), d.account, state, d.url or short])
    ui.table(["Post", "When", "Account", "State", "Post or link"], rows)


@app.command()
def drafts(as_json: Json = False) -> None:
    """List saved drafts."""
    ui = UI(as_json)
    with closing(Store()) as store:
        found = store.deliveries("p.draft = 1 AND d.status = 'waiting'")
        _list(ui, found, empty="No drafts. Save one with: valid-social post --draft")


@app.command()
def queue(as_json: Json = False) -> None:
    """List posts waiting for their time, or for you."""
    ui = UI(as_json)
    with closing(Store()) as store:
        found = store.deliveries(
            "p.draft = 0 AND d.status IN ('waiting', 'needs_you', 'missed', 'uncertain')"
        )
        _list(ui, found, empty="The queue is empty. Add to it with: valid-social post --at ...")
        for number in sorted({d.post_id for d in found if d.status == "waiting" and not d.due_at}):
            ui.say(f"Post {number} was stopped early. Finish: valid-social publish {number}")
        if any(d.status == "waiting" and d.due_at for d in found):
            _explain_queue(ui, store)


@app.command()
def history(
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="How many posts.")] = 20,
    failed: Annotated[bool, typer.Option("--failed", help="Only posts that need a look.")] = False,
    as_json: Json = False,
) -> None:
    """List what was published, with links."""
    ui = UI(as_json)
    with closing(Store()) as store:
        where = (
            "d.status IN ('failed', 'uncertain', 'missed')"
            if failed
            else "d.attempts > 0 OR d.done != '[]'"
        )
        _list(ui, store.deliveries(where, limit=limit), empty="Nothing here yet.")


@app.command()
def show(post_id: PostId, as_json: Json = False) -> None:
    """Show one post in full, with the result for each account."""
    ui = UI(as_json)
    with closing(Store()) as store:
        found = store.post(post_id)
        content = {d.id: [p.to_dict() for p in d.parts] for d in found}
        data = _post_json(found)
        for entry, d in zip(data["deliveries"], found, strict=True):
            entry["parts"] = content[d.id]
        ui.data({"ok": True, **data})
        if found[0].due_at:
            ui.say(f"Due {local(found[0].due_at)}")
        for d in found:
            ui.say()
            ui.results([d])
            for number, part in enumerate(d.parts, 1):
                if len(d.parts) > 1:
                    link = d.done[number - 1].get("url", "") if number <= len(d.done) else ""
                    ui.say(f"  Part {number}  {link}".rstrip(), "dim")
                for line in part.text.splitlines():
                    ui.say(f"  | {line}")
                for item in part.media:
                    ui.say(f"  + {item.name}" + (f" - {item.alt}" if item.alt else ""))


@app.command()
def publish(post_id: PostId, yes: Yes = False, as_json: Json = False) -> int:
    """Publish a draft or queued post now, or finish an assisted one."""
    ui, store = UI(as_json), Store()
    try:
        found = store.post(post_id)
        _agree(ui, yes, f"Publish post {post_id} now to {', '.join(d.account for d in found)}?")
        store.schedule(post_id, None)
        return _publish(ui, store, post_id, ("waiting", "needs_you"))
    finally:
        store.close()


def _agree(ui: UI, yes: bool, question: str) -> None:
    if yes:
        return
    if not ui.interactive:
        raise UsageProblem("This needs a yes, and no one can be asked here.", "Add --yes.")
    if not ui.confirm(question):
        raise typer.Abort


@app.command()
def reschedule(
    post_id: PostId,
    at: Annotated[str, typer.Option("--at", help='Such as "tomorrow 09:00" or "+2h".')],
    tz: TimeZone = None,
    as_json: Json = False,
) -> None:
    """Give a draft, queued or missed post a new time."""
    ui, store = UI(as_json), Store()
    try:
        due = parse_when(at, tz)
        if not any(d.status in ("waiting", "missed") for d in store.post(post_id)):
            raise UsageProblem(f"Post {post_id} is not waiting to be published.")
        store.schedule(post_id, due)
        ui.say(f"Post {post_id} is due {local(due)}.", "green")
        _explain_queue(ui, store)
        ui.data({"ok": True, **_post_json(store.post(post_id))})
    finally:
        store.close()


@app.command()
def cancel(post_id: PostId, as_json: Json = False) -> None:
    """Cancel a draft or queued post. Published posts are not touched."""
    ui, store = UI(as_json), Store()
    try:
        store.post(post_id)
        count = store.cancel(post_id)
        if not count:
            raise UsageProblem(f"Post {post_id} has nothing left to cancel.")
        ui.say(f"Cancelled post {post_id} for {count} account{'s' if count > 1 else ''}.")
        ui.data({"ok": True, **_post_json(store.post(post_id))})
    finally:
        store.close()


@app.command()
def retry(post_id: PostId, as_json: Json = False) -> int:
    """Try again where a post failed. Accounts that already have it are left alone."""
    ui, store = UI(as_json), Store()
    try:
        store.post(post_id)
        return _publish(ui, store, post_id, ("failed", "uncertain"))
    finally:
        store.close()


@app.command()
def resolve(
    post_id: PostId,
    published: Annotated[
        bool | None,
        typer.Option("--published/--not-published", help="What you saw on the platform."),
    ] = None,
    account: Annotated[
        str | None, typer.Option("--account", help="Needed if several are unclear.")
    ] = None,
    url: Annotated[str, typer.Option("--url", help="The link, if it is published.")] = "",
    as_json: Json = False,
) -> None:
    """Say whether an unclear post is live, after looking at the platform."""
    ui, store = UI(as_json), Store()
    try:
        with Publisher(store) as publisher:
            publisher.recover()
        unclear = [
            d
            for d in store.post(post_id)
            if d.status == "uncertain" and account in (None, d.account)
        ]
        if not unclear:
            raise UsageProblem(f"Nothing in post {post_id} is unclear.")
        if len(unclear) > 1:
            names = ", ".join(d.account for d in unclear)
            raise UsageProblem(f"Several are unclear: {names}.", "Choose one with --account.")
        if published is None:
            raise UsageProblem("Is it live?", "Add --published or --not-published.")
        d = unclear[0]
        if published:
            done = [*d.done, {"id": "", "url": url}]
            complete = len(done) == len(d.parts)
            store.update(
                d.id,
                status="published" if complete else "failed",
                done=done,
                checkpoint={},
                url=done[0].get("url"),
                error=None if complete else "The rest of the thread was not published.",
                hint=None if complete else "Publish the remaining parts as a new post.",
                retry_at=None,
            )
        else:
            store.update(
                d.id,
                status="failed",
                checkpoint={},
                error="You confirmed this was not published.",
                hint=f"Publish it with: valid-social retry {post_id}",
                retry_at=None,
            )
        ui.results([store.delivery(d.id)])
        ui.data({"ok": True, **_post_json(store.post(post_id))})
    finally:
        store.close()


@app.command()
def run(
    watch: Annotated[
        bool, typer.Option("--watch", help="Keep running and publish each post on time.")
    ] = False,
    dry_run: DryRun = False,
    as_json: Json = False,
) -> int:
    """Publish queued posts whose time has come.

    Queued posts live on this computer, so something here must be running when
    they are due. Either keep 'valid-social run --watch' open, or have your
    system call 'valid-social run' every few minutes:

    macOS and Linux: run 'crontab -e' and add
    */5 * * * * /full/path/to/valid-social run

    Windows: create a task in Task Scheduler that repeats every 5 minutes.

    A post is published late if the computer was off, but never more than a day
    late. After that it is marked as missed and waits for you.
    """
    ui, store = UI(as_json), Store()
    try:
        if dry_run:
            due = store.due(now())
            _list(ui, due, empty="Nothing is due.")
            return OK
        if watch and ui.json:
            raise UsageProblem("--watch does not work with --json.", "Use 'run --json' repeatedly.")
        if watch:
            ui.say("Publishing posts when they are due. Press Ctrl-C to stop.")
        with Publisher(store) as publisher:
            while True:
                checks.clean_media(store.used_media(), time.time())
                results = publisher.run_due()
                ui.results(results)
                if not watch:
                    break
                time.sleep(WATCH_SECONDS)
        if not results:
            ui.say("Nothing is due.")
        ui.data(
            {
                "ok": _exit_code(results) == OK,
                "deliveries": [{"post": d.post_id, **d.to_dict()} for d in results],
            }
        )
        return _exit_code(results)
    finally:
        store.close()


@app.command()
def stats(post_id: PostId, as_json: Json = False) -> int:
    """Show likes, replies and reposts, where the platform provides them."""
    ui, store = UI(as_json), Store()
    try:
        accounts = all_accounts(store)
        entries: list[dict[str, Any]] = []
        for d in store.post(post_id):
            if not d.done:
                continue
            adapter = get_adapter(d.platform)
            entry: dict[str, Any] = {"account": d.account, "url": d.url, "stats": None}
            entries.append(entry)
            account = accounts.get(d.account)
            if not adapter.has_stats or not d.done[0].get("id") or d.assisted or account is None:
                entry["reason"] = f"Not available for {adapter.label} here."
            else:
                session = open_session(account)
                try:
                    adapter.start(session)
                    entry["stats"] = adapter.stats(session, d.done[0])
                except ValidSocialError as exc:
                    entry["reason"] = exc.message
                finally:
                    session.http.close()
            numbers = entry["stats"]
            shown = ", ".join(f"{v:,} {k}" for k, v in numbers.items()) if numbers else ""
            ui.say(f"{d.account}: {shown or entry['reason']}")
        if not entries:
            raise UsageProblem(f"Post {post_id} is not published yet.")
        ui.data({"ok": True, "id": post_id, "results": entries})
        return OK
    finally:
        store.close()


# Tools


@app.command()
def prepare(
    file: Annotated[Path, typer.Argument(help="An image or video.")],
    platform: Annotated[str, typer.Option("--for", help="The platform it must suit.")],
    folder: Annotated[Path, typer.Option("--out", help="Where to save the copy.")] = Path(),
    as_json: Json = False,
) -> None:
    """Save a copy of an image or video that meets a platform's rules.

    Useful for Instagram and Threads, which fetch media from the web: prepare it,
    put it online, then give the address to --media.
    """
    ui = UI(as_json)
    limits = get_adapter(platform).limits
    info = inspect(file)
    if not folder.is_dir():
        raise UsageProblem(f"There is no folder at {folder}.")
    if info.kind == "gif":
        raise UsageProblem("Animated GIFs are not changed.")
    if info.kind == "video":
        if limits.video is None:
            raise UsageProblem("That platform does not take video.")
        made = prepare_video(file, "", limits.video, folder)
    else:
        made = prepare_image(file, "", limits.image, folder)
    if made.path == file:
        ui.say(f"{file} already meets the rules.", "green")
    else:
        ui.say(f"Saved {made.path} ({', '.join(made.changes)}).", "green")
    ui.data({"ok": True, "file": str(made.path), "changes": list(made.changes)})


@app.command()
def platforms(as_json: Json = False) -> None:
    """List the platforms and what each needs."""
    ui = UI(as_json)
    rows, data = [], []
    for key, adapter in ADAPTERS.items():
        limits = adapter.limits
        how = "assisted" if key in ASSISTED_ONLY else "official API"
        rows.append([key, adapter.label, how, f"{limits.text:,}", adapter.note])
        data.append(
            {"name": key, "label": adapter.label, "method": how, "characters": limits.text,
             "threads": limits.threads, "images": limits.images,
             "video": limits.video is not None, "note": adapter.note}
        )  # fmt: skip
    ui.table(["Name", "Platform", "How", "Characters", "Good to know"], rows)
    ui.data({"ok": True, "platforms": data})


@app.command()
def doctor(as_json: Json = False) -> int:
    """Check that everything this tool needs is in place."""
    ui = UI(as_json)
    found: list[dict[str, Any]] = []

    def report(ok: bool, name: str, detail: str, *, needed: bool = True) -> None:
        found.append({"name": name, "ok": ok, "needed": needed, "detail": detail})
        mark = ("OK", "green") if ok else ("Problem", "red") if needed else ("Note", "yellow")
        ui.say(f"{mark[0]}: {name}. {detail}", mark[1] if not ok else None)

    with closing(Store()) as store:
        accounts = all_accounts(store)
        try:
            report(True, "Keychain", type(backend()).__module__.rsplit(".", 1)[-1])
        except ValidSocialError as exc:
            only_env = bool(accounts) and all(a.from_env or a.assisted for a in accounts.values())
            report(False, "Keychain", f"{exc.message} {exc.hint}", needed=not only_env)
        report(
            bool(accounts),
            "Accounts",
            f"{len(accounts)} connected" if accounts else "None yet. Run: valid-social account add",
            needed=False,
        )
        video = can_convert_video()
        report(video, "ffmpeg", "Found" if video else "Only needed to convert video", needed=False)
        report(True, "Data folder", str(data_dir()))
        last = store.get_meta("last_run")
        report(
            last is not None,
            "Queue",
            f"Last checked {local(last)}" if last else "'valid-social run' has never run here",
            needed=False,
        )
        old = Path("storage")
        if (old / "browser_profiles").is_dir() or (old / "sessions").is_dir():
            report(
                False,
                "Old logins",
                f"{old.resolve()} holds browser logins saved by version 0.1. They are "
                "no longer used. "
                "Delete that folder, and sign out of those sessions on each platform.",
                needed=False,
            )
        ok = all(f["ok"] for f in found if f["needed"])
        ui.data({"ok": ok, "checks": found})
        return OK if ok else FAILED

    if __name__ == "__main__":
        app()
