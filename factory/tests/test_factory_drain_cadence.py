"""Execute the dispatcher's fallback step with a local store and a fake GitHub."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/fixed-model-factory-dispatch.yml"


def test_dispatcher_coalesces_bursts_and_recovers_lost_wakes(tmp_path: Path) -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["dispatch"]["steps"]
    step = next(s for s in steps if s.get("name") == "Trigger merge drain on dispatcher cadence")
    work = tmp_path / ".github"
    work.mkdir()
    (work / "scripts").symlink_to(ROOT / "factory/.github/scripts", target_is_directory=True)
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\necho "$*" >> "$CALLS"\n'
        'if [ "$1" = api ]; then echo "${PENDING:-0}"; exit "${PROBE_EXIT:-0}"; fi\n'
        'exit "${DISPATCH_EXIT:-0}"\n'
    )
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    db = tmp_path / "store.sqlite"
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "FACTORY_STATE_SQLITE": str(db),
        "GITHUB_REPOSITORY": "o/r",
    }

    def run(**changes: str) -> int:
        return subprocess.run(
            ["bash", "-c", step["run"]], cwd=tmp_path, env={**env, **changes}, check=False
        ).returncode

    def expire() -> None:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE factory_cursor SET cursor_at = unixepoch() - 300")

    assert run(DISPATCH_EXIT="1") != 0
    first = calls.read_text()
    assert first.count("workflow run factory-ready-merge-drain.yml") == 1
    assert run() == 0 and calls.read_text() == first  # no read or retry in the interval
    expire()
    assert run(PENDING="1") == 0
    assert calls.read_text().count("workflow run factory-ready-merge-drain.yml") == 1
    expire()
    assert run(PROBE_EXIT="1") != 0  # unknown / API rate limit must not dispatch
    assert calls.read_text().count("workflow run factory-ready-merge-drain.yml") == 1
    expire()
    assert run() == 0
    assert calls.read_text().count("workflow run factory-ready-merge-drain.yml") == 2
    assert run(GITHUB_REPOSITORY="other/repo") == 0  # independent repository fence
    assert calls.read_text().count("workflow run factory-ready-merge-drain.yml") == 3
