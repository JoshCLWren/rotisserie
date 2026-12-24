"""Only nontransient failed issue handoffs without saved work spend this budget."""

from __future__ import annotations

import subprocess
from pathlib import Path

import factory_ready as ready
import factory_work_policy as policy
import pytest

NOW = 2_000_000_000
ROOT = Path(__file__).resolve().parents[1]
CLAIM = ROOT / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
FAILED = "agent-failed-handoff"


@pytest.mark.parametrize("accepted", [True, False])
def test_failure_receipt_precedes_release_even_when_delivery_fails(accepted: bool) -> None:
    script = """
source "$1"
current_stage() { echo factory:building; }
replace_labels() { echo "released:$*"; }
log() { :; }
gh() { echo "$*" >&3; test "$2" = comment && test "$4" = --body && test "$accepted" = yes; }
exec 3>&1
FACTORY_MARKER_PREFIX=widgets WORKER_ID=test
accepted=$2
release_target 76 factory:building agent-failed-handoff issue
echo "result:$?:retain:${FACTORY_RETAIN_LEASE_ON_EXIT:-0}"
"""
    output = subprocess.check_output(
        ["bash", "-c", script, "_", str(CLAIM), "yes" if accepted else "no"], text=True
    ).splitlines()
    assert output[0].startswith("issue comment 76 --body <!-- widgets-factory-claim-released-v3:issue-76:test:")
    assert output[0].endswith(":agent-failed-handoff -->")
    if accepted:
        assert output[1:] == ["released:76 factory:unowned factory:building", "result:0:retain:0"]
    else:
        assert output[1:] == ["result:1:retain:1"]


def marker(reason: str, epoch: int, *, kind: str = "issue", author: str = "OWNER") -> dict:
    return {
        "author_association": author,
        "body": f"<!-- widgets-factory-claim-released-v3:{kind}-76:worker:{epoch}:{reason} -->",
    }


def test_pool_holds_only_failed_issues_until_reset_or_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ready, "FACTORY_NO_DIFF_RETRY_LIMIT", 2)
    issues = [{"number": n, "state": "OPEN", "labels": ["factory:unowned"]} for n in (76, 77)]

    def pool(comments: list[dict], *, now: int = NOW, force: bool = False) -> ready.Ready:
        records = policy.parse_no_diff_attempts_from_comments(comments, now_epoch=now)
        return ready.pool(issues, [], attempt_records=records, operator_force=force)

    baseline = [marker("no-persisted-change-handoff", NOW - 60 - i) for i in range(25)]
    baseline += [
        marker(FAILED, NOW - 7, kind="pr"), marker(FAILED, NOW - 6, author="NONE"),
        marker("transient-model-interruption", NOW - 5), marker("pr-opened-handoff", NOW - 4),
    ]
    assert all(a.reason != FAILED for a in policy.parse_no_diff_attempts_from_comments(baseline, now_epoch=NOW))
    failed = [*baseline, marker(FAILED, NOW - 3), marker(FAILED, NOW - 1)]
    held = pool(failed)
    assert [c.number for c in held.candidates] == [77]
    assert "2 failed handoffs without pushed progress" in held.held["issue:76"]
    assert not pool(failed[:-1]).held
    assert not pool(failed, force=True).held
    assert not pool(failed, now=NOW + policy.FACTORY_NO_DIFF_RETRY_RESET_SECONDS).held
    reset = {"author_association": "OWNER", "body": (
        f"<!-- widgets-factory-no-progress-retired-v1:issue-76:pr-11:sha-{'a' * 40}:epoch-{NOW - 2} -->"
    )}
    assert not pool([reset, *failed]).held
