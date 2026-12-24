"""Under pytest and unittest the store refuses anything a test does not own (#904).

The refused addresses and paths are made up, and construction never connects.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

libsql = importlib.import_module("factory_libsql")
backup = importlib.import_module("factory_turso_backup")

SCRIPTS = Path(libsql.__file__).parent
OUTSIDE = "/var/lib/rotisserie-guard-test/state.sqlite"
REAL_SERVERS = (
    "libsql://factory-acme.turso.io",
    "https://store.example.ts.net:49152",
    "http://127.0.0.1:8080",
    "http://localhost:8080",
    "https://[::1]",
)


@pytest.mark.parametrize("url", REAL_SERVERS)
def test_a_server_the_test_does_not_own_is_refused(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_TURSO_URL", url)
    with pytest.raises(libsql.RealStoreRefused):
        libsql.connect()


def test_a_throwaway_loopback_server_is_allowed() -> None:
    assert libsql.HttpStore("http://127.0.0.1:49152").endpoint.endswith("/v2/pipeline")


def test_a_store_file_outside_the_temporary_directory_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "link.sqlite"
    link.symlink_to(OUTSIDE)
    for path in (OUTSIDE, link):
        with pytest.raises(libsql.RealStoreRefused):
            libsql.FileStore(path)


def test_backup_files_outside_the_temporary_directory_are_refused(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "state.sqlite")
    with pytest.raises(libsql.RealStoreRefused):
        backup.export(store, Path(OUTSIDE))
    libsql.ensure_schema(store)
    with pytest.raises(libsql.RealStoreRefused):
        backup.restore(Path(OUTSIDE), store)


def test_a_temporary_store_file_works(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "state.sqlite")
    assert libsql.ensure_schema(store) is True


def _child(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", f"import factory_libsql as libsql; {code}"],
        env={**env, "PYTHONPATH": str(SCRIPTS)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("marker", ["PYTEST_CURRENT_TEST", "PYTEST_VERSION"])
def test_a_subprocess_is_refused_too(marker: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env |= {marker: "1", "FACTORY_TURSO_URL": "libsql://factory-acme.turso.io"}
    result = _child("libsql.connect()", env)
    assert result.returncode != 0
    assert "RealStoreRefused" in result.stderr


def test_a_unittest_run_is_refused_without_any_pytest_marker() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    code = """
import unittest
class Opens(unittest.TestCase):
    def test_open(self):
        libsql.HttpStore("libsql://factory-acme.turso.io")
unittest.main(argv=["x"])
"""
    result = subprocess.run(
        [sys.executable, "-c", f"import factory_libsql as libsql\n{code}"],
        env={**env, "PYTHONPATH": str(SCRIPTS)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "RealStoreRefused" in result.stderr


def test_the_closure_self_test_never_contacts_the_job_store(tmp_path: Path) -> None:
    """The merge drain job exports the live store before it runs this self-test."""
    requests: list[str] = []

    class Recorder(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(self.path)
            self.send_response(403)
            self.end_headers()

    token_file = tmp_path / "fake-token"
    token_file.write_text("fake-test-token")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    with HTTPServer(("127.0.0.1", 0), Recorder) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env |= {
                "FACTORY_TURSO_URL": f"http://127.0.0.1:{server.server_port}",
                "FACTORY_TURSO_TOKEN_FILE": str(token_file),
                "FACTORY_STATE_REQUIRED": "true",
                "NO_PROXY": "127.0.0.1",
            }
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "factory_post_merge_closure.py"), "--self-test"],
                cwd=SCRIPTS.parents[1],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        finally:
            server.shutdown()
            thread.join()

    assert requests == []
    assert result.returncode == 0, result.stderr[-3000:]


def test_outside_pytest_a_real_store_still_opens() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["FACTORY_TURSO_URL"] = "libsql://factory-acme.turso.io"
    result = _child(f"libsql.connect(); libsql.FileStore({OUTSIDE!r})", env)
    assert result.returncode == 0, result.stderr
