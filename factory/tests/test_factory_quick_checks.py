"""Green picked checks open review; only the full CI run can open the merge."""

from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
quick = importlib.import_module("factory_quick_checks")
gate = importlib.import_module("factory_review_controller_checks")
ci = importlib.import_module("factory_work_controller_ci")

REPO, PR, HEAD, NEW_HEAD = "acme/widgets", 44, "a" * 40, "b" * 40
BRANCH = "factory/43-9-x"

@pytest.fixture(autouse=True)
def _readable_review_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake GitHub here serves no review history; read it as complete and undecided."""
    import factory_review_history

    monkeypatch.setattr(factory_review_history, "review_state_snapshot", lambda *_a: (True, None))


def check(name: str, conclusion: str | None = "success", run_id: int = 1) -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {"id": run_id, "name": name, "status": status, "conclusion": conclusion}


def ci_run(event: str, conclusion: str | None) -> dict[str, Any]:
    status = "completed" if conclusion else "queued"
    return {"event": event, "status": status, "conclusion": conclusion}


class Hub:
    """A pull request, its checks and its CI runs; a dispatch queues a CI run."""

    def __init__(self, *checks: dict[str, Any]) -> None:
        self.checks = list(checks)
        self.runs = [ci_run("pull_request", "success")]
        self.heads = [HEAD]  # successive PR reads; the last one repeats
        self.tip = HEAD
        self.source = REPO
        self.branch = BRANCH
        self.unreadable = ""
        self.dispatched: list[str] = []

    def fetch(self, path: str) -> object:
        if self.unreadable and self.unreadable in path:
            raise RuntimeError("HTTP 502")
        page = int(path.rpartition("&page=")[2]) if "&page=" in path else 1
        window = slice((page - 1) * quick.PAGE_SIZE, page * quick.PAGE_SIZE)
        if path == f"pulls/{PR}":
            head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
            return {
                "state": "open",
                "head": {"sha": head, "ref": self.branch, "repo": {"full_name": self.source}},
                "base": {"ref": "main", "repo": {"default_branch": "main"}},
            }
        if path.startswith("commits/") and "/check-runs?" in path:
            return {"total_count": len(self.checks), "check_runs": self.checks[window]}
        if path.startswith("actions/workflows/ci.yml/runs?"):
            assert f"head_sha={HEAD}" in path
            return {"total_count": len(self.runs), "workflow_runs": self.runs[window]}
        if path.startswith("git/ref/heads/"):
            return {"object": {"sha": self.tip}}
        if path == f"commits/{HEAD}":
            return {"commit": {"message": "Fix"}, "parents": [{"sha": "c" * 40}]}
        raise AssertionError(path)

    def dispatch(self, branch: str) -> None:
        self.dispatched.append(branch)
        self.runs.insert(0, ci_run("workflow_dispatch", None))

    def start(self, head: str = HEAD) -> tuple[str, str] | None:
        return quick.start_full_run(self.fetch, self.dispatch, repo=REPO, pr=PR, head=head)


@pytest.mark.parametrize(
    ("checks", "ready"),
    [
        ([check("Quick Checks"), check("Lint", "failure")], True),
        ([check("Quick Checks", None)], False),
        ([check("Quick Checks", "skipped")], False),
        ([check("Quick Checks", "failure")], False),
        ([check("Quick Checks", "cancelled")], False),
        ([check("Quick Checks", "neutral")], False),
        ([check("Quick Checks", run_id=1), check("Quick Checks", "failure", 2)], False),
        ([check("Quick Checks", "failure", 1), check("Quick Checks", run_id=2)], True),
        ([check("Quick Checks"), check("CI Summary", "failure")], False),
        ([check("Quick Checks"), check("CI Summary", None)], False),
        ([check("Quick Checks"), check("CI Summary")], False),
        ([check("Lint")], False),
        ([], False),
    ],
)
def test_only_green_picked_checks_without_the_full_check_are_full_ci_candidates(
    checks: list[dict[str, Any]], ready: bool
) -> None:
    assert (quick.picked_green_head(Hub(*checks).fetch, PR) == HEAD) is ready


def test_a_full_check_on_a_later_page_still_counts() -> None:
    fillers = [check(f"job {n}") for n in range(quick.PAGE_SIZE)]
    hub = Hub(check("Quick Checks"), *fillers, check("CI Summary", "failure"))
    assert quick.picked_green_head(hub.fetch, PR) is None


def test_a_moved_head_or_an_unreadable_answer_is_not_review_ready() -> None:
    moved = Hub(check("Quick Checks"))
    moved.heads = [HEAD, NEW_HEAD]
    assert quick.picked_green_head(moved.fetch, PR) is None
    for part in ("pulls/", "check-runs"):
        broken = Hub(check("Quick Checks"))
        broken.unreadable = part
        assert quick.picked_green_head(broken.fetch, PR) is None


def test_the_full_run_starts_once_while_it_is_in_flight() -> None:
    hub = Hub(check("Quick Checks"))
    assert [(hub.start() or ("",))[0] for _ in range(3)] == [
        quick.FULL_RUN_DISPATCHED,
        quick.FULL_RUN_RUNNING,
        quick.FULL_RUN_RUNNING,
    ]
    assert hub.dispatched == [BRANCH]


@pytest.mark.parametrize(
    ("runs", "starts"),
    [
        ([], True),
        ([ci_run("workflow_dispatch", "cancelled")], True),
        ([ci_run("workflow_dispatch", "success")], False),
        ([ci_run("workflow_dispatch", "failure")], False),
        ([ci_run("pull_request", None)], False),
    ],
)
def test_a_finished_full_run_is_not_repeated(runs: list[dict[str, Any]], starts: bool) -> None:
    hub = Hub(check("Quick Checks"))
    hub.runs = runs
    assert hub.start() is not None
    assert bool(hub.dispatched) is starts


def test_nothing_starts_for_a_stale_foreign_or_unproven_head() -> None:
    def hub(**changes: Any) -> Hub:
        found = Hub(check("Quick Checks"))
        vars(found).update(changes)
        return found

    for held in (
        hub(tip=NEW_HEAD),
        hub(source="fork/widgets"),
        hub(branch="main"),
        hub(unreadable="/runs?"),
        hub(unreadable="git/ref"),
    ):
        assert (held.start() or ("",))[0] == quick.FULL_RUN_HELD
        assert held.dispatched == []
    stale = hub(heads=[NEW_HEAD])
    assert stale.start(HEAD) is None and stale.dispatched == []
    full = Hub(check("CI Summary"))
    assert full.start() is None and full.dispatched == []


def test_work_controller_does_not_open_review_on_quick_green() -> None:
    for text in ("", "[]"):
        assert ci.required_checks_outcome(lambda: text) == "waiting"

    def unasked() -> str | None:
        pytest.fail("a reported required check decides by itself")

    assert ci.required_checks_outcome(lambda: '[{"state":"FAILURE"}]', unasked) == "failed"
    assert ci.required_checks_outcome(lambda: "not json", unasked) == "waiting"


def test_merge_gate_waits_when_only_the_picked_checks_reported() -> None:
    def decision(**states: str) -> str:
        rows = [{"name": n.replace("_", " "), "state": s} for n, s in states.items()]
        return str(gate.interpret_reported_checks(rows, advisory=set())["decision"])

    assert decision(Quick_Checks="SUCCESS", Lint="SUCCESS") == "retry"
    assert decision(Quick_Checks="SUCCESS", CI_Summary="SUCCESS") == "pass"
    assert decision(Quick_Checks="SUCCESS", CI_Summary="FAILURE") == "deny"
    assert decision(Lint="SUCCESS") == "pass"


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The review controller with one approved PR parked in the CI stage."""
    spec = importlib.util.spec_from_file_location(
        "factory_review_controller_quick", SCRIPTS / "factory-review-controller.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    labels = [{"name": n} for n in ("factory", "factory:unowned", "factory:ci")]
    payload = {
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": HEAD,
        "headRefName": BRANCH,
        "body": "Worker: opencode-free-model-factory-43",
        "labels": labels,
    }
    comments = [
        module.head_contributor_marker(pr=PR, head=HEAD, worker="43", epoch=1),
        module.review_marker(pr=PR, head=HEAD, reviewer="17", producer="43", verdict="approve"),
    ]
    module.stages = []
    for name, value in {
        "REPO": REPO,
        "pr_json": lambda _pr: payload,
        "review_comment_bodies": lambda _pr: comments,
        "model_comment_bodies": lambda _pr: [],
        "formal_head_approval": lambda *_a: True,
        "set_review_approval_visibility": lambda *_a: None,
        "post_review_comment": lambda **_k: None,
        "linked_issue_for_pr": lambda *_a: None,
        "replace_factory_labels": lambda _n, _owner, stage: module.stages.append(stage),
    }.items():
        monkeypatch.setattr(module, name, value)
    return module


def connect(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, hub: Hub, mechanical: str = ""
) -> None:
    """Answer the controller's reads, required-check gate and dispatch from ``hub``."""

    def required(_pr: int) -> dict[str, str]:
        full = [row["conclusion"] for row in hub.checks if row["name"] == quick.FULL_CHECK]
        if not full:
            return dict(gate.gate_result("retry", gate.NO_REQUIRED_CHECKS_REASON))
        return {"decision": "pass" if full == ["success"] else "deny", "reason": f"full {full}"}

    def merge_gate(pr: int, _head: str, **_kwargs: object) -> dict[str, str]:
        return (
            {"decision": mechanical, "reason": "pull request has merge conflicts"}
            if mechanical
            else required(pr)
        )

    def run_gh(args: list[str], **_kwargs: object) -> str:
        assert args[:3] == ["workflow", "run", "ci.yml"]
        hub.dispatch(args[args.index("--ref") + 1])
        return ""

    monkeypatch.setattr(module, "repo_fetch", hub.fetch)
    monkeypatch.setattr(module, "required_checks_gate", required)
    monkeypatch.setattr(module, "mechanical_merge_gate", merge_gate)
    monkeypatch.setattr(module, "run_gh", run_gh)


@pytest.mark.parametrize(
    ("full", "stage"),
    [("success", "factory:ready"), ("failure", "factory:changes-requested")],
)
def test_approved_head_gets_one_full_run_whose_result_decides(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType, full: str, stage: str
) -> None:
    hub = Hub(check("Quick Checks"))
    connect(monkeypatch, controller, hub)

    assert controller.reconcile_ci_pr(PR)["status"] == quick.FULL_RUN_DISPATCHED
    assert controller.reconcile_ci_pr(PR)["status"] == quick.FULL_RUN_RUNNING
    assert hub.dispatched == [BRANCH] and controller.stages == []

    hub.runs[0] = ci_run("workflow_dispatch", full)
    hub.checks.append(check("CI Summary", full, 2))
    controller.reconcile_ci_pr(PR)
    assert controller.stages == [stage]
    assert hub.dispatched == [BRANCH]


def test_unreviewed_head_waits_for_one_owed_full_run(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType
) -> None:
    hub = Hub(check("Quick Checks"))
    connect(monkeypatch, controller, hub)
    monkeypatch.setattr(controller, "review_comment_bodies", lambda _pr: [])

    assert controller.reconcile_ci_pr(PR)["status"] == quick.FULL_RUN_DISPATCHED
    assert controller.reconcile_ci_pr(PR)["status"] == quick.FULL_RUN_RUNNING
    assert hub.dispatched == [BRANCH] and controller.stages == []

    hub.runs[0] = ci_run("workflow_dispatch", "success")
    hub.checks.append(check("CI Summary", "success", 2))
    assert controller.reconcile_ci_pr(PR)["status"] == "review"
    assert controller.stages == ["factory:review"] and hub.dispatched == [BRANCH]


def test_existing_review_label_cannot_skip_the_owed_run(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType
) -> None:
    hub = Hub(check("Quick Checks"))
    connect(monkeypatch, controller, hub)
    controller.pr_json(PR)["labels"][-1]["name"] = "factory:review"

    assert controller.reconcile_ci_pr(PR)["status"] == quick.FULL_RUN_DISPATCHED
    assert hub.dispatched == [BRANCH]


def test_ready_pr_without_quick_checks_waits_as_before(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType
) -> None:
    hub = Hub(check("Lint"))
    connect(monkeypatch, controller, hub)
    assert controller.reconcile_ci_pr(PR) == {
        "pr": PR,
        "status": "retry-ci",
        "reason": gate.NO_REQUIRED_CHECKS_REASON,
    }
    assert hub.dispatched == [] and controller.stages == []


def test_ready_stage_starts_the_owed_run_but_never_authorizes(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType
) -> None:
    hub = Hub(check("Quick Checks"))
    connect(monkeypatch, controller, hub)
    ready = controller.pr_json(PR)
    ready["labels"] = [{"name": n} for n in ("factory", "factory:unowned", "factory:ready")]
    monkeypatch.setattr(controller, "outside_claim", lambda *_a: None)
    monkeypatch.setattr(
        controller, "_carry", SimpleNamespace(approval=lambda *_a, **_k: ({"17"}, None))
    )
    monkeypatch.setattr(controller, "exact_head_provenance", lambda **_k: ({"43"}, True))
    monkeypatch.setattr(controller, "head_has_authorized_approval", lambda **_k: True)

    for _ in range(2):
        assert controller.authorize_ready(PR)["authorized"] is False
    assert hub.dispatched == [BRANCH] and controller.stages == []


def test_legacy_reviewer_note_cannot_supply_a_ci_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("legacy review note read CI"))
    assert quick.main(["review-note", "--pr", str(PR)]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("conclusion", "decision", "outcome"),
    [("success", "pass", "passed"), ("failure", "deny", "failed"), (None, "retry", "waiting")],
)
def test_dispatched_ci_summary_missing_from_gh_reaches_both_gates(
    monkeypatch: pytest.MonkeyPatch,
    controller: ModuleType,
    conclusion: str | None,
    decision: str,
    outcome: str,
) -> None:
    """``gh pr checks`` omits workflow_dispatch checks, so REST decides them."""
    full = check(quick.FULL_CHECK, conclusion or "success", 2)
    if conclusion is None:
        full["status"] = "in_progress"
    hub = Hub(check(quick.QUICK_CHECK), full)
    monkeypatch.setattr(controller, "repo_fetch", hub.fetch)
    monkeypatch.setattr(controller, "advisory_check_names", lambda: set())
    answers = {
        True: (True, None, subprocess.CompletedProcess([], 1, "", "no required checks reported")),
        False: (
            True,
            [{"name": quick.QUICK_CHECK, "state": "SUCCESS"}],
            subprocess.CompletedProcess([], 0, "", ""),
        ),
    }
    monkeypatch.setattr(controller, "_checks_payload", lambda args: answers["--required" in args])

    assert controller.required_checks_gate(PR)["decision"] == decision
    assert (
        ci.required_checks_outcome(
            lambda: "[]",
            lambda: quick.dispatched_full_state(hub.fetch, PR),
        )
        == outcome
    )


def test_red_dispatched_ci_summary_sends_a_ready_pr_to_repair(
    monkeypatch: pytest.MonkeyPatch, controller: ModuleType
) -> None:
    """``gh`` lists no required checks at all; the REST read alone turns the PR red."""
    hub = Hub(check(quick.QUICK_CHECK), check(quick.FULL_CHECK, "failure", 2))
    gate_under_test = controller.required_checks_gate
    connect(monkeypatch, controller, hub)
    ready = controller.pr_json(PR)
    ready["labels"] = [{"name": n} for n in ("factory", "factory:unowned", "factory:ready")]
    monkeypatch.setattr(controller, "required_checks_gate", gate_under_test)
    monkeypatch.setattr(
        controller,
        "mechanical_merge_gate",
        lambda pr, _head, **_k: controller.required_checks_gate(pr),
    )
    nothing = subprocess.CompletedProcess([], 1, "", "no required checks reported")
    monkeypatch.setattr(controller, "_checks_payload", lambda _args: (True, None, nothing))
    monkeypatch.setattr(controller, "advisory_check_names", lambda: set())
    monkeypatch.setattr(controller, "outside_claim", lambda *_a: None)
    monkeypatch.setattr(
        controller, "_carry", SimpleNamespace(approval=lambda *_a, **_k: ({"17"}, None))
    )
    monkeypatch.setattr(controller, "exact_head_provenance", lambda **_k: ({"43"}, True))
    monkeypatch.setattr(controller, "head_has_authorized_approval", lambda **_k: True)

    assert controller.authorize_ready(PR)["authorized"] is False
    assert controller.stages == ["factory:changes-requested"]
    assert hub.dispatched == []


def test_a_green_full_run_is_judged_when_gh_reported_nothing() -> None:
    settle = importlib.import_module("factory_review_controller_checks").settle_full_run
    seen: list[Any] = []
    waiting = {"decision": "retry", "reason": "owed"}
    settle(
        waiting,
        {"owed"},
        lambda: (True, None, None),
        lambda checks: seen.append(checks) or waiting,
        lambda: "SUCCESS",
    )
    assert seen == [[{"name": quick.FULL_CHECK, "state": "SUCCESS"}]]
