"""An adopter's older script overlay supplies the store ledger, never the queue policy."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

LOAD = """
from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import sync

ledger, problem = sync.load_ledger({"FACTORY_STATE_SQLITE": "unused"})
assert ledger is not None, problem
assert ledger.FROM_OVERLAY
policy = runtime.module("factory_work_policy")
assert str(runtime.runtime_directory()) in policy.__file__, policy.__file__
"""


def test_loading_a_stale_overlay_ledger_keeps_the_console_policy(tmp_path: Path) -> None:
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "factory_work_policy.py").write_text("STALE = True\n", encoding="utf-8")
    (scripts / "factory_state_ledger.py").write_text(
        "import factory_work_policy\nFROM_OVERLAY = True\n", encoding="utf-8"
    )
    done = subprocess.run(
        [sys.executable, "-c", LOAD], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
