"""Non-line review blockers decide REPAIR without a synthetic line anchor."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import factory_review_findings as findings
import pytest
from pytest import MonkeyPatch
from tests.test_factory_line_review import (
    FILES,
    REVIEWED_HEAD,
    FakeGitHub,
    record,
    review,
    wire,
)
from tests.shell_split_support import entry_plus_modules

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / ".github/scripts/factory_review_findings.py"
HELPER = ROOT / ".github/scripts/factory-semantic-verdict.sh"


def blocker(**extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "reason": "scope-mismatch",
        "body": "The PR is not the dedicated bot-owned regeneration PR.",
        "fix": "Open the artifact-only PR on automation/route-regeneration/current.",
    }
    item.update(extra)
    return item


def blocked_record(*blockers: dict[str, Any]) -> str:
    return record(blockers=list(blockers))


def check_blockers(text: str, files: list[dict[str, Any]] = FILES) -> findings.Review:
    parsed, error = findings.parse_record(text, head=REVIEWED_HEAD)
    return findings.validate(parsed, error, files)


def run_bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f"source {HELPER!s}; {script}"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_blockers_only_record_requests_changes() -> None:
    reviewed = check_blockers(blocked_record(blocker()))
    assert reviewed.parsed
    assert len(reviewed.blockers) == 1
    assert findings.decide(reviewed) == findings.REPAIR


def test_blocker_path_is_optional_context_not_a_line_anchor() -> None:
    reviewed = check_blockers(blocked_record(blocker(path="docs/missing-artifact.json")))
    assert reviewed.blockers[0].path == "docs/missing-artifact.json"
    assert findings.decide(reviewed) == findings.REPAIR


def test_empty_blocker_path_is_kept_without_the_path() -> None:
    reviewed = check_blockers(blocked_record(blocker(path="")))
    assert [item.path for item in reviewed.blockers] == [None]
    assert findings.decide(reviewed) == findings.REPAIR


def test_blocker_with_a_changed_path_is_valid() -> None:
    reviewed = check_blockers(blocked_record(blocker(path="app/run.py")))
    assert reviewed.blockers[0].path == "app/run.py"


@pytest.mark.parametrize("reason", [None, 42, ["scope-mismatch"]])
def test_non_string_blocker_reason_with_explanation_is_other(reason: object) -> None:
    """Was fail-open: the explained blocker was dropped and the record decided approve."""
    reviewed = check_blockers(blocked_record(blocker(reason=reason)))
    assert [item.reason for item in reviewed.blockers] == ["other"]
    assert findings.decide(reviewed) == findings.REPAIR


def test_free_text_blocker_reason_still_requests_changes() -> None:
    """Run 48024858184: free-text reasons were dropped and BLOCKED became no verdict."""
    reviewed = check_blockers(blocked_record(blocker(reason="Frontend validation gates not run")))
    assert [item.reason for item in reviewed.blockers] == ["other"]
    assert reviewed.blockers[0].body.startswith("Frontend validation gates not run: ")
    assert findings.decide(reviewed) == findings.REPAIR


def test_empty_blocker_reason_with_explanation_is_other() -> None:
    reviewed = check_blockers(blocked_record(blocker(reason="")))
    assert [item.reason for item in reviewed.blockers] == ["other"]
    assert findings.decide(reviewed) == findings.REPAIR


def test_empty_blocker_body_is_dropped() -> None:
    reviewed = check_blockers(blocked_record(blocker(body="", fix="")))
    assert reviewed.blockers == ()
    assert reviewed.dropped


def test_reject_marker_turns_blockers_into_reject() -> None:
    reviewed = check_blockers(blocked_record(blocker()))
    assert findings.decide(reviewed, rejects=True) == findings.REJECT


def test_blocker_appears_in_summary_and_handoff() -> None:
    reviewed = check_blockers(blocked_record(blocker()))
    payload = findings.review_payload(
        pr=7, head=REVIEWED_HEAD, reviewer="41", verdict="repair", review=reviewed
    )
    assert payload["comments"] == []
    assert "scope-mismatch" in payload["body"]
    assert "The PR is not the dedicated" in payload["body"]
    handoff = findings.handoff_text(reviewed)
    assert "[blocking:scope-mismatch]" in handoff
    assert "automation/route-regeneration/current" in handoff


def test_record_without_blockers_still_parses() -> None:
    reviewed = check_blockers(record())
    assert reviewed.parsed
    assert reviewed.blockers == ()
    assert findings.decide(reviewed) == findings.APPROVE


# Sanitized tail of the PR #6322 review log (issue #425 / #6307). The reviewer
# reached the right scope conclusion but emitted no findings record, so the old
# path could only fail the run.
PR_6322_BLOCKED = (
    'FACTORY_ACCEPTANCE_V1={"issue":6307,"head":"'
    + REVIEWED_HEAD
    + '","items":[]}\nFACTORY_GATE_BLOCKED\n'
)


def test_replay_pr6322_without_a_record_still_fails_closed() -> None:
    parsed, _error = findings.parse_record(PR_6322_BLOCKED, head=REVIEWED_HEAD)
    assert parsed is None
    assert findings.decide(findings.validate(parsed, "", FILES)) == findings.FAILED


def test_replay_pr6322_with_a_blocker_record_repairs() -> None:
    reviewed = check_blockers(PR_6322_BLOCKED + blocked_record(blocker()))
    assert findings.decide(reviewed) == findings.REPAIR


def test_blockers_only_review_returns_changes_requested(monkeypatch: MonkeyPatch) -> None:
    log = blocked_record(blocker()) + "\nFACTORY_GATE_BLOCKED\n"
    github = FakeGitHub()
    module, transitions, _posted = wire(monkeypatch, log, github)
    result = review(module, "repair")
    assert result["status"] == "repair"
    assert result["status"] != "review-findings-missing"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert github.posted
    assert github.posted[0]["comments"] == []
    assert "scope-mismatch" in github.posted[0]["body"]


def test_recovery_appends_a_structured_blocker_record(tmp_path: Path) -> None:
    primary = tmp_path / "primary.log"
    recovery = tmp_path / "recovery.log"
    primary.write_text("Inspected the diff; conclusion pending.\n")
    recovery.write_text(blocked_record(blocker()) + "\nFACTORY_GATE_BLOCKED\n")
    call = (
        "factory_append_recovered_review_record "
        f"{primary} {recovery} {REVIEWED_HEAD} {POLICY}"
    )
    result = run_bash(call)
    assert result.returncode == 0, result.stderr
    text = primary.read_text()
    assert text.count(findings.PREFIX) == 1
    reviewed = check_blockers(text)
    assert findings.decide(reviewed) == findings.REPAIR
    assert reviewed.blockers[0].reason == "scope-mismatch"


def test_recovery_does_not_append_over_an_existing_record(tmp_path: Path) -> None:
    primary = tmp_path / "primary.log"
    recovery = tmp_path / "recovery.log"
    primary.write_text(blocked_record(blocker()))
    recovery.write_text(blocked_record(blocker()) + "\nFACTORY_GATE_BLOCKED\n")
    call = (
        "factory_append_recovered_review_record "
        f"{primary} {recovery} {REVIEWED_HEAD} {POLICY}"
    )
    assert run_bash(call).returncode != 0
    assert primary.read_text().count(findings.PREFIX) == 1


def test_recovery_prose_without_a_record_fails_closed(tmp_path: Path) -> None:
    primary = tmp_path / "primary.log"
    recovery = tmp_path / "recovery.log"
    primary.write_text("Inspected the diff; conclusion pending.\n")
    recovery.write_text("This PR is on the wrong branch.\nFACTORY_GATE_BLOCKED\n")
    call = (
        "factory_append_recovered_review_record "
        f"{primary} {recovery} {REVIEWED_HEAD} {POLICY}"
    )
    assert run_bash(call).returncode != 0
    assert findings.PREFIX not in primary.read_text()


def test_worker_accepts_a_recovered_record_and_prompts_for_blockers() -> None:
    worker = entry_plus_modules(ROOT / ".github/scripts/free-model-factory-worker.sh", "free-model-factory-worker")
    helper = HELPER.read_text()
    assert "factory_recovery_verdict" in worker
    assert "factory_append_recovered_review_record" in helper
    assert 'factory_line_review_verdict "$recovery_log" "$pr" "$head"' in helper
    assert "recovery prose cannot request changes" not in worker
    assert "recovery prose cannot request changes" not in helper
    assert "FACTORY_REVIEW_FINDINGS_V1=" in helper
    assert "blockers list" in helper
