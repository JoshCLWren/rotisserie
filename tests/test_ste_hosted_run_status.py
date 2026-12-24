"""Gate the whole hosted run-status procedure as Tier 1 text (#700)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_factory_console_ste_gate import VALE_CONFIG, _finding_lines, _vale_binary

ROOT = Path(__file__).resolve().parents[1]


def test_hosted_run_status_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/hosted-run-status.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)
