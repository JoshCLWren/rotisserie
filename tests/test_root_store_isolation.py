"""Prove that a root pytest invocation cannot inherit the operator's store."""

from __future__ import annotations

import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread


def test_root_store_environment_is_isolated() -> None:
    assert not {
        "FACTORY_TURSO_URL",
        "FACTORY_TURSO_TOKEN_FILE",
        "FACTORY_STATE_SQLITE",
        "FACTORY_STATE_REQUIRED",
    }.intersection(os.environ)


def test_pytest_does_not_contact_inherited_store(tmp_path: Path) -> None:
    requests: list[str] = []

    class Recorder(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(self.path)
            self.send_response(403)
            self.end_headers()

        def do_GET(self) -> None:
            self.do_POST()

    token_file = tmp_path / "fake-token"
    token_file.write_text("fake-test-token")
    inherited_sqlite = tmp_path / "inherited.sqlite"
    with HTTPServer(("127.0.0.1", 0), Recorder) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {
                **os.environ,
                "FACTORY_TURSO_URL": f"http://127.0.0.1:{server.server_port}",
                "FACTORY_TURSO_TOKEN_FILE": str(token_file),
                "FACTORY_STATE_SQLITE": str(inherited_sqlite),
                "FACTORY_STATE_REQUIRED": "true",
                "NO_PROXY": "127.0.0.1",
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "--basetemp",
                    str(tmp_path / "child"),
                    "tests/test_root_store_isolation.py::test_root_store_environment_is_isolated",
                    "prototype/test_store_isolation.py",
                    "tests/test_factory_crashes.py::"
                    "test_show_reads_the_store_directly_inside_a_trusted_job",
                ],
                cwd=Path(__file__).resolve().parents[1],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            server.shutdown()
            thread.join()

    assert requests == [], f"root pytest contacted the inherited store: {requests}"
    assert not inherited_sqlite.exists()
    assert result.returncode == 0, result.stdout + result.stderr
