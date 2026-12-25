"""Trusted CI receipt coverage with a repository-scoped GitHub API double."""
from __future__ import annotations

import importlib
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests.test_factory_work_controller_runtime import controller

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
quick = importlib.import_module("factory_quick_checks")

REPO, PR, HEAD = "acme/widgets", 44, "a" * 40
GREEN = '[{"state":"SUCCESS"}]'


class Origin:
    def __init__(self, *runs: dict[str, object]) -> None:
        self.runs = list(runs)
        self.moved = False
        self.in_flight = False
        self.unknown = False
        self.reads: list[str] = []

    def fetch(self, path: str) -> object:
        self.reads.append(path)
        if path == f"pulls/{PR}":
            return {"state": "open", "head": {"sha": "b" * 40 if self.moved else HEAD}}
        if self.unknown:
            raise RuntimeError("HTTP 502")
        if path.startswith(f"commits/{HEAD}/check-runs?"):
            return {"total_count": len(self.runs), "check_runs": self.runs}
        if path.startswith("actions/workflows/ci.yml/runs?"):
            return {
                "total_count": 1,
                "workflow_runs": [{"status": "queued" if self.in_flight else "completed"}],
            }
        raise AssertionError(path)

    def receipt(self, checks: str = GREEN, head: str = HEAD) -> object:
        return quick.review_ci_receipt(REPO, PR, head, self.fetch, lambda: checks)


def check(name: str, ident: int = 1, result: str = "success",
          app: str = "github-actions") -> dict[str, object]:
    return {
        "name": name, "id": ident, "status": "completed", "conclusion": result,
        "app": {"slug": app},
    }


def test_applicable_required_check_does_not_demand_any_unrelated_full_run() -> None:
    origin = Origin(check("Changed-path lint"))
    assert origin.receipt() == {"repo": REPO, "pr": PR, "head": HEAD, "state": "passed"}
    assert all(not path.startswith("actions/workflows/") for path in origin.reads)


@pytest.mark.parametrize("state", ["FAILURE", "PENDING", "SKIPPED", "NEUTRAL", "UNKNOWN"])
def test_non_green_required_checks_never_issue_receipt(state: str) -> None:
    origin = Origin(check(quick.QUICK_CHECK), check(quick.FULL_CHECK, ident=2))
    assert origin.receipt('[{"state":"' + state + '"}]') is None


@pytest.mark.parametrize("reported", [GREEN, "[]"])
def test_picked_only_checks_wait_for_the_owed_summary(reported: str) -> None:
    origin = Origin(check(quick.QUICK_CHECK))
    assert origin.receipt(reported) is None
    origin.runs.append(check(quick.FULL_CHECK, ident=2))
    assert origin.receipt(reported) == {"repo": REPO, "pr": PR, "head": HEAD, "state": "passed"}


def test_newer_full_run_overrides_old_failure_but_cannot_be_replaced_by_untrusted_check() -> None:
    origin = Origin(check(quick.QUICK_CHECK), check(quick.FULL_CHECK, ident=2, result="failure"))
    assert origin.receipt() is None
    origin.runs.append(check(quick.FULL_CHECK, ident=3))
    assert origin.receipt() is not None
    origin.in_flight = True
    assert origin.receipt() is None
    origin.in_flight = False
    origin.runs.append(check(quick.FULL_CHECK, ident=4, app="untrusted"))
    assert origin.receipt() is None


def test_unreadable_or_moved_head_fails_closed() -> None:
    origin = Origin(check("Changed-path lint"))
    assert origin.receipt(head="b" * 40) is None
    origin.unknown = True
    assert origin.receipt() is None
    origin.unknown = False

    def required() -> str:
        origin.moved = True
        return GREEN

    assert quick.review_ci_receipt(REPO, PR, HEAD, origin.fetch, required) is None


@pytest.mark.parametrize("status, stdout, stderr", [
    (1, "", "HTTP 403"),
    (1, "", "HTTP 502"),
    (1, "[]", "HTTP 502"),
    (1, GREEN, ""),
    (1, "", ""),
    (0, "", ""),
])
def test_unproven_inventory_never_mints_green_receipt(
    status: int, stdout: str, stderr: str,
) -> None:
    origin = Origin(check(quick.QUICK_CHECK), check(quick.FULL_CHECK, ident=2))
    response = subprocess.CompletedProcess([], status, stdout, stderr)
    assert quick.review_ci_receipt(
        REPO, PR, HEAD, origin.fetch, lambda: quick.required_check_output(response),
    ) is None
    assert origin.receipt("") is None


def test_explicit_no_required_checks_preserves_dispatched_ci_fallback() -> None:
    origin = Origin(check(quick.QUICK_CHECK), check(quick.FULL_CHECK, ident=2))
    response = subprocess.CompletedProcess([], 1, "", "no required checks reported")
    assert quick.review_ci_receipt(
        REPO, PR, HEAD, origin.fetch, lambda: quick.required_check_output(response),
    ) == {"repo": REPO, "pr": PR, "head": HEAD, "state": "passed"}


@pytest.mark.parametrize("status, state", [(1, "FAILURE"), (8, "PENDING")])
def test_nonzero_check_result_preserves_failure_or_pending(status: int, state: str) -> None:
    raw = '[{"state":"' + state + '"}]'
    assert quick.required_check_output(subprocess.CompletedProcess([], status, raw, "")) == raw


@pytest.mark.parametrize("stderr", ["HTTP 403: API rate limit exceeded", "HTTP 502: Bad Gateway", ""])
def test_unreadable_required_inventory_cannot_admit_review(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch, stderr: str,
) -> None:
    """A green dispatched summary must not hide a failed required-inventory read."""
    head = "a" * 40
    response = subprocess.CompletedProcess([], 1, "", stderr)
    monkeypatch.setattr(controller.claim_labels, "invoke", lambda *_args: response)
    monkeypatch.setattr(controller.claim_labels.factory_gh_budget, "guard", lambda: types.SimpleNamespace(
        check=lambda _args: None, record=lambda _args: None,
    ))
    monkeypatch.setattr(controller, "target_json", lambda _: {
        "labels": [{"name": "factory:review"}],
    })

    def fetch(path: str) -> object:
        if path.endswith("/pulls/44"):
            return {"state": "open", "head": {"sha": head}}
        if "check-runs" in path:
            return {"total_count": 2, "check_runs": [
                {"name": "Quick Checks", "id": 1, "status": "completed",
                 "conclusion": "success", "app": {"slug": "github-actions"}},
                {"name": "CI Summary", "id": 2, "status": "completed",
                 "conclusion": "success", "app": {"slug": "github-actions"}},
            ]}
        if "actions/workflows/ci.yml/runs?" in path:
            return {"total_count": 1, "workflow_runs": [{"status": "completed"}]}
        raise AssertionError(path)

    monkeypatch.setattr(controller, "gh_json", lambda args: fetch(args[-1]))
    candidate = controller.Candidate("pr", 44, 3, 0, "", stage="factory:review")
    assert not controller.candidate_is_live_executable(candidate)
    assert controller.required_checks_outcome(44) == "waiting"
