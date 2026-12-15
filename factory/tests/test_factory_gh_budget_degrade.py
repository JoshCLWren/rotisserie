"""A spent or low GitHub budget degrades a pass instead of crashing it."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

budget = importlib.import_module("factory_gh_budget")
crash = importlib.import_module("factory_crash")
claims = importlib.import_module("factory_claim_label_write")
allowance = importlib.import_module("factory_self_review_allowance")
closure = importlib.import_module("factory_post_merge_closure")

RESET = 1_800_000_000
REFUSAL = "gh: API rate limit exceeded for installation ID 12345. (HTTP 403)"


@pytest.fixture(autouse=True)
def _fresh_process_state():
    budget.forget_probe()
    budget.forget_guard()
    yield
    budget.forget_probe()
    budget.forget_guard()


def test_claim_transport_refuses_a_bulk_read_below_the_floor(monkeypatch):
    """The shared guard runs before the command, so a refused read spends nothing."""
    monkeypatch.setenv(budget.GUARD_SETTING, "1")
    monkeypatch.setattr(budget, "_rate_limit",
                        lambda run=None: {"core": {"remaining": 40, "reset": RESET}})

    def never(command, **kwargs):
        raise AssertionError("a refused read must not reach gh")

    monkeypatch.setattr(subprocess, "run", never)
    with pytest.raises(budget.GitHubBudgetLow) as found:
        claims.run(["issue", "list", "--repo", "o/r", "--state", "open", "--limit", "300"], None, True, 60)
    assert found.value.outcome == "budget_low"


def test_claim_transport_reports_exhaustion_without_a_generic_error(monkeypatch):
    monkeypatch.delenv(budget.GUARD_SETTING, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(
        command, 1, "", REFUSAL))

    with pytest.raises(budget.GitHubBudgetExhausted) as found:
        claims.run(["issue", "list", "--repo", "o/r"], None, True, 60)
    assert found.value.reset_at is None or isinstance(found.value.reset_at, int)
    assert "GitHub API budget exhausted" in found.value.describe()


def test_allowance_stops_at_the_refusal_and_keeps_earlier_work(monkeypatch, capsys):
    """Sibling sweep: the first PR settles, the refusal ends the pass non-fatally."""
    settled: list[int] = []

    def settle(repo, pr, **kwargs):
        if pr == 2:
            raise budget.GitHubBudgetExhausted(REFUSAL, RESET)
        settled.append(pr)
        return "announced"

    monkeypatch.setattr(allowance, "settle", settle)
    monkeypatch.setattr(allowance, "_fetch", lambda repo: lambda path: [])
    assert allowance.main(["--repo", "o/r", "--pr", "1", "--pr", "2", "--pr", "3"]) == 0
    assert settled == [1]
    captured = capsys.readouterr()
    assert "stopped after 1 of 3 pull requests" in captured.out
    assert "retry after 2027-01-15T08:00:00Z" in captured.err


def test_allowance_degrades_when_the_first_read_is_low_budget(monkeypatch, capsys):
    """A low-budget refusal on the first read is a pass state, not a per-item error."""

    def refuse(*args, **kwargs):
        raise budget.GitHubBudgetLow("issues --limit 50", 10, 450, RESET)

    monkeypatch.setattr(allowance, "_fetch", lambda repo: refuse)
    assert allowance.main(["--repo", "o/r"]) == 0
    captured = capsys.readouterr()
    assert "stopped before listing pull requests" in captured.out
    assert "budget low: skipped issues --limit 50" in captured.err
    assert "retry after 2027-01-15T08:00:00Z" in captured.err


def test_allowance_stops_the_loop_when_a_settle_read_is_low_budget(monkeypatch, capsys):
    """A low-budget refusal inside the loop stops the sweep without exit 1."""
    settled: list[int] = []

    def settle(repo, pr, **kwargs):
        if pr == 2:
            raise budget.GitHubBudgetLow("api repos/o/r/issues/2/comments", 10, 450, RESET)
        settled.append(pr)
        return "announced"

    monkeypatch.setattr(allowance, "settle", settle)
    monkeypatch.setattr(allowance, "_fetch", lambda repo: lambda path: [])
    assert allowance.main(["--repo", "o/r", "--pr", "1", "--pr", "2", "--pr", "3"]) == 0
    assert settled == [1]
    captured = capsys.readouterr()
    assert "stopped after 1 of 3 pull requests" in captured.out
    assert "budget low: skipped api repos/o/r/issues/2/comments" in captured.err


def test_post_merge_sweep_emits_finished_closures_then_degrades(monkeypatch, capsys):
    """A refusal mid-sweep keeps the closure already applied, and prints it."""
    merged = [{"number": 70, "headRefName": "factory/3-7-x", "body": "Closes #7",
               "mergedAt": "2026-01-01T00:00:00Z"},
              {"number": 71, "headRefName": "factory/3-8-x", "body": "Closes #8",
               "mergedAt": "2026-01-01T00:00:00Z"}]

    def run_gh(*args):
        return json.dumps(merged if args[:2] == ("pr", "list") else [{"number": 7}, {"number": 8}])

    monkeypatch.setattr(closure.github, "_run_gh", run_gh)
    monkeypatch.setattr(closure.github, "_repo_slug", lambda: "o/r")
    monkeypatch.setattr(closure, "merged_within_age", lambda *args, **kwargs: True)
    monkeypatch.setattr(closure, "linked_issue", lambda branch, body: int(body.rsplit("#", 1)[1]))
    calls: list[int] = []

    def decide(pr, **kwargs):
        calls.append(pr)
        if pr == 71:
            raise budget.GitHubBudgetExhausted(REFUSAL, RESET)
        return "closed", "closed #7 via #70"

    monkeypatch.setattr(closure, "decide", decide)
    monkeypatch.setattr("sys.argv", ["factory_post_merge_closure.py", "--sweep"])
    assert closure.main() == 0
    captured = capsys.readouterr()
    assert calls == [70, 71]
    assert "closed #7 via #70" in captured.out
    assert "retry after 2027-01-15T08:00:00Z" in captured.err


def test_post_merge_sweep_degrades_when_the_first_listing_is_low_budget(monkeypatch, capsys):
    """The sweep's first call is a bulk `pr list`; a low-budget refusal must not exit nonzero."""

    def refuse(*args, **kwargs):
        raise budget.GitHubBudgetLow("pr list --repo", 10, 450, RESET)

    monkeypatch.setattr(closure.github, "_run_gh", refuse)
    monkeypatch.setattr(closure.github, "_repo_slug", lambda: "o/r")
    monkeypatch.setattr("sys.argv", ["factory_post_merge_closure.py", "--sweep"])
    assert closure.main() == 0
    captured = capsys.readouterr()
    assert "budget low: skipped pr list --repo" in captured.err
    assert "retry after 2027-01-15T08:00:00Z" in captured.err
    assert "::warning title=GitHub budget::" in captured.err


def test_every_sibling_transport_uses_the_shared_helper():
    """No per-script copy of the classifier: one module owns detection and the guard."""
    for module, calls in {
        "factory_claim_label_write.py": ["factory_gh_budget.detect", "factory_gh_budget.guard().check"],
        "factory_self_review_allowance.py": ["factory_gh_budget.detect", "factory_gh_budget.guard().check"],
        "factory_post_merge_closure_github.py": [
            "factory_gh_budget.detect", "factory_gh_budget.guard().check"],
    }.items():
        source = (SCRIPTS / module).read_text(encoding="utf-8")
        for call in calls:
            assert call in source, f"{module} must use {call}"
        assert "rate limit exceeded" not in source.lower(), f"{module} must not re-implement detection"


def _record_concurrently(guard: Any, per_thread_counts: list[int]) -> list[Any]:
    """Record through one shallow clone per thread, released together."""
    clones = [copy.copy(guard) for _ in per_thread_counts]
    barrier = threading.Barrier(len(clones))

    def record_many(clone: Any, count: int) -> None:
        barrier.wait()
        for _ in range(count):
            clone.record(["pr", "view", "1"])

    threads = [
        threading.Thread(target=record_many, args=(clone, count))
        for clone, count in zip(clones, per_thread_counts, strict=True)
    ]
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(previous)
    return clones


def test_guard_concurrent_clone_records_are_exact() -> None:
    """Parallel roster reads share one guard: no record may be lost."""
    guard = budget.Guard(
        floor=450,
        quota=lambda: {"core": {"remaining": 100_000, "reset": RESET}},
    )

    clones = _record_concurrently(guard, [2_000] * 6)

    expected = 12_000
    assert guard.spent == expected
    assert all(clone.spent == expected for clone in clones)
    assert guard.remaining() == 100_000 - expected


def test_guard_check_after_concurrent_records_uses_the_exact_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check() must refuse a bulk read at the sequential total, not a drifted one."""
    monkeypatch.setattr(budget, "probe_reset", lambda *args, **kwargs: RESET)
    guard = budget.Guard(
        floor=450,
        quota=lambda: {"core": {"remaining": 1_000, "reset": RESET}},
    )

    _record_concurrently(guard, [100] * 6)

    assert guard.remaining() == 400
    with pytest.raises(budget.GitHubBudgetLow) as found:
        guard.check(["issue", "list", "--repo", "o/r"])
    assert found.value.remaining == 400
    assert found.value.floor == 450
    # A single-target read is never refused, even below the floor.
    guard.check(["pr", "view", "1"])


def test_a_refusal_is_pass_level_not_one_failed_item():
    """Per-item isolation must not swallow the pass's budget state."""
    error = budget.GitHubBudgetExhausted(REFUSAL, RESET)

    def fail() -> None:
        raise error

    with pytest.raises(budget.GitHubBudgetExhausted):
        crash.item("one item", fail)
