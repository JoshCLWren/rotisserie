"""Approval visibility, runtime provenance and clean base merges."""
from __future__ import annotations

import pytest
from pytest import MonkeyPatch
from tests.workflow_files import adopter_view
from tests.shell_split_support import entry_plus_modules

from tests.review_gate_merge_support import MERGE_HEAD, OURS, _merge_world

from tests.review_gate_support import (
    MOVED_HEAD,
    REVIEWED_HEAD,
    SCRIPTS,
    agent_model_author_marker,
    load_review_controller,
    pr_payload,
    producer_contribution,
    review_gate_fixture,
    wire_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")


def test_controller_projects_approval_after_authorized_ready(
    monkeypatch: MonkeyPatch,
) -> None:
    """Only a fully authorized exact-head review can project approval."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload, payload],
        comments=producer_contribution(),
        mechanical=True,
        include_diff_inspection=True,
    )
    projections: list[tuple[int, str, str]] = []
    monkeypatch.setattr(
        module, "set_review_approval_visibility",
        lambda number, head: projections.append(
            (number, head, str(transitions[-1]["pr_stage"]))
        ),
    )
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "ready"
    assert projections == [(1390, REVIEWED_HEAD, "factory:ready")]
    assert posted and posted[-1]["acceptance_marker"] is not None


def test_controller_never_projects_unverified_approval(
    monkeypatch: MonkeyPatch,
) -> None:
    """A failed provenance gate cannot emit the informational approved label."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, _posted, _commands = wire_controller(
        monkeypatch, module, [payload],
        comments=producer_contribution(),
        mechanical=True,
    )
    projections: list[tuple[int, str]] = []
    monkeypatch.setattr(
        module, "set_review_approval_visibility",
        lambda number, head: projections.append((number, head)),
    )
    monkeypatch.setattr(module, "review_eligibility", lambda *_a, **_kw: review_gate_fixture("self-review"))
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "self-review"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert projections == []


def test_controller_approval_visibility_rejects_stale_head_or_repair_stage(
    monkeypatch: MonkeyPatch,
) -> None:
    """Only live accepted review heads can receive an informational label."""
    module = load_review_controller()
    writes: list[object] = []
    monkeypatch.setattr(
        module, "run_gh",
        lambda args, *, input_json=None: writes.append((args, input_json)),
    )
    monkeypatch.setattr(
        module, "pr_json",
        lambda _pr: {"state": "OPEN", "headRefOid": MOVED_HEAD},
    )
    module.set_review_approval_visibility(4613, REVIEWED_HEAD)
    assert writes == []
    monkeypatch.setattr(
        module, "pr_json",
        lambda _pr: {"state": "OPEN", "headRefOid": REVIEWED_HEAD},
    )
    for stage in ("factory:building", "factory:changes-requested"):
        monkeypatch.setattr(
            module, "target_json",
            lambda _pr, stage=stage: {"body": "", "labels": [stage]},
        )
        module.set_review_approval_visibility(4613, REVIEWED_HEAD)
    assert writes == []


def test_controller_repair_transition_clears_stale_approved_label(
    monkeypatch: MonkeyPatch,
) -> None:
    """A later actionable repair never retains an earlier approval label."""
    module = load_review_controller()
    writes: list[object] = []
    monkeypatch.setattr(
        module, "target_json",
        lambda _pr: {"body": "", "labels": [
            "factory", "factory:review", "factory:unowned",
            "factory:approved", "bug",
        ]},
    )
    monkeypatch.setattr(
        module, "run_gh",
        lambda args, *, input_json=None: writes.append(input_json),
    )
    module.replace_factory_labels(
        4613, "factory:unowned", "factory:changes-requested"
    )
    assert writes
    assert "factory:approved" not in writes[0]["labels"]
    assert "bug" in writes[0]["labels"]


def test_review_route_provenance_records_executed_openrouter_composite(
    monkeypatch: MonkeyPatch,
) -> None:
    """A reviewing worker's coding pin is not its executed review model."""
    module = load_review_controller()
    monkeypatch.setattr(
        module, "roster_model_for_worker", lambda _worker: "thinkingmachines/inkling:free"
    )
    for key in ("FACTORY_SOURCE", "FACTORY_MODEL", "FACTORY_RUNTIME_MODEL"):
        monkeypatch.delenv(key, raising=False)
    assert module.model_for_trusted_review_session("52") == "thinkingmachines/inkling:free"

    monkeypatch.setenv("FACTORY_SOURCE", "openrouter-free")
    monkeypatch.setenv("FACTORY_MODEL", "openrouter/free")
    monkeypatch.setenv("FACTORY_RUNTIME_MODEL", "openrouter/free")
    assert module.model_for_trusted_review_session("52") == "openrouter/free"

    author = agent_model_author_marker(
        pr=4922, head=REVIEWED_HEAD, model="thinkingmachines/inkling:free", agent="96"
    )
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [author])
    sent: list[list[str]] = []
    monkeypatch.setattr(module, "run_gh", lambda args, **_kw: sent.append(args))
    marker = module.persist_cross_model_review_marker(
        pr_number=4922, head=REVIEWED_HEAD, reviewer="52"
    )
    assert marker is not None
    assert "reviewer-openrouter+free:" in marker
    assert sent and sent[-1][-1] == marker


def test_review_route_rejects_inconsistent_runtime_provenance(
    monkeypatch: MonkeyPatch,
) -> None:
    """A composite reviewer marker cannot be written for a mismatched lane."""
    module = load_review_controller()
    monkeypatch.setenv("FACTORY_SOURCE", "opencode-free")
    monkeypatch.setenv("FACTORY_MODEL", "openrouter/free")
    monkeypatch.setenv("FACTORY_RUNTIME_MODEL", "openrouter/free")
    with pytest.raises(RuntimeError, match="inconsistent dedicated"):
        module.model_for_trusted_review_session("52")

    monkeypatch.setenv("FACTORY_SOURCE", "openrouter-free")
    monkeypatch.setenv("FACTORY_RUNTIME_MODEL", "openrouter/other:free")
    with pytest.raises(RuntimeError, match="inconsistent dedicated"):
        module.model_for_trusted_review_session("52")


def test_review_restores_per_worker_provider_instead_of_a_shared_composite() -> None:
    """Review must not force all independent workers onto one quota domain."""
    workflow = adopter_view("free-model-factory-run.yml")
    assert "reason='exact-head-semantic-review-only'" not in workflow
    assert "Register composite OpenRouter model for semantic review only" not in workflow
    assert "Factory $worker: routing leased semantic review via" not in workflow
    # Each worker's provider comes from its generated slot (#5213).
    lane = workflow.split("- name: Resolve executor slot policy", 1)[1].split("- name:", 1)[0]
    assert "factory_worker_slots.py" in lane
    assert 'source="$(jq -er \'.source\' <<< "$slot")"' in lane
    assert 'echo "source=$source"' in lane
    assert 'echo "runtime_model=$runtime_model"' in lane


def test_review_uses_existing_model_preflight_and_provider_rotation() -> None:
    """Review uses the same catalog selection and real work invocation as coding."""
    workflow = adopter_view("free-model-factory-run.yml")
    assert '[[ "${RUNTIME_MODEL:-}" != \'openrouter/free\' ]]' not in workflow
    # Review and coding share one dispatch-time catalog selection and in-lease fleet failover.
    selector = workflow.split("- name: Select execution candidate at dispatch time", 1)[1]
    selector = selector.split("- name:", 1)[0]
    selector += (SCRIPTS / "free-model-factory-select-candidate.sh").read_text()
    assert "fleet_fallback()" in selector
    assert 'echo "runtime_model=$runtime_model"' in selector
    assert "FACTORY_RUNTIME_MODEL: ${{ steps.executor.outputs.runtime_model" in workflow
    worker = entry_plus_modules(SCRIPTS / "free-model-factory-worker.sh", "free-model-factory-worker")
    assert "select_next_eligible_model" in worker


def test_update_branch_merge_keeps_the_pr_side_parent(monkeypatch: MonkeyPatch) -> None:
    module = load_review_controller()
    reads = _merge_world(
        module, monkeypatch, brought_in=["a.rs", "gone.rs"], beyond_base=["pr_only.rs"]
    )
    assert module.clean_base_merge_parent(MERGE_HEAD, base_branch="main") == OURS
    # Four reads in total, independent of how many files the merge touched.
    assert len(reads) == 4


@pytest.mark.parametrize(
    ("brought_in", "beyond_base", "parents", "on_base"),
    [
        # A file the merge changed also differs from main: conflict resolution or an edit.
        (["a.rs"], ["a.rs"], None, "ahead"),
        # Not a merge.
        ([], [], [OURS], "ahead"),
        # The other parent is not on the default branch.
        ([], [], None, "diverged"),
    ],
)  # fmt: skip
def test_anything_but_a_clean_base_merge_fails_closed(
    monkeypatch: MonkeyPatch,
    brought_in: list[str],
    beyond_base: list[str],
    parents: list[str] | None,
    on_base: str,
) -> None:
    module = load_review_controller()
    _merge_world(
        module, monkeypatch, brought_in=brought_in, beyond_base=beyond_base,
        parents=parents, on_base=on_base,
    )  # fmt: skip
    assert module.clean_base_merge_parent(MERGE_HEAD, base_branch="main") is None
    assert module.clean_base_merge_parent(MERGE_HEAD, base_branch="") is None


def test_attestation_inherits_the_author_through_a_clean_base_merge(
    monkeypatch: MonkeyPatch,
) -> None:
    module = load_review_controller()
    monkeypatch.setattr(module, "labels_of", lambda _pr: {"factory"})
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(
        module,
        "current_head_author_identity",
        lambda _c, *, pr, head: ("opencode-go-hy4-flash-free", "43") if head == OURS else None,
    )
    monkeypatch.setattr(
        module,
        "clean_base_merge_parent",
        lambda head, *, base_branch: OURS if head == MERGE_HEAD and base_branch == "main" else None,
    )
    posted: list[list[str]] = []
    monkeypatch.setattr(module, "run_gh", lambda args, **_kw: posted.append(args))
    identity = module.attest_exact_head_author(
        pr_number=7, head=MERGE_HEAD, pr={"baseRefName": "main"}
    )
    assert identity == ("opencode-go-hy4-flash-free", "43")
    [comment] = posted
    assert f"head-{MERGE_HEAD}" in comment[-1] and "agent-43" in comment[-1]
