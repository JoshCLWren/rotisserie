"""The records-only semantic-review recovery: prompt, schema and subprocess wiring."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import factory_review_blockers

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/factory-semantic-verdict.sh"
RECOVERY_HEAD = "a" * 40


def run_bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f"source {HELPER!s}; {script}"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_recovery_prompt_is_records_only_and_embeds_the_first_pass(tmp_path: Path) -> None:
    """Recovery converts the first pass's output; it never asks for a second review."""
    primary = tmp_path / "primary.log"
    primary.write_text("first pass concluded FACTORY_GATE_READY marker-unique-text\n")
    result = run_bash(f"factory_semantic_recovery_prompt 7 {RECOVERY_HEAD} 'MISSION-A1' {primary}")
    assert result.returncode == 0
    prompt = result.stdout
    assert "Do NOT redo the review" in prompt
    assert "marker-unique-text" in prompt
    assert "MISSION-A1" in prompt
    assert "fresh bounded, independent semantic review" not in prompt


def test_recovery_prompt_gives_the_exact_findings_schema(tmp_path: Path) -> None:
    """Run 47949388478 printed an acceptance-shaped findings record that can never parse."""
    result = run_bash(f"factory_semantic_recovery_prompt 7 {RECOVERY_HEAD} m {tmp_path / 'x.log'}")
    examples = [
        json.JSONDecoder().raw_decode(result.stdout, match.end())[0]
        for match in re.finditer(r"FACTORY_REVIEW_FINDINGS_V1=", result.stdout)
        if result.stdout[match.end()] == "{"
    ]
    assert all(set(example) == {"head", "findings", "blockers"} for example in examples)
    assert (examples[0]["findings"], examples[0]["blockers"]) == ([], [])  # the READY record
    record = examples[-1]
    assert set(record) == {"head", "findings", "blockers"}
    assert record["head"] == RECOVERY_HEAD
    assert set(record["blockers"][0]) == {"reason", "body", "fix"}
    assert record["blockers"][0]["reason"] in factory_review_blockers.REASONS
    for reason in factory_review_blockers.REASONS:
        assert reason in result.stdout


def test_recovery_prompt_tolerates_a_missing_first_pass_log(tmp_path: Path) -> None:
    result = run_bash(f"factory_semantic_recovery_prompt 7 {RECOVERY_HEAD} m {tmp_path / 'absent.log'}")
    assert result.returncode == 0
    assert "BEGIN FIRST PASS OUTPUT" in result.stdout


def test_recovery_prompt_caps_a_huge_first_pass(tmp_path: Path) -> None:
    primary = tmp_path / "primary.log"
    primary.write_text("x" * 100_000 + "TAIL-KEPT\n")
    result = run_bash(f"factory_semantic_recovery_prompt 7 {RECOVERY_HEAD} m {primary}")
    assert "TAIL-KEPT" in result.stdout
    assert len(result.stdout) < 20_000


def test_recovery_runs_opencode_with_the_cap_and_the_first_pass_prompt(tmp_path: Path) -> None:
    """The recovery subprocess gets the timeout we pass and the first pass's output."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_log = tmp_path / "argv.txt"
    (bindir / "opencode").write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > {argv_log}\n')
    (bindir / "timeout").write_text(
        f'#!/bin/bash\necho "$@" > {tmp_path / "timeout.txt"}\nshift 3\nexec "$@"\n'
    )
    for tool in bindir.iterdir():
        tool.chmod(0o755)
    primary = tmp_path / "primary.log"
    primary.write_text("first-pass-evidence FACTORY_GATE_READY\n")
    result = run_bash(
        f"PATH={bindir}:$PATH factory_recover_semantic_verdict m {tmp_path} 240 "
        f"{tmp_path / 'rec.log'} 7 {RECOVERY_HEAD} MISSION {primary}"
    )
    assert result.returncode == 0, result.stderr
    assert "240s" in (tmp_path / "timeout.txt").read_text()
    assert "first-pass-evidence" in argv_log.read_text()


ACCEPTANCE = (
    'FACTORY_ACCEPTANCE_V1={"issue":7,"head":"' + RECOVERY_HEAD + '","issue_digest":"d",'
    '"items":[{"id":"A1","status":"pass","file":"app/run.py","evidence":"e","test":"t"}]}'
)
CLEAN = 'FACTORY_REVIEW_FINDINGS_V1={"head":"' + RECOVERY_HEAD + '","findings":[],"blockers":[]}'


def recover(tmp_path: Path, primary: str, recovery: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run factory_recovery_verdict against a fake gh that lists one changed file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho \'[[{"filename":"app/run.py","status":"modified"}]]\'\n')
    gh.chmod(0o755)
    (tmp_path / "primary.log").write_text(primary)
    (tmp_path / "recovery.log").write_text(recovery)
    scripts = ROOT / ".github/scripts"
    result = subprocess.run(
        ["bash", "-c", f"source {HELPER!s}; factory_recovery_verdict {tmp_path}/primary.log "
         f"{tmp_path}/recovery.log 7 {RECOVERY_HEAD} {scripts}/factory-review-controller.py "
         f"{scripts}/factory_issue_acceptance.py ''"],
        cwd=ROOT, text=True, capture_output=True, check=False,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "GITHUB_REPOSITORY": "acme/widgets", "TRUSTED_REVIEW_CONTROLLER": f"{scripts}/factory-review-controller.py"},
    )
    return result, (tmp_path / "primary.log").read_text()


def test_ready_recovery_adding_acceptance_approves_on_the_first_pass_record(tmp_path: Path) -> None:
    """Runs 48050910145/48052143263: READY recovery had no findings record of its own."""
    result, primary = recover(tmp_path, f"{CLEAN}\nFACTORY_GATE_READY\n", f"{ACCEPTANCE}\nFACTORY_GATE_READY\n")
    assert result.stdout.strip() == "approve", result.stderr
    assert "FACTORY_ACCEPTANCE_V1=" in primary


def test_ready_recovery_with_its_own_clean_record_approves(tmp_path: Path) -> None:
    result, _ = recover(tmp_path, f"{ACCEPTANCE}\nFACTORY_GATE_READY\n", f"{CLEAN}\n{ACCEPTANCE}\nFACTORY_GATE_READY\n")
    assert result.stdout.strip() == "approve", result.stderr


def test_ready_with_no_findings_record_anywhere_fails_closed(tmp_path: Path) -> None:
    result, _ = recover(tmp_path, f"{ACCEPTANCE}\nFACTORY_GATE_READY\n", f"{ACCEPTANCE}\nFACTORY_GATE_READY\n")
    assert result.returncode != 0
    assert result.stdout.strip() == ""


def test_blocked_recovery_never_borrows_a_clean_first_pass(tmp_path: Path) -> None:
    result, _ = recover(tmp_path, f"{CLEAN}\nFACTORY_GATE_READY\n", "not ready\nFACTORY_GATE_BLOCKED\n")
    assert result.stdout.strip() != "approve"
