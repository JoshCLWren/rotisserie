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
    """A store that runs pipeline statements on an in-memory database."""

    db: sqlite3.Connection
    handback_before_insert = False
    reply: dict[str, object] | None = None


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        self.send_response(401)
        self.end_headers()

    def do_POST(self) -> None:
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = []
        for request in sent["requests"]:
            if request["type"] != "execute":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            sql = request["stmt"]["sql"]
            if sql.startswith("INSERT") and self.server.handback_before_insert:
                self.server.db.execute("INSERT INTO factory_fallback VALUES (1, 'draining', 0)")
            rows = self.server.db.execute(sql).fetchall()
            cells = [[{"type": "text", "value": str(v)} for v in row] for row in rows]
            results.append({"type": "ok", "response": {"result": {"rows": cells}}})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.reply or {"results": results}).encode())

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


def marker(running: Server) -> list[str]:
    return [row[0] for row in running.db.execute("SELECT state FROM factory_fallback")]


def test_answering_primary_wins_without_a_marker(tmp_path: Path, server: Server) -> None:
    primary = address(server)
    assert configure(tmp_path, f"{primary} {primary}", "one two") == (primary, "one")
    assert marker(server) == []


def test_silent_primary_takes_over_and_marks_it(tmp_path: Path, server: Server) -> None:
    fallback = address(server)
    assert configure(tmp_path, f"{DEAD} {fallback}", "one two") == (fallback, "two")
    assert marker(server) == ["active"]


def test_marker_wins_over_an_answering_primary(tmp_path: Path, server: Server) -> None:
    """A job that can still reach the primary must not become a second writer."""
    primary = address(server)
    fallback = primary.replace("127.0.0.1", "localhost")
    configure_marker = (
        "CREATE TABLE factory_fallback (id INTEGER PRIMARY KEY, state TEXT, since INTEGER)"
    )
    server.db.execute(configure_marker)
    server.db.execute("INSERT INTO factory_fallback VALUES (1, 'active', 0)")
    assert configure(tmp_path, f"{primary} {fallback}", "one two") == (fallback, "two")


def test_no_job_starts_while_the_store_is_handed_back(tmp_path: Path, server: Server) -> None:
    server.db.execute(
        "CREATE TABLE factory_fallback (id INTEGER PRIMARY KEY, state TEXT, since INTEGER)"
    )
    server.db.execute("INSERT INTO factory_fallback VALUES (1, 'draining', 0)")
    with pytest.raises(subprocess.CalledProcessError):
        configure(tmp_path, f"{address(server)} {address(server)}", "one two")


def test_unreadable_marker_stops_the_job(tmp_path: Path, server: Server) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        configure(tmp_path, f"{address(server)} {DEAD}", "one two")
    assert not (tmp_path / "factory-store-token").exists()


def test_takeover_loses_to_a_handback_that_started_meanwhile(
    tmp_path: Path, server: Server
) -> None:
    server.handback_before_insert = True
    with pytest.raises(subprocess.CalledProcessError):
        configure(tmp_path, f"{DEAD} {address(server)}", "one two")
    assert not (tmp_path / "factory-store-token").exists()


@pytest.mark.parametrize("rows", [None, [[]], [[{"type": "text", "value": ""}]], "missing"])
def test_incomplete_marker_answer_stops_the_job(
    tmp_path: Path, server: Server, rows: object
) -> None:
    ok = {"type": "ok", "response": {"result": {"rows": rows}}}
    server.reply = {"results": [] if rows == "missing" else [ok, ok, {"type": "ok"}]}
    with pytest.raises(subprocess.CalledProcessError):
        configure(tmp_path, f"{address(server)} {address(server)}", "one two")
    assert not (tmp_path / "factory-store-token").exists()
