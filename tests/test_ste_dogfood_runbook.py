"""The dogfood runbook is Tier 1 text under issue #700."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_factory_console_ste_gate import VALE_CONFIG, _finding_lines, _vale_binary

ROOT = Path(__file__).resolve().parents[1]


def test_dogfood_runbook_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/dogfood.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)


def test_dogfood_runbook_keeps_its_safety_rules() -> None:
    """The STE rewrite must not drop the guardrails the runbook states."""
    words = " ".join((ROOT / "docs/dogfood.md").read_text().split())
    assert "The command never fetches GitHub data." in words
    assert "`remote_mutation: false`" in words
    assert "`activation_approved: false`" in words
    assert "GitHub auto-merge is not enabled." in words
    assert "No worker or pull-request code runs with it." in words
    assert "Schedules remain prohibited until a separate approval." in words
