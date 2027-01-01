"""Use an installed valid-social as a person would, against a pretend Mastodon server.

Run with the path of the command: python tests/installed_package.py .venv/bin/valid-social
Real processes and real HTTP, but only to this machine.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

posts: list[dict] = []
by_key: dict[str, dict] = {}
lose_next_reply = False


class Server(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        global lose_next_reply
        body = self.rfile.read(int(self.headers["Content-Length"]))
        assert self.headers["Authorization"] == "Bearer pretend-token"
        if self.path == "/api/v2/media":
            assert b"image/" in body
            return self.reply({"id": "1"})
        assert self.path == "/api/v1/statuses"
        key = self.headers["Idempotency-Key"]
        if key not in by_key:
            by_key[key] = {"id": str(len(posts) + 1), "url": f"https://pretend/{len(posts) + 1}"}
            posts.append(json.loads(body))
        if lose_next_reply:
            lose_next_reply = False
            self.close_connection = True
            return None
        return self.reply(by_key[key])

    def reply(self, data: dict) -> None:
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        pass


def main(command: str) -> None:
    global lose_next_reply
    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    account = {
        "platform": "mastodon",
        "server": f"http://127.0.0.1:{server.server_port}",
        "access_token": "pretend-token",
    }
    with tempfile.TemporaryDirectory() as home:
        env = {
            **os.environ,
            "VALID_SOCIAL_HOME": home,
            "VALID_SOCIAL_ACCOUNT_TEST": json.dumps(account),
            "NO_PROXY": "127.0.0.1",
            "PYTHONIOENCODING": "utf-8",
        }

        def run(*args: str, code: int = 0, text: str | None = None) -> str:
            done = subprocess.run(
                [command, *args],
                env=env,
                cwd=home,
                input=text,
                capture_output=True,
                encoding="utf-8",
                timeout=60,
            )
            print("$ valid-social", *args, "\n" + done.stdout + done.stderr)
            assert done.returncode == code, f"exit code {done.returncode}, expected {code}"
            return done.stdout

        picture = os.path.join(home, "dot.gif")
        with open(picture, "wb") as file:
            file.write(
                bytes.fromhex(
                    "47494638396101000100800000ffffff00000021f90400000000002c000000000100010000"
                    "02024401003b"
                )
            )
        run("--version")
        run("--help")
        run("platforms")
        run("doctor", code=0)
        run("post", "Hello 👋", "--dry-run")
        assert posts == []
        run("post", "Hello 👋", code=2)
        assert "https://pretend/1" in run("post", "Hello 👋", "--yes")
        run("post", "Hello 👋", "--yes", code=1)
        run("post", "-", "--media", picture, "--alt", "A dot", "--yes", text="One\n---\nTwo")
        assert posts[2]["in_reply_to_id"] == "2"
        lose_next_reply = True
        data = json.loads(run("post", "Lost reply", "--yes", "--json"))
        assert data["deliveries"][0]["status"] == "published"
        assert len(posts) == 4, "the same post must not be published twice"
        run("post", "Later", "--at", "+1h", "--yes")
        run("queue")
        run("run")
        run("history")
        assert len(posts) == 4
    server.shutdown()
    print("The installed package works.")


if __name__ == "__main__":
    main(sys.argv[1])
