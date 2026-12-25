"""Recover custody-proven split plans without hiding terminal outcome failure."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from factory_adopter import MARKER_PREFIX

ROOT = Path(__file__).resolve().parents[2]
ISSUE, WORKER = 4350, "7"
ASSIGNMENT = {"kind": "issue", "action": "split", "number": ISSUE, "worker": WORKER}


def _run_evidence() -> tuple[str, list[dict[str, Any]]]:
    import factory_split_plan as plans
    from factory_review_policy import TRUSTED_COMMENT_LOGIN

    epoch = 1797998270
    plan = plans.validate(
        {
            "children": [
                {
                    "title": f"Repair {name}",
                    "body": f"Verify {name} independently.",
                    "acceptance": [f"{name} has a test"],
                    "files": [f"app/{name}.py"],
                    "blocked_by": [],
                    "work_type": "implementation",
                }
                for name in ("reader", "writer")
            ]
        },
        ISSUE,
    )
    log = (
        f"{datetime.fromtimestamp(epoch, UTC):%Y-%m-%dT%H:%M:%SZ} [factory:{WORKER}] "
        f"FACTORY_SPLIT_PLAN: {json.dumps(plan)}\n"
        f"{datetime.fromtimestamp(epoch + 1, UTC):%Y-%m-%dT%H:%M:%SZ} [factory:{WORKER}] "
        f"released issue #{ISSUE} to factory:unowned at factory:building (split-plan-handoff)\n"
    )
    comments = [
        {"user": {"login": TRUSTED_COMMENT_LOGIN}, "body": body}
        for body in (
            f"<!-- {MARKER_PREFIX}-factory-controller-claim-v1:issue-{ISSUE}:{WORKER}:{epoch - 60}"
            ":source=operator:action=split -->",
            f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{ISSUE}:"
            f"opencode-free-model-factory-{WORKER}:{epoch}:split-plan-handoff -->",
        )
    ]
    return log, comments


@pytest.mark.parametrize("trusted_release", [True, False])
def test_recovery_requires_exact_accepted_custody(trusted_release: bool) -> None:
    import factory_split_plan as plans

    log, comments = _run_evidence()
    if not trusted_release:
        comments[1]["user"]["login"] = "untrusted"
    events: list[dict[str, Any]] = []

    def record(rows: list[dict[str, Any]]) -> int:
        events.extend(rows)
        return len(rows)

    result = plans.persist(
        ASSIGNMENT,
        WORKER,
        {"outcome_class": "success"},
        log,
        comments,
        record,
        "1234",
        accepted_only=True,
    )
    if trusted_release:
        assert result == "recorded a 2-child plan"
        assert [row["event_id"] for row in events] == [f"split:plan:{ISSUE}"]
    else:
        assert result == "no trusted accepted split handoff"
        assert events == []


def _terminal_write_script() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/free-model-factory-entry.yml").read_text())
    step = next(
        s for s in workflow["jobs"]["persist_outcome"]["steps"] if s.get("id") == "persist_worker"
    )
    block = (
        step["run"]
        .split("# Cooldown relief reads", 1)[1]
        .split("# Confirm the exact-head ledger", 1)[0]
    )
    return "# Cooldown relief reads" + block


@pytest.mark.parametrize(
    ("action", "fail_count", "recovery_status", "exit_status", "expected"),
    [
        ("split", 4, 0, 1, ["outcome"] * 4 + ["accepted-only"]),
        ("split", 4, 1, 1, ["outcome"] * 4 + ["accepted-only"]),
        ("implement", 4, 0, 1, ["outcome"] * 4),
        ("split", 3, 0, 0, ["outcome"] * 4),
    ],
)
def test_terminal_write_recovery_preserves_failure_and_does_not_dispatch(
    tmp_path: Path,
    action: str,
    fail_count: int,
    recovery_status: int,
    exit_status: int,
    expected: list[str],
) -> None:
    calls = tmp_path / "calls"
    prelude = """
set -Eeuo pipefail
attempted=0
sleep() { :; }
python3() {
  case "$1" in
    */factory_state_ledger.py)
      printf 'outcome\\n' >> "$CALLS"
      attempted=$((attempted + 1))
      (( attempted > FAIL_COUNT ))
      ;;
    */factory_split_plan.py)
      [[ " $* " == *" --accepted-only "* ]] || return 86
      printf 'accepted-only\\n' >> "$CALLS"
      return "$RECOVERY_STATUS"
      ;;
    *) printf 'unexpected\\n' >> "$CALLS"; return 88 ;;
  esac
}
gh() { printf 'unexpected-dispatch\\n' >> "$CALLS"; return 87; }
"""
    env = {
        "PATH": os.environ["PATH"],
        "CALLS": str(calls),
        "FAIL_COUNT": str(fail_count),
        "RECOVERY_STATUS": str(recovery_status),
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_RUN_ID": "1234",
        "INPUT_WORKER": WORKER,
        "INPUT_ASSIGNMENT": json.dumps({**ASSIGNMENT, "action": action}),
        "RUNNER_TEMP": str(tmp_path),
    }
    result = subprocess.run(
        ["bash", "-c", prelude + _terminal_write_script()],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == exit_status, result.stderr
    assert calls.read_text().splitlines() == expected
    assert ("Unable to persist the store terminal outcome" in result.stdout) == bool(exit_status)
