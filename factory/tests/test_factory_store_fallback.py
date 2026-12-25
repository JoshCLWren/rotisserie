"""The store setup action falls back only when the primary does not answer."""

import json
import os
import sqlite3
import subprocess
import textwrap
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1] / ".github/actions/factory-store/action.yml"


class Server(ThreadingHTTPServer):
    health = 401
    """A store that runs pipeline statements on an in-memory database."""

    db: sqlite3.Connection


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        self.send_response(self.server.health)
        self.end_headers()

    def do_POST(self) -> None:
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = []
        for request in sent["requests"]:
            if request["type"] != "execute":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            sql = request["stmt"]["sql"]
            rows = self.server.db.execute(sql).fetchall()
            cells = [[{"type": "text", "value": str(v)} for v in row] for row in rows]
            results.append({"type": "ok", "response": {"result": {"rows": cells}}})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"results": results}).encode())

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Server]:
    running = Server(("127.0.0.1", 0), Handler)
    running.db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield running
    running.shutdown()


def configure(tmp_path: Path, url: str, token: str) -> tuple[str, str]:
    script = textwrap.dedent(ACTION.read_text().split("      run: |\n", 1)[1])
    exported = tmp_path / "env"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sleep").write_text("#!/bin/sh\n")
    (bin_dir / "sleep").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STORE_URL": url,
        "STORE_TOKEN": token,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(exported),
    }
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, timeout=60)
    chosen = dict(line.split("=", 1) for line in exported.read_text().splitlines())
    return chosen["FACTORY_TURSO_URL"], (tmp_path / "factory-store-token").read_text()


def address(running: Server) -> str:
    return f"http://127.0.0.1:{running.server_address[1]}"


DEAD = "http://127.0.0.1:1"


def test_single_store_is_used_as_given(tmp_path: Path) -> None:
    assert configure(tmp_path, DEAD, "one") == (DEAD, "one")


def test_answering_primary_never_contacts_the_fallback(tmp_path: Path, server: Server) -> None:
    primary = address(server)
    assert configure(tmp_path, f"{primary} {DEAD}", "one two") == (primary, "one")


def test_silent_primary_uses_the_fallback_and_marks_it(tmp_path: Path, server: Server) -> None:
    fallback = address(server)
    assert configure(tmp_path, f"{DEAD} {fallback}", "one two") == (fallback, "two")
    assert server.db.execute("SELECT id FROM factory_fallback").fetchall() == [(1,)]


def test_primary_replying_with_an_error_is_still_reachable(tmp_path: Path, server: Server) -> None:
    server.health = 500
    primary = address(server)
    assert configure(tmp_path, f"{primary} {DEAD}", "one two") == (primary, "one")
