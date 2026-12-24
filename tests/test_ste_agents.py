"""Gate AGENTS.md as Tier 1 agent instruction text (#700)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from test_factory_console_ste_gate import (  # type: ignore[import-not-found]
    VALE_CONFIG,
    _finding_lines,
    _vale_binary,
)

ROOT = Path(__file__).resolve().parents[1]


def test_agents_md_has_no_ste_findings() -> None:
    """Check the Markdown itself, with no new exemptions or stripped text."""
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "AGENTS.md"),
        ],
        capture_output=True,
        check=False,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = _finding_lines(data)
    assert proc.returncode == 0, proc.stderr.decode() + "\n" + "\n".join(findings)
    assert findings == [], "\n".join(findings)


def test_agents_md_keeps_the_safety_rules() -> None:
    """The STE rewrite keeps each non-negotiable rule in the file."""
    words = " ".join((ROOT / "AGENTS.md").read_text().split())
    assert "unless the user explicitly requests it" in words
    assert "are the only active workflows" in words
    assert "Active workflows must not use schedules" in words
    assert "Never place credentials in prompts" in words
    assert "Fail closed if identity or credentials are absent" in words
    assert "Never push directly to another repository" in words
    assert "Human-only checks are representable." in words
    assert "No one can bypass a human-only check in silence." in words


def test_agents_md_keeps_every_condition_of_done() -> None:
    """Each condition stays a requirement, not a separate statement."""
    section = (ROOT / "AGENTS.md").read_text().split("## Definition of done", 1)[1]
    assert "A change is done only when all of these are true:" in section
    conditions = [line for line in section.splitlines() if line.startswith("- ")]
    assert conditions == [
        "- The issue contract is fully implemented.",
        "- Relevant tests pass.",
        "- Documentation reflects the new boundary.",
        "- The change adds no unsafe workflow capability.",
        "- The result is committed and pushed when the user requested repository changes.",
    ]
