"""Repair verdicts, durable findings and review lease recovery."""
from __future__ import annotations

from typing import Any

import pytest
from pytest import MonkeyPatch
from tests.review_gate_support import (
    MOVED_HEAD,
    SCRIPTS,
)
from tests.review_gate_support import (
    REVIEWED_HEAD as REVIEWED_HEAD,
)
from tests.review_gate_support import (
    load_review_controller as load_review_controller,
)
from tests.review_gate_support import (
    pr_payload as pr_payload,
)
from tests.review_gate_support import (
    producer_contribution as producer_contribution,
)
from tests.review_gate_support import (
    review_marker as review_marker,
)
from tests.review_gate_support import (
    wire_controller as wire_controller,
)
from tests.shell_split_support import entry_plus_modules, staged_paths
from tests.workflow_files import adopter_view

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

def test_stale_reject_cannot_close_new_head(monkeypatch: MonkeyPatch) -> None:
    """A stale REJECT cannot close the new head; it waits in CI stage (#887)."""
    module = load_review_controller()
    moved = pr_payload(worker="17", head=MOVED_HEAD, branch_worker="43")
    transitions, _posted, commands = wire_controller(monkeypatch, module, [moved], include_diff_inspection=True)
    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="reject",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )
    assert result["status"] == "stale-head"
    assert transitions[-1]["pr_stage"] == "factory:ci"
    assert ["pr", "close", "1390", "--repo", module.REPO] not in commands


def test_controller_routes_repair_to_changes_requested(
    monkeypatch: MonkeyPatch,
) -> None:
    """Actionable semantic findings become repair work, not ready work."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(monkeypatch, module, [payload], include_diff_inspection=True)
    events: list[str] = []
    monkeypatch.setattr(
        module,
        "post_review_comment",
        lambda **kwargs: (events.append("comment"), posted.append(kwargs)),
    )
    monkeypatch.setattr(
        module,
        "transition_pr_and_linked_issue",
        lambda **kwargs: (events.append("transition"), transitions.append(kwargs)),
    )
    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="repair",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )
    assert result["status"] == "repair"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert events == ["comment", "transition"]
    assert posted[-1]["excerpt"] == "git diff HEAD~1\nsemantic findings"
    assert posted[-1]["marker"] == review_marker(
        pr=1390, head=REVIEWED_HEAD, reviewer="17", producer="43", verdict="repair"
    )


@pytest.mark.parametrize(
    "findings",
    [
        "",
        "   \n\t",
        "FACTORY_GATE_BLOCKED",
        "Semantic blockers remain.\nRepair required.",
        "Semantic blockers remain. The PR is returning to repair.",
    ],
)
def test_controller_refuses_repair_without_actionable_findings(
    monkeypatch: MonkeyPatch, findings: str
) -> None:
    """A repair verdict without durable instructions remains an unsuccessful review."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(monkeypatch, module, [payload])
    monkeypatch.setattr(module, "review_excerpt", lambda _path, **_kwargs: findings)

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="repair",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/opencode-factory-17.sanitized.log",
    )

    assert result["status"] == "insufficient-review-findings"
    assert len(posted) == 1
    assert posted[0]["verdict"] == "not-ready"
    assert posted[0]["marker"] is None
    assert posted[0]["excerpt"] == ""
    assert len(transitions) == 1
    assert transitions[0]["pr_stage"] == "factory:review"


def test_controller_refuses_repair_when_findings_cannot_be_persisted(
    monkeypatch: MonkeyPatch,
) -> None:
    """A failed GitHub comment cannot produce an actionable repair handoff."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(monkeypatch, module, [payload])

    def fail_comment(**_kwargs: object) -> None:
        raise RuntimeError("GitHub comment write failed")

    monkeypatch.setattr(module, "post_review_comment", fail_comment)

    with pytest.raises(RuntimeError, match="GitHub comment write failed"):
        module.handle_review(
            worker="17",
            pr_number=1390,
            verdict="repair",
            reviewed_head=REVIEWED_HEAD,
            review_log="/tmp/opencode-factory-17.sanitized.log",
        )

    assert posted == []
    assert transitions == []


def test_controller_allows_approval_without_findings(monkeypatch: MonkeyPatch) -> None:
    """A clean semantic approval does not need a detailed findings payload, but requires diff inspection."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, _posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        comments=producer_contribution(),
        include_diff_inspection=True,
    )
    # Diff inspection evidence is required even without detailed findings
    monkeypatch.setattr(module, "review_excerpt", lambda _path, **_kwargs: "gh pr diff\n")

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log=None,
    )

    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"


def test_controller_refuses_rejection_without_actionable_findings(
    monkeypatch: MonkeyPatch,
) -> None:
    """Destructive rejection also requires durable discoverable findings."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, commands = wire_controller(monkeypatch, module, [payload])
    monkeypatch.setattr(module, "review_excerpt", lambda _path, **_kwargs: "")

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="reject",
        reviewed_head=REVIEWED_HEAD,
        review_log=None,
    )

    assert result["status"] == "insufficient-review-findings"
    assert len(posted) == 1
    assert posted[0]["verdict"] == "not-ready"
    assert posted[0]["marker"] is None
    assert posted[0]["excerpt"] == ""
    assert len(transitions) == 1
    assert transitions[0]["pr_stage"] == "factory:review"
    assert not any("close" in command for command in commands)


def test_controller_reject_closes_without_reopening(monkeypatch: MonkeyPatch) -> None:
    """Independent rejection closes known-bad work and never issues a reopen command."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, _posted, commands = wire_controller(monkeypatch, module, [payload])
    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="reject",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )
    assert result["status"] == "rejected"
    assert transitions[-1]["pr_stage"] == "factory:blocked"
    assert ["pr", "close", "1390", "--repo", module.REPO] in commands
    assert not any("reopen" in arg for command in commands for arg in command)


def test_worker_stages_trusted_controller_and_submits_exact_reviewed_head() -> None:
    """The reviewed branch cannot replace the controller or forge which head was inspected."""
    source = entry_plus_modules(SCRIPTS / "free-model-factory-worker.sh", "free-model-factory-worker")
    assert "stage_trusted_review_controller" in source
    staged = staged_paths(SCRIPTS / "free-model-factory-worker.sh")
    assert ".github/scripts/factory-review-controller.py" in staged
    assert ".github/scripts/factory_review_policy.py" in staged
    assert ".github/scripts/factory_model_trailer.py" in staged
    assert 'python3 "$TRUSTED_REVIEW_CONTROLLER" review' in source
    assert '--reviewed-head "$EXPECTED_HEAD"' in source
    assert '--verdict "$verdict"' in source
    assert "last_token=" in source
    assert "tail -n 1" in source
    final_review_path = source[source.index("review_log=") :]
    assert "machine_merge_gates_pass" not in final_review_path
    assert "'factory:ready'" not in final_review_path


def test_dispatcher_requires_controller_authorization_before_merge() -> None:
    """The dispatcher never merges; the serialized drain authorizes every merge."""
    dispatcher = adopter_view("fixed-model-factory-dispatch.yml")
    assert "gh pr merge" not in dispatcher
    source = adopter_view("factory-ready-merge-drain.yml")
    authorization = 'python3 "$review_controller" authorized --pr "$pr"'
    merge = 'gh pr merge "$pr"'
    assert authorization in source
    assert merge in source
    assert source.index(authorization) < source.index(merge)
    assert '== "$expected_head"' in source


def test_validate_review_lease_returns_already_ready_for_promoted_pr() -> None:
    """Review lease validation gracefully handles PRs promoted to factory:ready."""
    module = load_review_controller()
    pr = {
        "state": "OPEN",
        "labels": [
            {"name": "factory"},
            {"name": "factory:43"},
            {"name": "factory:ready"},
        ],
    }
    result = module.validate_review_lease(1972, "43", pr)
    assert result == {"status": "already-ready"}


def test_handle_review_skips_when_pr_already_ready(monkeypatch: MonkeyPatch) -> None:
    """A review session on a PR already promoted to ready returns a skip status."""
    module = load_review_controller()

    def pr_already_ready(_pr: int) -> dict[str, Any]:
        return {
            "state": "OPEN",
            "headRefOid": REVIEWED_HEAD,
            "headRefName": "factory/43-1972-opencode-free",
            "body": "Closes #1972.\nWorker: opencode-free-model-factory-43",
            "labels": [
                {"name": "factory"},
                {"name": "factory:43"},
                {"name": "factory:ready"},
            ],
        }

    monkeypatch.setattr(module, "pr_json", pr_already_ready)
    monkeypatch.setattr(
        module, "target_owned_by_worker", lambda _number, _worker: True
    )
    result = module.handle_review(
        worker="43",
        pr_number=1972,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )
    assert result == {"status": "already-ready"}


def test_validate_review_lease_rejects_closed_pr() -> None:
    """Closed PRs cannot be reviewed regardless of labels."""
    module = load_review_controller()
    pr = {
        "state": "CLOSED",
        "labels": [
            {"name": "factory"},
            {"name": "factory:43"},
            {"name": "factory:review"},
        ],
    }
    with pytest.raises(RuntimeError, match="is not open"):
        module.validate_review_lease(1972, "43", pr)


def test_validate_review_lease_rejects_unleased_pr() -> None:
    """PRs not leased to the claiming worker are rejected."""
    module = load_review_controller()
    pr = {
        "state": "OPEN",
        "labels": [
            {"name": "factory"},
            {"name": "factory:43"},
            {"name": "factory:review"},
        ],
    }
    with pytest.raises(RuntimeError, match="not exclusively leased"):
        module.validate_review_lease(1972, "17", pr)
