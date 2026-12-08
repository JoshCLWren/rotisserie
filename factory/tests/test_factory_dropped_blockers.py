"""Dropped blocking content must never let a review record decide approve."""

from __future__ import annotations

from typing import Any

import factory_review_findings as findings
import pytest
from tests.test_factory_line_review import FILES, REVIEWED_HEAD, item, record
from tests.test_factory_ready_recovery import BLOCKER, CLEAN, READY, recover


def check(text: str) -> findings.Review:
    parsed, error = findings.parse_record(text, head=REVIEWED_HEAD)
    return findings.validate(parsed, error, FILES)


def without(key: str, **extra: Any) -> dict[str, object]:
    base = {k: v for k, v in item(1).items() if k != key}
    return {**base, **extra}


def test_blocker_without_reason_but_with_body_repairs_as_other() -> None:
    reviewed = check(record(blockers=[{"body": "Gates were not run", "fix": "run them"}]))
    assert [b.reason for b in reviewed.blockers] == ["other"]
    assert findings.decide(reviewed) == findings.REPAIR


def test_blocking_finding_without_path_is_kept_as_a_blocker() -> None:
    reviewed = check(record(without("path")))
    assert reviewed.blocking == ()
    assert [(b.reason, b.path) for b in reviewed.blockers] == [("other", None)]
    assert "Null check missing" in reviewed.blockers[0].body
    assert findings.decide(reviewed) == findings.REPAIR


def test_unanchorable_blocking_finding_keeps_its_path_as_context() -> None:
    reviewed = check(record(item(9999)))  # line outside every hunk
    assert [b.path for b in reviewed.blockers] == ["app/run.py"]
    assert findings.decide(reviewed) == findings.REPAIR


@pytest.mark.parametrize(
    "text",
    [
        record(blockers=[{"reason": "scope-mismatch"}]),
        record(blockers=[{"reason": "other", "body": " ", "fix": ""}]),
        record(blockers=["not an object"]),
        record(without("path", body="", fix="")),
        record(item(1, body="", fix="")),
    ],
)
def test_only_blocking_item_dropped_without_explanation_fails_closed(text: str) -> None:
    reviewed = check(text)
    assert reviewed.dropped
    assert findings.decide(reviewed) == findings.FAILED


def test_unexplained_dropped_blocker_beside_a_valid_blocking_item_repairs() -> None:
    reviewed = check(record(item(1), blockers=[{"reason": "other"}]))
    assert findings.decide(reviewed) == findings.REPAIR


def test_blocking_findings_past_the_cap_never_approve() -> None:
    items = [item(1, body=f"b{n}", severity="non-blocking") for n in range(findings.MAX_FINDINGS)]
    reviewed = check(record(*items, item(1)))
    assert findings.decide(reviewed) == findings.FAILED


def test_non_blocking_drops_do_not_change_an_approve() -> None:
    reviewed = check(
        record(without("path", severity="non-blocking"), item(9999, severity="non-blocking"))
    )
    assert len(reviewed.dropped) == 2
    assert findings.decide(reviewed) == findings.APPROVE


def test_clean_record_still_approves() -> None:
    assert findings.decide(check(record())) == findings.APPROVE


@pytest.mark.parametrize("acceptance", ["", "FACTORY_ACCEPTANCE_V1={bad json\n"])
def test_failed_acceptance_append_leaves_the_first_pass_log_untouched(
    tmp_path: Any, acceptance: str
) -> None:
    primary = f"first pass prose\n{READY}\n"
    result, after = recover(tmp_path, primary, f"{CLEAN}\n{acceptance}{READY}\n")
    assert result.returncode != 0
    assert after == primary
    assert list(tmp_path.glob("primary.log.*")) == []


def test_recovery_blocker_still_appends_for_repair(tmp_path: Any) -> None:
    result, after = recover(tmp_path, "first\n", f"{BLOCKER}\nFACTORY_GATE_BLOCKED\n")
    assert result.stdout.strip() == "repair", result.stderr
    assert check(after).blockers[0].reason == "acceptance-unmet"


def test_review_record_append_is_atomic_rename(tmp_path: Any) -> None:
    """The append goes through a same-dir temp file renamed into place, so the
    log inode changes and no temp file is left behind."""
    primary = f"first\n{READY}\n"
    log = tmp_path / "primary.log"
    log.write_text(primary, encoding="utf-8")
    inode = log.stat().st_ino
    result, after = recover(tmp_path, primary, f"{BLOCKER}\nFACTORY_GATE_BLOCKED\n")
    assert result.stdout.strip() == "repair", result.stderr
    assert after.startswith(primary)
    assert log.stat().st_ino != inode
    assert [p.name for p in tmp_path.iterdir() if ".append." in p.name] == []


@pytest.mark.parametrize("recovery", [f"{CLEAN}\nFACTORY_GATE_BLOCKED\n", "FACTORY_GATE_BLOCKED\n"])
def test_blocked_marker_with_empty_findings_never_approves(tmp_path: Any, recovery: str) -> None:
    primary = f"first pass\n{READY}\n"
    result, after = recover(tmp_path, primary, recovery)
    assert result.stdout.strip() != "approve"
    assert findings.decide(check(after)) != findings.REJECT or result.returncode == 0
