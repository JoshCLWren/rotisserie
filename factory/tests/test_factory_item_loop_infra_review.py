"""A review that failed to produce a verdict says nothing about the PR, so it never parks it."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import factory_item_loop as loop
import factory_review_infra as infra
import pytest

from tests import turso_support as support

events = importlib.import_module("factory_turso_events")
operations = importlib.import_module("factory_turso_operations")
HEAD = "d" * 40
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
INFRA_REASONS = sorted(infra.INFRASTRUCTURE_REVIEW_FAILURE_REASONS)


def released(worker: str, number: int, reason: str, stage: str = "factory:review") -> str:
    return (
        f"2026-12-08T10:00:00Z [factory:{worker}][source:nvidia][model:lab/model] "
        f"released pr #{number} to factory:unowned at {stage} ({reason})\n"
    )


def outcome(worker: str, number: int, **extra: object) -> dict[str, object]:
    return {
        "worker": worker,
        "outcome_class": "work_failure",
        "selected_kind": "pr",
        "selected_number": str(number),
        "action_kind": "review",
        **extra,
    }


def runs(count: int, outcome_class: str = "work_failure", *, infra_failure: bool = False):
    return [
        loop.Run(
            NOW - timedelta(minutes=10 * n), "review", "m", outcome_class,
            infra_review_failure=infra_failure,
        )
        for n in range(count)
    ]


# The detector ----------------------------------------------------------------------


@pytest.mark.parametrize("reason", INFRA_REASONS)
def test_each_infrastructure_release_reason_is_recognised(reason: str) -> None:
    assert infra.review_infra_failure(outcome("3", 12), released("3", 12, reason))


@pytest.mark.parametrize(
    "reason",
    ["repairs-pushed-handoff", "repair-no-persisted-change-handoff", "failed-validation"],
)
def test_releases_that_follow_real_work_are_not_infrastructure(reason: str) -> None:
    assert not infra.review_infra_failure(outcome("3", 12), released("3", 12, reason))


def test_only_this_workers_release_of_the_selected_pr_counts() -> None:
    log = released("4", 12, "review-agent-failed") + released("3", 13, "review-agent-failed")
    assert not infra.review_infra_failure(outcome("3", 12), log)
    assert not infra.review_infra_failure(outcome("3", 12), "")


def test_the_last_release_decides_and_delivered_work_is_never_infrastructure() -> None:
    log = released("3", 12, "review-agent-failed") + released("3", 12, "repairs-pushed-handoff")
    assert not infra.review_infra_failure(outcome("3", 12), log)
    delivered = outcome("3", 12, delivery_outcome="persisted")
    assert not infra.review_infra_failure(delivered, released("3", 12, "review-agent-failed"))


def test_an_issue_target_is_never_a_review_failure() -> None:
    issue = outcome("3", 12, selected_kind="issue")
    assert not infra.review_infra_failure(issue, released("3", 12, "review-agent-failed"))


# The rule --------------------------------------------------------------------------


def test_a_pr_whose_runs_are_all_infrastructure_review_failures_is_not_looping() -> None:
    assert loop.assess("pr:1", runs(9, infra_failure=True), now=NOW) is None


def test_verdict_and_work_failures_that_changed_nothing_still_loop() -> None:
    found = loop.assess("pr:1", runs(5), now=NOW)
    assert found is not None and (found.wasted, len(found.runs)) == (5, 5)
    assert loop.assess("pr:1", runs(4, "no_work"), now=NOW) is not None


def test_a_mixed_history_counts_only_the_runs_that_say_something() -> None:
    work = runs(4)
    noise = runs(10, infra_failure=True)
    found = loop.assess("pr:1", work + noise, now=NOW)
    assert found is not None and (found.wasted, len(found.runs)) == (4, 4)
    assert loop.assess("pr:1", runs(3) + noise, now=NOW) is None


def test_delivered_work_still_counts_as_progress_amid_infrastructure_failures() -> None:
    delivered = [loop.Run(NOW, "review", "m", "success", delivered=True)]
    assert loop.assess("pr:1", runs(9, infra_failure=True) + delivered, now=NOW) is None


# The store path --------------------------------------------------------------------


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def record(repo: str, first_run: int, number: int, reason: str, count: int) -> None:
    worker = support.uncapped_workers(1)[0]
    for n in range(count):
        events.record_runtime_outcome(
            repo, str(first_run + n), outcome(worker, number), released(worker, number, reason)
        )


def test_the_dispatcher_does_not_hold_a_pr_whose_reviews_only_failed_in_infrastructure(env) -> None:
    _, repo = env
    heads = {12: (HEAD, "factory:review"), 13: (HEAD, "factory:review")}
    record(repo, 800, 12, "review-agent-failed", 8)
    record(repo, 900, 13, "failed-validation", 5)
    assert operations.cooling_prs(repo, heads) == {13}


def test_infrastructure_failures_do_not_dilute_a_real_loop_in_the_store(env) -> None:
    _, repo = env
    heads = {12: (HEAD, "factory:review")}
    record(repo, 800, 12, "failed-validation", 5)
    record(repo, 900, 12, "missing-semantic-verdict", 20)
    assert operations.cooling_prs(repo, heads) == {12}
