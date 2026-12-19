"""Regression coverage for stale auto-merge recovery before a ready merge.

Issue #55: a fully authorized ``factory:ready`` PR could stay stranded because
GitHub had an auto-merge request attached that made the guarded immediate merge
fail with ``the base branch policy prohibits the merge``. The merge routes must
reconcile that request at the exact expected head and must not finish green when
GitHub still refuses.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

from tests.workflow_files import adopter_view

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
LIBRARY = SCRIPTS / "factory-canonical-merge-route.sh"

PR = 4085
HEAD = "b65ac536217a64c10071ff8e8371571491d153b8"

CONTROLLER_BODY = """#!/usr/bin/env python3
import json

print(json.dumps({"decision": "pass", "reason": "all mechanical gates on the current commit passed"}))
"""

CLOSURE_BODY = """#!/usr/bin/env python3
print("closed")
"""

SERIAL_BODY = """#!/usr/bin/env python3
import json
import sys

if sys.argv[1] == "gate":
    print(json.dumps({
        "allow": True,
        "lane": "normal",
        "reason": "main 0123 is verified green",
        "main": {"sha": "0" * 40, "state": "green"},
    }))
else:
    print("{}")
"""

GH_BODY = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >> "${CALL_LOG:?}"
if [[ "$*" == *"api repos/owner/repo/compare/"* ]]; then
  printf '{"status":"%s"}\\n' "${FAKE_COMPARE_STATUS:-ahead}"
  exit 0
fi
if [[ "${1:-} ${2:-}" == "api graphql" ]]; then
  [[ "${FAKE_DISABLE_FAIL:-0}" == "1" ]] && exit 1
  : > "${CALL_LOG}.auto-disabled"
  printf '{"data":{}}\\n'
  exit 0
fi
if [[ "${1:-} ${2:-}" == "api repos/owner/repo/pulls/${FAKE_PR:-4085}" ]]; then
  auto='null'
  if [[ "${FAKE_AUTO_MERGE:-0}" == "1" && ! -f "${CALL_LOG}.auto-disabled" ]]; then
    auto='{"merge_method": "squash"}'
  fi
  printf '{"node_id":"PR_node","head":{"sha":"%s"},"title":"Correct Roll behavior","body":"Closes #55.","auto_merge":%s}\\n' "${FAKE_HEAD:?}" "$auto"
  exit 0
fi
if [[ "${1:-} ${2:-}" == "pr merge" ]]; then
  exit "${FAKE_MERGE_EXIT:-0}"
fi
exit 0
"""


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _run_route(tmp_path: Path, **overrides: str) -> dict[str, object]:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exe(bin_dir / "gh", GH_BODY)
    (trusted / "factory-review-controller.py").write_text(CONTROLLER_BODY, encoding="utf-8")
    (trusted / "factory_post_merge_closure.py").write_text(CLOSURE_BODY, encoding="utf-8")
    (trusted / "factory_main_health.py").write_text(SERIAL_BODY, encoding="utf-8")
    log = tmp_path / "calls.log"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "CALL_LOG": str(log),
        "TRUSTED_REVIEW_CONTROLLER": str(trusted / "factory-review-controller.py"),
        "GITHUB_REPOSITORY": "owner/repo",
        "FAKE_PR": str(PR),
        "FAKE_HEAD": HEAD,
        "FAKE_AUTO_MERGE": "0",
        "FAKE_DISABLE_FAIL": "0",
        "FAKE_MERGE_EXIT": "0",
    }
    env.update(overrides)
    script = f"""
set -Eeuo pipefail
source {shlex.quote(str(LIBRARY))}
factory_dispatch_production_deploy() {{ printf 'dispatch %s\\n' "$*" >> "$CALL_LOG"; }}
set +e
factory_merge_with_canonical_gates {PR} {HEAD}
status=$?
set -e
printf 'status=%s\\n' "$status"
printf 'state=%s\\n' "${{FACTORY_MERGE_STATE:-}}"
printf 'reason=%s\\n' "${{FACTORY_MERGE_GATE_REASON:-}}"
printf 'reconciled=%s\\n' "${{FACTORY_AUTO_MERGE_RECONCILED:-}}"
"""
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    fields: dict[str, object] = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    fields["calls"] = calls
    return fields


def _merge_calls(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("gh pr merge")]


def test_stale_auto_merge_is_disabled_before_the_immediate_merge(tmp_path: Path) -> None:
    """A ready PR held by auto-merge is reconciled, then merged at the same head."""
    fields = _run_route(tmp_path, FAKE_AUTO_MERGE="1")
    assert fields["status"] == "0", fields
    assert fields["state"] == "merged"
    assert fields["reconciled"] == "disabled a stale auto-merge request"
    disable = next(
        call for call in fields["calls"] if call.startswith("gh api graphql")
    )
    immediate = next(
        call for call in _merge_calls(fields["calls"]) if "--match-head-commit" in call
    )
    assert fields["calls"].index(disable) < fields["calls"].index(immediate)
    assert "disablePullRequestAutoMerge" in disable
    assert f"--match-head-commit {HEAD}" in immediate


def test_failed_auto_merge_reconciliation_blocks_the_merge(tmp_path: Path) -> None:
    """If GitHub will not disable auto-merge, the route fails without merging."""
    fields = _run_route(tmp_path, FAKE_AUTO_MERGE="1", FAKE_DISABLE_FAIL="1")
    assert fields["status"] == "1", fields
    assert fields["state"] == "denied"
    assert "auto-merge" in str(fields["reason"])
    assert not [call for call in _merge_calls(fields["calls"]) if "--match-head-commit" in call]


def test_ready_pr_without_auto_merge_is_not_asked_to_disable(tmp_path: Path) -> None:
    """The normal merge path is unchanged when no auto-merge request is attached."""
    fields = _run_route(tmp_path)
    assert fields["status"] == "0", fields
    assert fields["reconciled"] == ""
    assert not [call for call in fields["calls"] if call.startswith("gh api graphql")]


def test_drain_reconciles_auto_merge_and_reports_a_refusal_as_non_success() -> None:
    """The drain reconciles before merging and fails instead of ending green."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    reconcile = drain.index('factory_reconcile_auto_merge "$pr" "$expected_head"')
    attempt_call = drain.index('attempt_current_commit_merge "$pr" "$expected_head" "$merge_method"')
    merge = drain.index('gh pr merge "$pr"')
    assert reconcile < attempt_call
    assert merge < attempt_call  # attempt helper is defined before its call sites
    assert "record_auto_merge_blocker" in drain
    assert "auto-merge-blocked-v1" in drain
    assert "exit 1" in drain[drain.index("GitHub refused the merge of #${pr}"):]
