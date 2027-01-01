"""Signing in through the browser, with a paste-back route for remote machines."""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from .errors import AuthProblem, UsageProblem

REDIRECT = "http://127.0.0.1:8765/callback"
WAIT_SECONDS = 300
_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Valid-Social</title>"
    "<p style='font:18px system-ui;margin:3em'>{}</p>"
)


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize(
    address: str,
    params: dict[str, str],
    *,
    open_browser: bool,
    say: Callable[[str], None],
    ask: Callable[[str], str],
) -> str:
    """Send the person to a platform's approval page and return the one-time code."""
    state = secrets.token_urlsafe(24)
    url = f"{address}?{urlencode({**params, 'state': state})}"
    redirect = params["redirect_uri"]
    if open_browser and urlsplit(redirect).scheme == "http":
        query = _listen(url, redirect, state, say)
    else:
        say(f"Open this address and approve access:\n\n{url}\n")
        say("Your browser then goes to a page that may not load. That is expected.")
        query = _pasted(ask("Paste the full address of that page"))
    return _code(query, state)


def _pasted(answer: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(answer.strip()).query)


def _code(query: dict[str, list[str]], state: str) -> str:
    if "error" in query:
        raise AuthProblem("Access was not approved.", "Run the command again to retry.")
    if not secrets.compare_digest(query.get("state", [""])[0], state):
        raise AuthProblem(
            "That reply does not belong to this sign-in.",
            "Run the command again, and use the address it gives you.",
        )
    code = query.get("code", [""])[0]
    if not code:
        raise AuthProblem("No approval code was received.", "Run the command again to retry.")
    return code


def _listen(
    url: str, redirect: str, state: str, say: Callable[[str], None]
) -> dict[str, list[str]]:
    target = urlsplit(redirect)
    received: dict[str, list[str]] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            # Ignore favicons and anything that is not the reply we asked for.
            ours = parts.path == target.path and secrets.compare_digest(
                query.get("state", [""])[0], state
            )
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            text = "You can close this page and go back to the terminal." if ours else "Not found."
            self.wfile.write(_PAGE.format(text).encode())
            if ours:
                received.update(query)
                done.set()

        def log_message(self, *args: object) -> None:
            """Requests contain the code, so they are never logged."""

    try:
        server = HTTPServer(("127.0.0.1", target.port or 80), Handler)
    except OSError as exc:
        raise UsageProblem(
            f"Port {target.port} is in use, so the sign-in reply cannot be received.",
            "Close the program using it, or run the command again with --no-browser.",
        ) from exc
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        say(f"Opening your browser. If nothing happens, open this address:\n\n{url}\n")
        webbrowser.open(url)
        if not done.wait(WAIT_SECONDS):
            raise AuthProblem("Nobody approved access within 5 minutes.", "Run the command again.")
    finally:
        server.shutdown()
        server.server_close()
    return received
