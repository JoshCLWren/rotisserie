"""A semantic approval survives a pure sync head, and only a pure sync head (#520)."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import factory_outside_approval as outside
import factory_review_policy as policy
import factory_semantic_carry as carry
import pytest
from pytest import MonkeyPatch

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

PR = 44
OLD = "b" * 40
NEW = "a" * 40
BASE_PARENT = "c" * 40

PATCH = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -10,3 +10,4 @@ def f():\n"
    "     keep = 1\n-    old = 2\n+    new = 3\n+    more = 4\n     tail = 5\n"
)
# The same change after a rebase: other hunk offsets, function label and index line.
REBASED = (
    "diff --git a/app.py b/app.py\nindex 111..222 100644\n--- a/app.py\n+++ b/app.py\n"
    "@@ -42,3 +42,4 @@ def g():\n     keep = 1\n-    old = 2\n+    new = 3\n+    more = 4\n"
    "     tail = 5\n"
)
CHANGED = REBASED.replace("+    more = 4", "+    more = 40")
INDENT_ONLY = REBASED.replace("+    more = 4", "+      more = 4")
MARKERED = REBASED.replace("+    more = 4\n", "+<<<<<<< HEAD\n+    more = 4\n")

@pytest.fixture(autouse=True)
def _readable_review_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake GitHub here serves no review history; read it as complete and undecided."""
    import factory_review_history

    monkeypatch.setattr(factory_review_history, "review_state_snapshot", lambda *_a: (True, None))


def marker(
    head: str,
    *,
    verdict: str = "approve",
    reviewer: str = "82",
    producer: str = "11",
    pr: int = PR,
) -> str:
    return (
        policy.review_marker(
            pr=pr, head=head, reviewer=reviewer, producer=producer, verdict=verdict
        )
        + "\n\n### Factory semantic review · APPROVE"
    )


def decide(**overrides: Any) -> carry.CarryDecision:
    call: dict[str, Any] = {
        "approved_diff": PATCH,
        "current_diff": REBASED,
        "base_side_paths": ["docs/guide.md"],
        "resolutions": (),
    }
    call.update(overrides)
    return carry.decide(**call)


class FakeAPI:
    """Compare/commits/contents reads keyed by head, for one candidate sync."""

    def __init__(
        self,
        *,
        diffs: dict[str, str | None] | None = None,
        base_files: list[str] | None = None,
        new_parents: tuple[str, ...] = (OLD,),
        blobs: dict[tuple[str, str], str] | None = None,
        base_files_present: bool = True,
        unrelated_head: bool = False,
    ) -> None:
        self.diffs = diffs if diffs is not None else {OLD: PATCH, NEW: REBASED}
        self.base_files = base_files or []
        self.new_parents = new_parents
        self.blobs = blobs or {}
        self.base_files_present = base_files_present
        self.unrelated_head = unrelated_head
        self.diff_calls: list[str] = []

    def diff_fetch(self, path: str) -> str | None:
        self.diff_calls.append(path)
        return self.diffs.get(path.rsplit("...", 1)[1])

    def fetch(self, path: str) -> object:
        if path.startswith("compare/"):
            if path.endswith(f"...{NEW}"):
                if self.unrelated_head:
                    raise RuntimeError("404 Not Found")
                return {"status": "diverged", "merge_base_commit": {"sha": BASE_PARENT}}
            if not self.base_files_present:
                return {"status": "ahead"}
            return {"files": [{"filename": name} for name in self.base_files]}
        if path.startswith("commits/"):
            return {"sha": NEW, "parents": [{"sha": sha} for sha in self.new_parents]}
        if path.startswith("contents/"):
            raw, _, ref = path[len("contents/") :].partition("?ref=")
            blob = self.blobs.get((raw, ref))
            if blob is None:
                raise RuntimeError("404 Not Found")
            return {"sha": blob}
        raise AssertionError(f"unexpected fetch: {path}")

    def carried(self, comments: list[str]) -> set[str]:
        return carry.carried_approvers(
            comments,
            pr=PR,
            head=NEW,
            base_branch="main",
            fetch=self.fetch,
            diff_fetch=self.diff_fetch,
        )


def test_pure_rebase_patch_carries() -> None:
    found = decide()
    assert found.carried, found.reason
    assert found.patch_id == outside.patch_identity(PATCH)[0]  # type: ignore[index]


@pytest.mark.parametrize("current", [CHANGED, INDENT_ONLY])
def test_any_patch_change_voids_the_carry(current: str) -> None:
    assert not decide(current_diff=current).carried


def test_indentation_only_change_keeps_patch_id_but_changes_digest() -> None:
    approved, current = outside.patch_identity(PATCH), outside.patch_identity(INDENT_ONLY)
    assert approved is not None and current is not None
    assert approved[0] == current[0]
    assert approved[1] != current[1]


@pytest.mark.parametrize(
    "approved_diff,current_diff", [(None, REBASED), (PATCH, None), ("", REBASED), (PATCH, "  \n")]
)
def test_carry_never_happens_without_a_computed_diff(
    approved_diff: str | None, current_diff: str | None
) -> None:
    assert not decide(approved_diff=approved_diff, current_diff=current_diff).carried


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "frontend/package.json",
        "sub/Cargo.lock",
        "requirements-dev.txt",
        "pyproject.toml",
        "src/app.csproj",
        "config/app.yaml",
        ".config/settings.ini",
        ".github/workflows/ci.yml",
        ".github/actions/setup/action.yml",
        "Makefile",
        "docker-compose.yml",
        "tsconfig.json",
        ".env",
        "app.py",  # a path the reviewed patch itself changes
    ],
)
def test_execution_context_change_voids_the_carry(path: str) -> None:
    found = decide(base_side_paths=[path])
    assert not found.carried
    assert path in found.reason


@pytest.mark.parametrize("path", ["docs/guide.md", "README.md"])
def test_non_context_base_change_keeps_the_carry(path: str) -> None:
    assert decide(base_side_paths=[path]).carried


def test_base_side_paths_unknown_voids_the_carry() -> None:
    assert not decide(base_side_paths=None).carried


def test_substantive_conflict_resolution_voids_the_carry() -> None:
    found = decide(
        resolutions=[carry.Resolution("app.py", "merged-blob", ("ours-blob", "theirs-blob"))]
    )
    assert not found.carried
    assert "app.py" in found.reason


@pytest.mark.parametrize("matching", ["ours-blob", "theirs-blob"])
def test_resolution_identical_to_a_parent_carries(matching: str) -> None:
    found = decide(resolutions=[carry.Resolution("app.py", matching, ("ours-blob", "theirs-blob"))])
    assert found.carried, found.reason


def test_unknown_merge_resolution_voids_the_carry() -> None:
    assert not decide(resolutions=None).carried


def test_conflict_markers_in_the_patch_void_the_carry() -> None:
    assert not decide(approved_diff=MARKERED, current_diff=MARKERED).carried


def test_changed_paths_reads_headers_not_content() -> None:
    diff = PATCH + "+ ++ b/fake.py\n"
    assert carry.changed_paths(diff) == ("app.py",)
    deleted = PATCH.replace("+++ b/app.py", "+++ /dev/null")
    assert carry.changed_paths(deleted) == ("app.py",)
    assert carry.changed_paths("") is None
    assert carry.changed_paths("not a diff") is None
    quoted = PATCH.replace("b/app.py", '"b/app.py"')
    assert carry.changed_paths(quoted) is None


def test_pure_rebase_carries_in_the_comment_scan() -> None:
    assert FakeAPI().carried([marker(OLD)]) == {"82"}


def test_context_changing_sync_voids_in_the_comment_scan() -> None:
    assert FakeAPI(base_files=["package.json"]).carried([marker(OLD)]) == set()
    assert FakeAPI(base_files=["docs/guide.md"]).carried([marker(OLD)]) == {"82"}


def test_unreadable_base_side_diff_voids_in_the_comment_scan() -> None:
    assert FakeAPI(base_files_present=False).carried([marker(OLD)]) == set()


def test_merge_tip_conflict_resolution_voids_in_the_comment_scan() -> None:
    blobs = {("app.py", NEW): "merged", ("app.py", OLD): "ours", ("app.py", BASE_PARENT): "theirs"}
    api = FakeAPI(new_parents=(OLD, BASE_PARENT), blobs=blobs)
    assert api.carried([marker(OLD)]) == set()
    blobs[("app.py", NEW)] = "ours"
    assert FakeAPI(new_parents=(OLD, BASE_PARENT), blobs=blobs).carried([marker(OLD)]) == {"82"}


@pytest.mark.parametrize("later", ["repair", "reject"])
def test_a_later_change_request_vetoes_the_carry(later: str) -> None:
    api = FakeAPI()
    assert api.carried([marker(OLD), marker(OLD, verdict=later, reviewer="90")]) == set()


def test_a_change_request_before_the_approval_does_not_veto() -> None:
    api = FakeAPI()
    comments = [marker(OLD, verdict="repair", reviewer="90"), marker(OLD)]
    assert api.carried(comments) == {"82"}


def test_missing_diffs_carry_nothing_in_the_comment_scan() -> None:
    assert FakeAPI(diffs={OLD: PATCH, NEW: None}).carried([marker(OLD)]) == set()
    assert FakeAPI(diffs={OLD: None, NEW: REBASED}).carried([marker(OLD)]) == set()


def test_spoofed_markers_carry_nothing() -> None:
    api = FakeAPI()
    assert api.carried([marker(OLD, pr=PR + 1)]) == set()
    assert api.carried([f"Review notes\n{marker(OLD)}"]) == set()
    assert api.carried([marker(OLD), marker(NEW, verdict="repair")]) == set()


def test_exact_head_approval_is_not_reported_as_carried() -> None:
    api = FakeAPI()
    assert api.carried([marker(NEW)]) == set()


def test_approvers_never_fetch_without_an_older_approval(monkeypatch: MonkeyPatch) -> None:
    def explosive_fetch(_repo: str) -> carry.Fetch:
        def read(_path: str) -> object:
            raise AssertionError("no fetch expected")

        return read

    monkeypatch.setattr(carry, "_gh_fetch", explosive_fetch)
    assert carry.approvers([marker(NEW)], pr=PR, head=NEW, repo="acme/widgets") == {"82"}
    assert carry.approvers([], pr=PR, head=NEW, repo="acme/widgets") == set()


RECONCILE_COMMENTS = [
    {"user": {"login": "github-actions[bot]"}, "author_association": "NONE", "body": marker(OLD)}
]


def reconcile_pull(
    api: FakeAPI, *, stage: str = "factory:review", body: str = "Closes #9", reviewer: str = "82"
) -> tuple[dict[str, object], list[list[str]]]:
    labels = ["factory", stage, "factory:unowned"]
    comments = [{**row, "body": marker(OLD, reviewer=reviewer)} for row in RECONCILE_COMMENTS]

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "body": body,
                "labels": [{"name": name} for name in labels],
                "head": {"sha": NEW, "ref": "factory/11-9-x"},
                "base": {"ref": "main"},
            }
        if path.startswith("issues/"):
            return comments
        return api.fetch(path)

    written: list[list[str]] = []
    result = carry.reconcile(
        "acme/widgets",
        PR,
        fetch=fetch,
        diff_fetch=api.diff_fetch,
        put_labels=lambda _repo, _pr, names: written.append(names),
    )
    return result, written


def test_reconcile_never_mints_approved_on_a_pure_sync() -> None:
    result, written = reconcile_pull(FakeAPI())
    assert result["minted"] is False
    assert result["carried"] == ["82"]
    assert "exact-head canonical authorization required" in str(result["reason"])
    assert written == []


@pytest.mark.parametrize(
    "stage", ["factory:building", "factory:changes-requested", "factory:ready"]
)
def test_reconcile_never_touches_a_non_review_stage(stage: str) -> None:
    result, written = reconcile_pull(FakeAPI(), stage=stage)
    assert result["minted"] is False
    assert written == []


def test_reconcile_never_mints_for_the_producer() -> None:
    result, written = reconcile_pull(FakeAPI(), reviewer="11")
    assert result["minted"] is False
    assert written == []


def test_reconcile_skips_manual_only_prs() -> None:
    result, written = reconcile_pull(FakeAPI(), body="Please keep this manual.\nmanual-only")
    assert result["minted"] is False
    assert written == []


def load_controller() -> ModuleType:
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller_carry", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stub_carry(monkeypatch: MonkeyPatch, controller: ModuleType, approvers: set[str]) -> None:
    stub = SimpleNamespace(approval=lambda *_a, **_kw: carry.Approval(approvers, None))
    monkeypatch.setattr(controller, "_carry", stub)


def test_reconcile_ci_promotes_a_carried_approval_on_the_new_head(
    monkeypatch: MonkeyPatch,
) -> None:
    controller = load_controller()
    monkeypatch.setattr(
        controller,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": NEW,
            "headRefName": "factory/10-123-fix",
            "body": "Worker: opencode-free-model-factory-10",
            "labels": [{"name": "factory"}, {"name": "factory:unowned"}, {"name": "factory:ci"}],
        },
    )
    monkeypatch.setattr(
        controller, "required_checks_gate", lambda _pr: {"decision": "pass", "reason": "green"}
    )
    monkeypatch.setattr(
        controller,
        "review_comment_bodies",
        lambda _pr: [
            controller.head_contributor_marker(pr=PR, head=NEW, worker="10", epoch=1),
            marker(OLD, reviewer="82", producer="10"),
        ],
    )
    monkeypatch.setattr(
        controller,
        "mechanical_merge_gate",
        lambda _pr, _head: {"decision": "pass", "reason": "green"},
    )
    monkeypatch.setattr(controller, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(controller, "head_has_cross_model_review", lambda *_a, **_kw: True)
    _stub_carry(monkeypatch, controller, {"82"})
    monkeypatch.setattr(controller, "formal_head_approval", lambda *_a: True)
    monkeypatch.setattr(controller, "set_review_approval_visibility", lambda *_a: None)
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))

    result = controller.reconcile_ci_pr(PR)

    assert result["status"] == "ready"
    assert writes == [(PR, "factory:unowned", "factory:ready")]


def test_reconcile_ci_returns_to_review_when_the_carry_is_vetoed(
    monkeypatch: MonkeyPatch,
) -> None:
    controller = load_controller()
    monkeypatch.setattr(
        controller,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": NEW,
            "headRefName": "factory/10-123-fix",
            "body": "Worker: opencode-free-model-factory-10",
            "labels": [{"name": "factory"}, {"name": "factory:unowned"}, {"name": "factory:ci"}],
        },
    )
    monkeypatch.setattr(
        controller, "required_checks_gate", lambda _pr: {"decision": "pass", "reason": "green"}
    )
    monkeypatch.setattr(
        controller,
        "review_comment_bodies",
        lambda _pr: [
            controller.head_contributor_marker(pr=PR, head=NEW, worker="10", epoch=1),
            marker(OLD, reviewer="82", producer="10"),
        ],
    )
    monkeypatch.setattr(controller, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(controller, "head_has_cross_model_review", lambda *_a, **_kw: True)
    _stub_carry(monkeypatch, controller, set())
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))

    result = controller.reconcile_ci_pr(PR)

    assert result["status"] == "review"
    assert writes == [(PR, "factory:unowned", "factory:review")]


def test_authorize_ready_accepts_a_carried_approver(monkeypatch: MonkeyPatch) -> None:
    controller = load_controller()
    monkeypatch.setattr(controller, "formal_head_approval", lambda *_a: True)
    monkeypatch.setattr(controller, "mechanical_merge_gate", lambda _pr, _head, **_kw: {"decision": "pass", "reason": "ok"})
    monkeypatch.setattr(
        controller,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": NEW,
            "headRefName": "factory/43-1386-opencode-free",
            "body": "Closes #1386.\nWorker: opencode-free-model-factory-43",
            "labels": [
                {"name": "factory"},
                {"name": "factory:unowned"},
                {"name": "factory:ready"},
            ],
        },
    )
    monkeypatch.setattr(controller, "linked_issue_from_branch", lambda _branch: None)
    comments = [
        controller.head_contributor_marker(pr=PR, head=NEW, worker="43", epoch=1),
        marker(OLD, reviewer="17", producer="43"),
        controller.agent_model_author_marker(pr=PR, head=NEW, model="grok-4.6", agent="43"),
        controller.agent_model_review_marker(
            pr=PR,
            head=NEW,
            author_model="grok-4.6",
            reviewer_model="claude-opus-5-5",
            author_agent="43",
            reviewer_agent="17",
        ),
    ]
    monkeypatch.setattr(controller, "review_comment_bodies", lambda _pr: comments)
    monkeypatch.setattr(controller, "model_comment_bodies", lambda _pr: comments)
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))

    _stub_carry(monkeypatch, controller, {"17"})
    accepted = controller.authorize_ready(PR)
    assert accepted["authorized"] is True
    assert accepted["approvers"] == ["17"]
    assert writes == []

    _stub_carry(monkeypatch, controller, set())
    rejected = controller.authorize_ready(PR)
    assert rejected["authorized"] is False
    assert writes == [(PR, "factory:unowned", "factory:review")]


def test_carry_module_is_importable_without_the_controller() -> None:
    assert importlib.import_module("factory_semantic_carry") is carry
