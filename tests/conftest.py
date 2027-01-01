"""Nothing in the tests reaches the network, the real keychain or real data."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError
from PIL import Image

from valid_social_cli import http
from valid_social_cli.main import run_command
from valid_social_cli.models import Account
from valid_social_cli.store import Store
from valid_social_cli.vault import Credentials


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self) -> None:
        self.saved: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.saved.get((service, username))

    def set_password(self, service, username, password):
        self.saved[service, username] = password

    def delete_password(self, service, username):
        if (service, username) not in self.saved:
            raise PasswordDeleteError
        del self.saved[service, username]


@dataclass
class Call:
    method: str
    url: str
    request: httpx.Request
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def form(self) -> dict[str, str]:
        return dict(parse_qsl(self.body.decode(), keep_blank_values=True))

    @property
    def query(self) -> dict[str, str]:
        return dict(self.request.url.params)

    @property
    def headers(self) -> httpx.Headers:
        return self.request.headers


Reply = Any  # a dict, a status code, (status, dict, headers), an exception or a function


@dataclass
class FakeWeb:
    """Answers requests from a list of routes. An unplanned request fails the test."""

    routes: list[tuple[str, re.Pattern[str], list[Reply]]] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)

    def on(self, method: str, pattern: str, *replies: Reply) -> None:
        """Later routes win. The last reply repeats."""
        self.routes.insert(0, (method, re.compile(pattern), list(replies)))

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).split("?")[0]
        call = Call(request.method, url, request, request.read())
        self.calls.append(call)
        for method, pattern, replies in self.routes:
            if method == request.method and pattern.fullmatch(url):
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
                return self._respond(reply, call)
        raise AssertionError(f"Unplanned request: {request.method} {url}")

    def _respond(self, reply: Reply, call: Call) -> httpx.Response:
        if callable(reply) and not isinstance(reply, type):
            reply = reply(call)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply)
        if isinstance(reply, tuple):
            status, body, headers = (*reply, {})[:3]
            return httpx.Response(status, json=body, headers=headers)
        return httpx.Response(200, json=reply)

    def sent(self, method: str, pattern: str) -> list[Call]:
        return [c for c in self.calls if c.method == method and re.fullmatch(pattern, c.url)]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "home"
    monkeypatch.setenv("VALID_SOCIAL_HOME", str(folder))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path)
    return folder


@pytest.fixture(autouse=True)
def keychain():
    before = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory
    keyring.set_keyring(before)


@pytest.fixture(autouse=True)
def web(monkeypatch) -> FakeWeb:
    fake = FakeWeb()
    monkeypatch.setattr(http, "transport", httpx.MockTransport(fake.handle))
    return fake


@pytest.fixture(autouse=True)
def waits(monkeypatch) -> list[float]:
    """Waiting is recorded, not done."""
    recorded: list[float] = []
    monkeypatch.setattr(http, "sleep", recorded.append)
    return recorded


@pytest.fixture
def store():
    opened = Store()
    yield opened
    opened.close()


@pytest.fixture
def connect(store) -> Callable[..., Account]:
    def add(
        platform: str, name: str = "", secrets: dict[str, str] | None = None, **settings: Any
    ) -> Account:
        name = name or platform
        remote = settings.pop("remote_id", f"id-{name}")
        method = settings.pop("method", "api")
        account = Account(name, platform, method, remote, f"@{name}", settings)
        store.save_account(account)
        for key, value in (secrets or {}).items():
            Credentials(name).set(key, value)
        return account

    return add


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def json(self) -> Any:
        return json.loads(self.out)


@pytest.fixture
def cli(capsys) -> Callable[..., Result]:
    def run(*args: str) -> Result:
        capsys.readouterr()
        code = run_command([str(a) for a in args])
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err)

    return run


@pytest.fixture
def picture(tmp_path) -> Callable[..., Path]:
    def make(name: str = "photo.jpg", size=(800, 600), color="teal", **options: Any) -> Path:
        path = tmp_path / name
        Image.new("RGB", size, color).save(path, **options)
        return path

    return make


@pytest.fixture
def mastodon(connect, web):
    """A Mastodon account on a pretend server that accepts posts."""
    account = connect("mastodon", secrets={"access_token": "masto-secret"}, server="https://m.test")
    count = iter(range(1, 1000))

    def publish(call: Call) -> dict[str, Any]:
        number = next(count)
        return {"id": str(number), "url": f"https://m.test/@me/{number}"}

    web.on("POST", r"https://m\.test/api/v1/statuses", publish)
    return account


def make_video(path: Path, seconds: int = 5, brand: bytes = b"isom") -> Path:
    """The smallest file with a real MP4 header."""
    import struct

    def box(name: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body) + 8) + name + body

    mvhd = box(b"mvhd", bytes(12) + struct.pack(">II", 1000, seconds * 1000) + bytes(80))
    matrix = struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    tkhd = box(b"tkhd", bytes(40) + matrix + struct.pack(">II", 1280 << 16, 720 << 16))
    data = box(b"ftyp", brand + bytes(8)) + box(b"moov", mvhd + box(b"trak", tkhd))
    path.write_bytes(data + box(b"mdat", b"v" * 3000))
    return path
