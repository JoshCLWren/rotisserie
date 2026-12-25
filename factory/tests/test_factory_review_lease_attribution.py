"""Review lease ownership and truthful PR-agent failure attribution.

Regression: a semantic review session whose model followed the adopter label
instructions (or whose prompt was influenced by repository text) replaced
``factory:review`` with ``factory:changes-requested`` before submitting its
verdict. The controller then rejected its own lease owner with
``PR #N is not in factory:review`` and the run was recorded as a control-plane
failure.

The same PR-mode agent-failure path also reported every failed repair as
``review-agent-failed``, so the console over-counted review failures.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pytest import MonkeyPatch
from tests.shell_split_support import primitives_text, staged_paths

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
PRIMITIVES = SCRIPTS / "free-model-factory-worker-primitives.sh"

HEAD = "a" * 40
sys.path.insert(0, str(SCRIPTS))

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

policy = importlib.import_module("factory_work_policy")
work_policy_base = importlib.import_module("factory_work_policy_base")

def load_review_controller() -> ModuleType:
    """Load the hyphenated controller script as a testable module."""
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def leased_pr(stage: str, *, worker: str = "43") -> dict[str, Any]:
    """Build an open factory PR the given worker exclusively owns."""
    return {
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": HEAD,
        "headRefName": f"factory/{worker}-1972-opencode-free",
        "body": f"Closes #1972.\n\nWorker: opencode-free-model-factory-{worker}\n",
        "labels": [
            {"name": "factory"},
            {"name": f"factory:{worker}"},
            {"name": stage},
        ],
    }


def test_review_lease_accepts_a_stage_rewritten_by_the_lease_owner(
    monkeypatch: MonkeyPatch,
) -> None:
    """The live lease, not the mutable stage label, authorizes the verdict."""
    module = load_review_controller()
    pr = leased_pr("factory:changes-requested")
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _n, _w: True)

    assert module.validate_review_lease(1972, "43", pr) is None


def test_review_lease_still_rejects_a_target_the_worker_no_longer_owns(
    monkeypatch: MonkeyPatch,
) -> None:
    """A released target must not accept a verdict from its previous worker."""
    module = load_review_controller()
    pr = leased_pr("factory:changes-requested")
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _n, _w: False)

    with pytest.raises(RuntimeError, match="is not in factory:review"):
        module.validate_review_lease(1972, "43", pr)


def test_review_lease_still_requires_review_stage_for_a_foreign_worker(
    monkeypatch: MonkeyPatch,
) -> None:
    """Stage rewriting by one worker cannot authorize a different worker."""
    module = load_review_controller()
    pr = leased_pr("factory:review", worker="43")
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _n, _w: True)

    with pytest.raises(RuntimeError, match="not exclusively leased to Factory 17"):
        module.validate_review_lease(1972, "17", pr)


def test_handle_review_applies_the_verdict_after_the_owner_rewrote_the_stage(
    monkeypatch: MonkeyPatch,
) -> None:
    """The exact production sequence: verdict submitted, stage label already moved."""
    module = load_review_controller()
    pr = leased_pr("factory:changes-requested")
    monkeypatch.setattr(module, "pr_json", lambda _pr: pr)
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _n, _w: True)
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "post_review_comment",
        lambda **kwargs: events.append(("comment", kwargs["verdict"])),
    )
    monkeypatch.setattr(
        module,
        "transition_pr_and_linked_issue",
        lambda **kwargs: events.append(("transition", kwargs["pr_stage"])),
    )

    result = module.handle_review(
        worker="43",
        pr_number=1972,
        verdict="repair",
        reviewed_head=HEAD,
        review_log=None,
    )

    # The verdict is processed instead of crashing in validate_review_lease.
    assert result["status"] == "insufficient-review-findings"
    assert events == [("comment", "not-ready"), ("transition", "factory:review")]


def _run_primitives(script: str) -> str:
    """Run one function from the worker primitives with side effects stubbed."""
    shell = f"""
source <(sed '/^ensure_owner_label$/,$d' \"{PRIMITIVES}\")
log() {{ :; }}
{script}
"""
    env = os.environ.copy()
    env.update(
        {
            "FACTORY_WORKER": "45",
            "FACTORY_SOURCE": "opencode-free",
            "FACTORY_MODEL": "test-model",
            "FACTORY_RUNTIME_MODEL": "test-runtime",
            "FACTORY_NO_DIFF_RETRY_LIMIT": "1",
        }
    )
    completed = subprocess.run(
        ["bash", "-c", shell],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "shell helper failed "
            f"(exit {completed.returncode}): stdout={completed.stdout!r} "
            f"stderr={completed.stderr!r}"
        )
    return completed.stdout.strip()


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("factory:review", "review-agent-failed"),
        ("factory:changes-requested", "repair-agent-failed"),
        ("factory:ci", "repair-agent-failed"),
    ],
)
def test_pr_agent_failure_reason_names_the_stage_that_failed(stage: str, expected: str) -> None:
    """A failed repair is never reported as a failed review."""
    output = _run_primitives(f'pr_agent_failure_reason "{stage}"')
    assert output == expected


def test_provider_refusal_is_not_charged_to_the_pr_head() -> None:
    """Runs 51732920658/51733189645/51729629797: both reserved pairs were
    refused by their providers, yet the claim was released
    review-agent-failed, recording a bounded retry strike on the head.
    PR mode must mirror issue mode's non-attributable handoff."""
    main = (SCRIPTS / "free-model-factory-worker" / "main.sh").read_text(encoding="utf-8")
    marker = 'release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" "$release_reason"'
    pr_failure = main.split(marker, 1)[0]
    assert "provider_quota|provider_throttle|provider_failure" in pr_failure
    assert "release_reason=non-attributable-failure-handoff" in pr_failure
    assert 'release_reason="$(pr_agent_failure_reason "$ASSIGNED_PR_STAGE")"' in pr_failure


def test_repair_agent_failure_release_stays_bounded() -> None:
    """Renaming the reason keeps the exact-head retry accounting."""
    script = """
current_stage() { printf '%s\\n' 'factory:changes-requested'; }
replace_labels() { printf '%s\\n' "$3"; }
log() { :; }
git() { printf '%s\\n' 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'; }
gh() {
  if [[ "$1" == pr && "$2" == view ]]; then
    printf '%s\\n' '{"headRefOid":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","mergeable":"MERGEABLE","mergeStateStatus":"CLEAN"}'
    return 0
  fi
  return 0
}
release_target 2010 factory:changes-requested repair-agent-failed pr
"""
    assert _run_primitives(script) == "factory:changes-requested"


def test_repair_agent_failure_marker_counts_toward_the_exact_head_retry() -> None:
    """The Python retry ledger must consume the renamed repair marker."""
    marker = (
        f"<!-- {work_policy_base.MARKER_PREFIX}-factory-claim-released-v3:"
        f"pr-2010:worker:2000000000:repair-agent-failed:sha={HEAD}"
        ":stage=factory:changes-requested:conflicted=0 -->"
    )
    attempts = policy.parse_no_diff_attempts_from_comments(
        [{"body": marker, "author_association": "OWNER"}],
        now_epoch=2_000_000_100,
        reset_seconds=86_400,
    )

    assert [attempt.reason for attempt in attempts] == ["repair-agent-failed"]


def test_repair_agent_failure_is_infrastructure_attributed() -> None:
    """A dead repair agent is the factory's failure, not a code judgment."""
    assert "repair-agent-failed" in work_policy_base.INFRASTRUCTURE_REVIEW_FAILURE_REASONS
    assert "repair-agent-failed" in work_policy_base.TRANSIENT_REVIEW_FAILURE_REASONS


def test_every_worker_stages_the_review_lease_module() -> None:
    """The staged controller imports its lease helper from the same directory."""
    for name in (
        "free-model-factory-worker.sh",
        "free-model-factory-worker-primitives.sh",
        "nvidia-factory-worker.sh",
        "omniroute-factory-worker.sh",
    ):
        assert ".github/scripts/factory_review_lease.py" in staged_paths(
            SCRIPTS / name
        ), name

