"""The store setup action falls back only when the primary does not answer."""

import os
import subprocess
import textwrap
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1] / ".github/actions/factory-store/action.yml"


class Server(ThreadingHTTPServer):
    posts: list[str]


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        self.send_response(401)
        self.end_headers()

    def do_POST(self) -> None:
        self.server.posts.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"results":[{"type":"ok"}]}')

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Server]:
    running = Server(("127.0.0.1", 0), Handler)
    running.posts = []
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


def test_answering_primary_wins_and_the_fallback_is_untouched(
    tmp_path: Path, server: Server
) -> None:
    primary = address(server)
    assert configure(tmp_path, f"{primary} {DEAD}", "one two") == (primary, "one")
    assert server.posts == []


def test_silent_primary_uses_the_fallback_and_marks_it(tmp_path: Path, server: Server) -> None:
    fallback = address(server)
    assert configure(tmp_path, f"{DEAD} {fallback}", "one two") == (fallback, "two")
    assert "factory_fallback" in server.posts[0]
