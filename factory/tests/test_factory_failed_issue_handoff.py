"""Only nontransient failed issue handoffs without saved work spend this budget."""

from __future__ import annotations

import hashlib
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
    assert output[0].startswith(
        "issue comment 76 --body <!-- widgets-factory-claim-released-v3:issue-76:test:"
    )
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


def test_pool_holds_only_failed_issues_until_reset_or_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ready, "FACTORY_NO_DIFF_RETRY_LIMIT", 2)
    issues = [{"number": n, "state": "OPEN", "labels": ["factory:unowned"]} for n in (76, 77)]

    def pool(comments: list[dict], *, now: int = NOW, force: bool = False) -> ready.Ready:
        records = policy.parse_no_diff_attempts_from_comments(comments, now_epoch=now)
        return ready.pool(issues, [], attempt_records=records, operator_force=force)

    baseline = [marker("no-persisted-change-handoff", NOW - 60 - i) for i in range(25)]
    baseline += [
        marker(FAILED, NOW - 7, kind="pr"),
        marker(FAILED, NOW - 6, author="NONE"),
        marker("transient-model-interruption", NOW - 5),
        marker("pr-opened-handoff", NOW - 4),
    ]
    assert all(
        a.reason != FAILED
        for a in policy.parse_no_diff_attempts_from_comments(baseline, now_epoch=NOW)
    )
    failed = [*baseline, marker(FAILED, NOW - 3), marker(FAILED, NOW - 1)]
    held = pool(failed)
    assert [c.number for c in held.candidates] == [77]
    assert "2 failed handoffs without pushed progress" in held.held["issue:76"]
    assert not pool(failed[:-1]).held
    assert not pool(failed, force=True).held
    assert not pool(failed, now=NOW + policy.FACTORY_NO_DIFF_RETRY_RESET_SECONDS).held
    reset = {
        "author_association": "OWNER",
        "body": (
            f"<!-- widgets-factory-no-progress-retired-v1:issue-76:pr-11:sha-{'a' * 40}:epoch-{NOW - 2} -->"
        ),
    }
    assert not pool([reset, *failed]).held


@pytest.mark.parametrize(
    ("diagnostic", "persist_attempt", "outcome", "counted", "exhausted"),
    [
        ("Error: Too Many Requests", True, "provider_throttle", False, True),
        (
            "Error: Free usage limit reached. Connect a provider or subscribe.",
            True,
            "provider_quota",
            False,
            True,
        ),
        ("Error: STREAM_READINESS_TIMEOUT", True, "provider_failure", False, True),
        (
            "\x1b[91m\x1b[1mError: \x1b[0mProvider request failed with HTTP 404: not found",
            True,
            "model_unavailable",
            False,
            True,
        ),
        (
            "\x1b[91m\x1b[1mError: \x1b[0mProvider request failed with HTTP 410: gone",
            True,
            "model_retired_410",
            False,
            True,
        ),
        (
            "\x1b[91m\x1b[1mError: \x1b[0mmodel policy rejected request",
            True,
            "model_policy_violation",
            False,
            True,
        ),
        ("Error: Too Many Requests", False, "control_plane_failure", False, False),
        ("Error: disk full", True, "environment_failure", False, False),
        ("unexpected non-provider failure", True, "unknown_failure", True, False),
    ],
)
def test_actual_issue_worker_uses_terminal_outcome_when_failover_ends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnostic: str,
    persist_attempt: bool,
    outcome: str,
    counted: bool,
    exhausted: bool,
) -> None:
    scripts = ROOT / ".github/scripts"
    worker = f"handoff-{hashlib.sha256(str(tmp_path).encode()).hexdigest()[:16]}"
    log_file = Path(f"/tmp/opencode-factory-{worker}.log")
    terminal = tmp_path / "outcome"
    script = """
set -eu
scripts=$1 WORKER=$2 TERMINAL_OUTCOME_FILE=$3 diagnostic=$4 persist_attempt=$5
source "$scripts/free-model-factory-worker-primitives/01-claim.sh"
source "$scripts/free-model-factory-worker-primitives/02-review.sh"
source "$scripts/factory-worker-outcome.sh"
SOURCE=nvidia MODEL=fixture RUNTIME_MODEL=fixture MODE=issue NUMBER=76 BRANCH=fixture
FACTORY_TRUSTED_FAILOVER_DIR="$scripts"
FACTORY_MARKER_PREFIX=widgets WORKER_ID=test
FACTORY_FAST_FAILOVER_SECONDS=0 FAST_CHECK_RESERVE_SECONDS=0
FACTORY_REDLINE_ATTEMPT=1 agent_timeout=600 CHECKPOINT_PID='' CHECKPOINT_REF_FILE=''
failure_scope=model
declare -a attempted_pairs=() exhausted_accounts=() exhausted_account_details=() exhausted_pools=()
log() { :; }
factory_inference_jitter() { :; }
run_agent() { printf '%s\\n' "$diagnostic" > "/tmp/opencode-factory-${WORKER}.log"; return 1; }
git() { test "$*" = 'status --porcelain'; }
remaining() { echo 1000; }
date() { echo 2000000000; }
trip_exhausted_capacity() { :; }
record_model_failover_failure() { test "$persist_attempt" = yes; }
select_next_eligible_model() { echo failover-exhausted; return 1; }
stop_work_checkpoint() { :; }
adopt_persisted_work() { :; }
redirect_issue_to_overlapping_pr() { :; }
persist_issue_pr() { return 1; }
current_stage() { echo factory:building; }
replace_labels() { echo "released:$*"; }
gh() { test "$1 $2 $4" = 'issue comment --body' && printf '%s\\n' "$5" > "$TERMINAL_OUTCOME_FILE.marker"; }
source "$scripts/free-model-factory-worker/main.sh"
"""
    try:
        result = subprocess.run(
            [
                "bash",
                "-c",
                script,
                "_",
                str(scripts),
                worker,
                str(terminal),
                diagnostic,
                "yes" if persist_attempt else "no",
            ],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin"},
        )
        assert result.returncode == 0, result.stderr
        assert terminal.read_text().split("\t")[0] == outcome
        assert ("failover-exhausted" in result.stdout) is exhausted
        release = terminal.with_suffix(".marker").read_text().strip()
        records = policy.parse_no_diff_attempts_from_comments(
            [{"author_association": "OWNER", "body": release}], now_epoch=NOW
        )
        monkeypatch.setattr(ready, "FACTORY_NO_DIFF_RETRY_LIMIT", 1)
        issues = [{"number": 76, "state": "OPEN", "labels": ["factory:unowned"]}]
        result_pool = ready.pool(issues, [], attempt_records=records)
        assert bool(result_pool.candidates) is (not counted)
        assert any(record.reason == FAILED for record in records) is counted
    finally:
        log_file.unlink(missing_ok=True)


@pytest.mark.parametrize("kinds", [None, ("issue",)])
def test_issue_pool_fails_closed_when_retry_history_is_unknown(
    kinds: tuple[str, ...] | None,
) -> None:
    issues = [{"number": 76, "state": "OPEN", "labels": ["factory:unowned"]}]
    unknown = ready.pool(issues, [], attempt_records=None, kinds=kinds)
    assert unknown.candidates == ()
    assert unknown.held["issue:76"] == "retry history unknown; fresh issues wait"
    known = ready.pool(issues, [], attempt_records=[], kinds=kinds)
    assert [candidate.number for candidate in known.candidates] == [76]
