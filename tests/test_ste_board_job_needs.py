"""The board job-needs doc is Tier 1 text under issue #700."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_factory_console_ste_gate import VALE_CONFIG, _finding_lines, _vale_binary

ROOT = Path(__file__).resolve().parents[1]


def test_board_job_needs_doc_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/board-job-needs.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)


def test_board_job_needs_doc_keeps_its_rules() -> None:
    """The rewrite keeps the tool list, the unknown state, and the limits."""
    text = (ROOT / "docs/board-job-needs.md").read_text()
    words = " ".join(text.split())
    for tool in ("rust", "postgres", "node", "browser", "python", "workflows"):
        assert f"`{tool}`" in words
    assert "does not require Docker" in words
    assert "New files and deleted files count too" in words
    assert "unique file suffixes" in words
    assert "proposed file under a known folder" in words
    assert "union of the tools from the matching rules" in words
    assert "does not show tool names from prose or labels" in words
    assert words.count("**Not known**") == 2
    assert 'never reports "any"' in words
    assert "result is advisory" in words
    assert "claim syntax does not change" in words
