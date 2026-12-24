"""The whole external-agent runbook is Tier 1 text under issue #700."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_factory_console_ste_gate import VALE_CONFIG, _finding_lines, _vale_binary

ROOT = Path(__file__).resolve().parents[1]


def test_external_agent_runbook_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/external-agents.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)


def test_runbook_keeps_supported_claim_requests_distinct_from_accepted_lease() -> None:
    """Both GitHub request interfaces lead to controller authority, not self-claims."""
    text = (ROOT / "docs/external-agents.md").read_text()
    github_only = text.split("## GitHub-only read access", 1)[1].split("## Universal", 1)[0]
    universal = text.split("## Universal external-agent instruction", 1)[1].split(
        "## Reserve work", 1
    )[0]
    for section in (github_only, universal):
        words = " ".join(section.replace(">", "").split())
        assert "`/claim NAME`" in words
        assert "`agent:NAME`" in words
        assert "`Accepted`" in words and "lease" in words
        assert "Do not edit owner or stage labels" in words
        assert "Do not edit labels or issue comments to claim work" not in words
        assert "Do not edit labels or post issue comments to reserve work" not in words
    assert "`/release NAME`" in github_only
    assert "Do not change code" in universal
