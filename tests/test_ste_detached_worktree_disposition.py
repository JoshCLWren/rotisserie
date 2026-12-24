"""The detached worktree disposition doc is Tier 1 text under issue #700."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_factory_console_ste_gate import VALE_CONFIG, _finding_lines, _vale_binary

ROOT = Path(__file__).resolve().parents[1]


def test_detached_worktree_disposition_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/detached-worktree-disposition.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)


def test_detached_worktree_disposition_keeps_its_safety_rules() -> None:
    """The STE rewrite must not drop the read-only limits the doc states."""
    words = " ".join((ROOT / "docs/detached-worktree-disposition.md").read_text().split())
    assert "It does not create refs," in words
    assert "or authorize cleanup." in words
    assert "This slice enables no scheduler." in words
    assert "Never force cleanup." in words
    assert "Do not expire reflogs to make a worktree eligible." in words
    assert "This framework provides no cleanup operation." in words
