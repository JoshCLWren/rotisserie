"""The semantic-review recovery prompt: findings schema and first-pass notes."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/factory-semantic-verdict.sh"


def test_recovery_prompt_carries_findings_schema_and_earlier_notes(tmp_path: Path) -> None:
    """Recovery must say what a findings record looks like and reuse the first pass.

    Run 47949388478: the recovery model printed an acceptance-shaped
    FACTORY_REVIEW_FINDINGS_V1 record (items, no findings list), which can never
    parse; other recoveries re-reviewed from scratch and hit the 600s cap.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "opencode"
    fake.write_text('#!/usr/bin/env bash\nprintf "%s" "${@: -1}" > "$PROMPT_OUT"\n')
    fake.chmod(0o755)
    primary = tmp_path / "primary.log"
    primary.write_text("first pass concluded the dialog change is correct\n")
    prompt_out = tmp_path / "prompt.txt"
    head = "b" * 40
    script = (
        f"source {HELPER!s}; export PATH={bindir!s}:$PATH PROMPT_OUT={prompt_out!s}; "
        f"factory_recover_semantic_verdict model {tmp_path!s} 30 {tmp_path / 'r.log'!s} 5299 {head} "
        f"'CHANGED FILES: a.py' {primary!s}"
    )
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    prompt = prompt_out.read_text()
    assert f'"head":"{head}","findings":[],"blockers":[{{' in prompt
    assert "Never put issue, issue_digest or items" in prompt
    assert "first pass concluded the dialog change is correct" in prompt
    assert "do NOT re-run long test suites" in prompt
    assert "CHANGED FILES: a.py" in prompt


def test_recovery_prompt_without_primary_log_has_no_notes(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "opencode"
    fake.write_text('#!/usr/bin/env bash\nprintf "%s" "${@: -1}" > "$PROMPT_OUT"\n')
    fake.chmod(0o755)
    prompt_out = tmp_path / "prompt.txt"
    script = (
        f"source {HELPER!s}; export PATH={bindir!s}:$PATH PROMPT_OUT={prompt_out!s}; "
        f"factory_recover_semantic_verdict model {tmp_path!s} 30 {tmp_path / 'r.log'!s} 5299 {'c' * 40} m"
    )
    subprocess.run(["bash", "-c", script], cwd=ROOT, text=True, capture_output=True, check=True)
    assert "EARLIER REVIEW NOTES" not in prompt_out.read_text()
