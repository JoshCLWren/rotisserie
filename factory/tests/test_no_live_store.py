"""Tests must never inherit the shell's connection to the live factory store."""

import os
import subprocess
import sys
from pathlib import Path


def test_conftest_drops_inherited_store_connection() -> None:
    """Importing conftest removes every variable that could reach a real store."""
    conftest = Path(__file__).resolve().parents[1] / "conftest.py"
    names = ("FACTORY_TURSO_URL", "FACTORY_TURSO_TOKEN_FILE", "FACTORY_STATE_SQLITE")
    code = (
        "import os, runpy, sys\n"
        "runpy.run_path(sys.argv[1])\n"
        "print([n for n in sys.argv[2:] if n in os.environ])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(conftest), *names],
        env={**os.environ, **dict.fromkeys(names, "http://127.0.0.1:9")},
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "[]"
