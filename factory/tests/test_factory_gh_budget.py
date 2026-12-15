"""GitHub budget: one shared guard, an explicit reset time, and non-fatal degradation."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))
budget = importlib.import_module("factory_gh_budget")

REFUSAL = "gh: API rate limit exceeded for installation ID 12345. (HTTP 403)"
RESET = 1_800_000_000


def quota(reset: int = RESET, remaining: int = 0, status: int = 0, body: str = ""):
    """A fake ``gh api rate_limit`` reader."""

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        if body:
            return subprocess.CompletedProcess(command, status, body, "unreadable")
        return subprocess.CompletedProcess(
            command,
            status,
            json.dumps({"resources": {"core": {"limit": 5000, "remaining": remaining, "reset": reset}}}),
            "",
        )

    return run


@pytest.fixture(autouse=True)
def _fresh_process_state():
    budget.forget_probe()
    budget.forget_guard()
    yield
    budget.forget_probe()
    budget.forget_guard()


def test_refusal_becomes_an_explicit_outcome_with_the_reset_time():
    """A spent quota is a state with a retry time, never an escaping exception."""
    error = budget.detect(REFUSAL, probe=quota())
    assert error is not None
    assert error.outcome == "budget_exhausted"
    assert error.reset_at == RESET
    assert error.describe() == (
        "GitHub API budget exhausted: gh: API rate limit exceeded for installation ID 12345. "
        "(HTTP 403); retry after 2027-01-15T08:00:00Z"
    )
    payload = error.payload()
    assert payload["kind"] == "none" and payload["reason"] == "budget_exhausted"
    assert "retry after 2027-01-15T08:00:00Z" in payload["detail"]


def test_refusal_names_its_own_retry_after_instead_of_probing():
    probed: list[list[str]] = []
    error = budget.detect(
        "API rate limit exceeded for installation ID 1. retry after 90",
        now=1_000,
        probe=lambda command: probed.append(command),
    )
    assert error is not None and error.reset_at == 1_090
    assert probed == []


def test_an_unreadable_reset_stays_unknown():
    error = budget.detect(REFUSAL, probe=quota(status=1))
    assert error is not None and error.reset_at is None
    assert error.describe().endswith("reset time unknown")


def test_unrelated_and_transient_failures_are_not_budget_outcomes():
    assert budget.detect("HTTP 403: forbidden") is None
    assert budget.detect("HTTP 500: server error") is None
    # A secondary throttle still backs off and retries; it is not exhaustion.
    assert budget.detect("You have exceeded a secondary rate limit; retry after 60") is None


def test_guard_refuses_a_bulk_read_below_the_floor():
    """The expensive read is skipped explicitly, before it spends anything."""
    guard = budget.Guard(floor=450, quota=lambda: {"core": {"remaining": 120, "reset": RESET}})
    with pytest.raises(budget.GitHubBudgetLow) as found:
        guard.check(["issue", "list", "--repo", "o/r", "--state", "open", "--limit", "300"])
    assert found.value.outcome == "budget_low"
    assert found.value.describe().startswith("budget low: skipped issue list --repo")
    assert found.value.skipped == ["issue list --repo"]
    assert found.value.payload()["reason"] == "budget_low"
    assert found.value.floor == 450 and found.value.remaining == 120


def test_guard_never_refuses_writes_or_single_target_reads():
    guard = budget.Guard(floor=450, quota=lambda: {"core": {"remaining": 1, "reset": RESET}})
    guard.check(["api", "--method", "PUT", "repos/o/r/issues/1/labels", "--input", "-"])
    guard.check(["api", "repos/o/r/issues/1"])
    guard.check(["issue", "view", "1"])


def test_guard_counts_the_calls_the_pass_makes():
    guard = budget.Guard(floor=450, quota=lambda: {"core": {"remaining": 451, "reset": RESET}})
    assert guard.remaining() == 451
    guard.record(["issue", "view", "1"])
    assert guard.remaining() == 450
    guard.check(["pr", "list"])  # exactly at the floor is still allowed


def test_guard_never_refuses_a_write_that_touches_a_bulk_path():
    """A comment POST lives under /comments but is a write, and writes are never refused."""
    guard = budget.Guard(floor=450, quota=lambda: {"core": {"remaining": 1, "reset": RESET}})
    guard.check(["api", "--method", "POST", "repos/o/r/issues/1/comments", "--input", "-"])
    guard.check(["api", "-f", "body=x", "repos/o/r/issues/1/comments"])
    with pytest.raises(budget.GitHubBudgetLow):
        guard.check(["api", "repos/o/r/issues/1/comments"])


def test_guard_allows_an_unknown_budget_and_honours_the_off_switch(monkeypatch):
    budget.Guard(floor=450, quota=lambda: None).check(["issue", "list"])
    monkeypatch.setenv(budget.GUARD_SETTING, "0")
    budget.forget_guard()
    assert budget.guard().enabled is False
    budget.guard().check(["issue", "list"])
    monkeypatch.setenv(budget.GUARD_SETTING, "1")
    budget.forget_guard()
    assert budget.guard().enabled is True


def test_degraded_cli_reports_the_state_and_returns_success(capsys):
    error = budget.GitHubBudgetExhausted("gh issue list failed (1)", RESET)

    def main() -> int:
        raise error

    assert budget.degraded_cli(main, json_out=True) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out.strip().splitlines()[-1])
    assert payload["reason"] == "budget_exhausted"
    assert payload["skipped"] == []
    assert "retry after 2027-01-15T08:00:00Z" in payload["detail"]
    assert "::warning title=GitHub budget::" in captured.err
    assert "[factory-budget]" in captured.err


def test_degraded_cli_keeps_completed_work(capsys):
    """A refusal after real work must not discard the work the pass already did."""
    done: list[str] = []

    def main() -> int:
        done.append("closed #7")
        raise budget.GitHubBudgetExhausted("gh pr list failed (1)", RESET)

    assert budget.degraded_cli(main) == 0
    assert done == ["closed #7"]
    assert "retry after" in capsys.readouterr().err


def test_inventory_answers_an_empty_shape_instead_of_a_crash(capsys):
    """The snapshot caller always receives the shape it promised."""

    def issues() -> list[object]:
        raise budget.GitHubBudgetLow("issue list --repo", 12, 450, RESET)

    assert budget.inventory(issues, lambda: [{"number": 2}]) == {
        "kind": "none",
        "reason": "budget_low",
        "detail": "budget low: skipped issue list --repo (remaining 12 < floor 450); "
                  "retry after 2027-01-15T08:00:00Z",
        "skipped": ["issue list --repo"],
        "issues": [],
        "prs": [],
    }
    assert "skipped issue list --repo" in capsys.readouterr().err


def test_inventory_parallel_reads_overlap_and_keep_shape_and_order():
    """Both snapshot-inventory reads run at once; the dict shape is unchanged.

    Each fake waits at a two-party barrier: run sequentially, the first
    read would time out at the barrier instead of completing.
    """
    barrier = threading.Barrier(2)

    def issues() -> list[object]:
        barrier.wait(timeout=10)
        return [{"number": 1}]

    def prs() -> list[object]:
        barrier.wait(timeout=10)
        return [{"number": 2}]

    result = budget.inventory(issues, prs)

    assert result == {"issues": [{"number": 1}], "prs": [{"number": 2}]}
    assert list(result) == ["issues", "prs"]
    plain_issues = lambda: [{"number": 1}]  # noqa: E731
    plain_prs = lambda: [{"number": 2}]  # noqa: E731
    assert json.dumps(budget.inventory(plain_issues, plain_prs)) == json.dumps(
        budget.inventory(plain_issues, plain_prs, parallel=False)
    )


def test_inventory_parallel_issues_budget_payload_wins(capsys):
    """Issues-first precedence: its budget payload, announced once."""

    def issues() -> list[object]:
        raise budget.GitHubBudgetLow("issue list --repo", 12, 450, RESET)

    def prs() -> list[object]:
        raise RuntimeError("prs boom")

    assert budget.inventory(issues, prs) == {
        "kind": "none",
        "reason": "budget_low",
        "detail": "budget low: skipped issue list --repo (remaining 12 < floor 450); "
                  "retry after 2027-01-15T08:00:00Z",
        "skipped": ["issue list --repo"],
        "issues": [],
        "prs": [],
    }
    err = capsys.readouterr().err
    assert err.count("::warning title=GitHub budget::") == 1
    assert "skipped issue list --repo" in err


def test_inventory_parallel_prs_budget_payload_when_issues_succeed(capsys):
    def prs() -> list[object]:
        raise budget.GitHubBudgetExhausted("gh pr list failed (1)", RESET)

    assert budget.inventory(lambda: [{"number": 1}], prs) == {
        "kind": "none",
        "reason": "budget_exhausted",
        "detail": "GitHub API budget exhausted: gh pr list failed (1); "
                  "retry after 2027-01-15T08:00:00Z",
        "skipped": [],
        "issues": [],
        "prs": [],
    }
    assert "gh pr list failed" in capsys.readouterr().err


def test_inventory_parallel_error_precedence_matches_sequential_order():
    def issues() -> list[object]:
        raise RuntimeError("issues boom")

    def prs() -> list[object]:
        raise RuntimeError("prs boom")

    with pytest.raises(RuntimeError, match="issues boom"):
        budget.inventory(issues, prs)
    with pytest.raises(RuntimeError, match="prs boom"):
        budget.inventory(lambda: [{"number": 1}], prs)


def test_inventory_sequential_mode_never_calls_prs_after_issues_failure():
    calls: list[str] = []

    def issues() -> list[object]:
        calls.append("issues")
        raise RuntimeError("issues boom")

    def prs() -> list[object]:
        calls.append("prs")
        return [{"number": 2}]

    with pytest.raises(RuntimeError, match="issues boom"):
        budget.inventory(issues, prs, parallel=False)
    assert calls == ["issues"]


def test_guard_spend_total_is_exact_under_concurrent_records():
    guard = budget.Guard(quota=lambda: None, enabled=False)

    def record_many() -> None:
        for _ in range(50):
            guard.record([])

    threads = [threading.Thread(target=record_many) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert guard.spent == 400


def test_the_floor_defaults_to_the_dispatcher_worker_reserve(monkeypatch):
    monkeypatch.delenv(budget.FLOOR_SETTING, raising=False)
    assert budget.Guard(quota=lambda: None).floor == 450
    monkeypatch.setenv(budget.FLOOR_SETTING, "900")
    assert budget.Guard(quota=lambda: None).floor == 900
