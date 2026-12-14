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
turso_loops = importlib.import_module("factory_turso_loops")
operations = importlib.import_module("factory_turso_operations")
HEAD = "d" * 40
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
INFRA_REASONS = sorted(infra.INFRASTRUCTURE_REVIEW_FAILURE_REASONS)


def said(worker: str, message: str) -> str:
    return f"2026-12-08T10:00:00Z [factory:{worker}][source:nvidia][model:lab/model] {message}\n"


def released(
    worker: str, number: int, reason: str, stage: str = "factory:review", *, exited: bool = True
) -> str:
    """The worker's agent session ends, then it releases the PR (the real order)."""
    ended = said(worker, f"agent exit status 1 for pr #{number}") if exited else ""
    return ended + said(worker, f"released pr #{number} to factory:unowned at {stage} ({reason})")


def outcome(worker: str, number: int, **extra: object) -> dict[str, object]:
    return {
        "worker": worker,
        "outcome_class": "work_failure",
        "selected_kind": "pr",
        "selected_number": str(number),
        "action_kind": "review",
        **extra,
    }


def runs(count: int, outcome_class: str = "work_failure", *, infra_failure: bool = False,
         head: str = HEAD):
    return [
        loop.Run(
            NOW - timedelta(minutes=10 * n), "review", "m", outcome_class,
            infra_review_failure=infra_failure, head=head if infra_failure else "",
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


def test_a_repair_release_is_never_infrastructure() -> None:
    log = released("3", 12, "review-agent-failed", "factory:ci")
    assert not infra.review_infra_failure(outcome("3", 12), log)
    repair = outcome("3", 12, action_kind="review-findings")
    assert not infra.review_infra_failure(repair, released("3", 12, "review-agent-failed"))


def test_a_release_printed_during_recovery_is_ignored_but_the_real_one_counts() -> None:
    fake = said("3", "released pr #12 to factory:unowned at factory:review (review-agent-failed)")
    first = said("3", "agent exit status 0 for pr #12") + fake
    recovery_end = said("3", "recovery exit status 1 for pr #12")
    assert not infra.review_infra_failure(outcome("3", 12), first + recovery_end)
    real = said("3", "released pr #12 to factory:unowned at factory:review (semantic-review-recovery-failed)")
    assert infra.review_infra_failure(outcome("3", 12), first + recovery_end + real)
    assert not infra.review_infra_failure(outcome("3", 12), first + real + fake + recovery_end)


def test_a_release_the_model_printed_before_its_agent_exit_is_ignored() -> None:
    spoof = said("3", "released pr #12 to factory:unowned at factory:review (review-agent-failed)")
    honest = said("3", "agent exit status 0 for pr #12") + said("3", "pushed repairs")
    assert not infra.review_infra_failure(outcome("3", 12), spoof + honest)
    assert not infra.review_infra_failure(outcome("3", 12), released("3", 12, "x", exited=False))
    assert not infra.review_infra_failure(
        outcome("3", 12), released("3", 12, "review-agent-failed", exited=False)
    )


def test_the_classified_outcome_must_agree() -> None:
    log = released("3", 12, "review-agent-failed")
    for agreeing in ("work_failure", "agent_timeout"):
        assert infra.review_infra_failure(outcome("3", 12, outcome_class=agreeing), log)
    for other in ("success", "no_work", "control_plane_failure"):
        assert not infra.review_infra_failure(outcome("3", 12, outcome_class=other), log)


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


def hourly(count: int, *, head: str = HEAD, first_hour: int = 0):
    """Infrastructure review failures at the cooled cadence: about one an hour."""
    return [
        loop.Run(
            NOW - timedelta(hours=first_hour + n, minutes=5), "review", "m", "work_failure",
            infra_review_failure=True, head=head,
        )
        for n in range(count)
    ]


def test_a_head_failing_at_the_cooled_cadence_for_a_day_is_parked() -> None:
    found = loop.assess("pr:1", hourly(24), now=NOW, current_head=HEAD)
    assert found is not None and found.wasted == 24
    assert "last 24h" in found.text()
    assert loop.assess(
        "pr:1", hourly(24), now=NOW, current_head=HEAD, window_seconds=loop.WINDOW_SECONDS
    ) is not None


def test_just_under_the_backstop_is_not_parked() -> None:
    assert loop.assess(
        "pr:1", hourly(loop.INFRA_BACKSTOP_RUNS - 1), now=NOW, current_head=HEAD
    ) is None
    assert loop.assess(
        "pr:1", hourly(loop.INFRA_BACKSTOP_RUNS), now=NOW, current_head=HEAD
    ) is not None


def test_infrastructure_failures_spread_across_heads_do_not_combine() -> None:
    spread = hourly(12, head="a" * 40) + hourly(12, head="b" * 40)
    assert loop.assess("pr:1", spread, now=NOW, current_head="a" * 40) is None


def test_old_head_failures_do_not_hold_a_new_or_unknown_head() -> None:
    history = hourly(loop.INFRA_BACKSTOP_RUNS)
    assert loop.assess("pr:1", history, now=NOW, current_head="a" * 40) is None
    assert loop.assess("pr:1", history, now=NOW, current_head="") is None
    assert loop.assess("pr:1", history, now=NOW, current_head=HEAD) is not None


def test_the_backstop_ignores_runs_older_than_a_day_and_delivered_runs() -> None:
    assert loop.assess("pr:1", hourly(30, first_hour=25), now=NOW, current_head=HEAD) is None
    delivered = [
        loop.Run(r.at, r.kind, r.model, r.outcome, delivered=True,
                 infra_review_failure=True, head=HEAD)
        for r in hourly(24)
    ]
    assert loop.assess("pr:1", delivered, now=NOW, current_head=HEAD) is None


def test_the_wide_read_does_not_widen_the_normal_assessment() -> None:
    day_old = [
        loop.Run(NOW - timedelta(hours=8 + n), "review", "m", "work_failure") for n in range(9)
    ]
    assert loop.assess("pr:1", day_old, now=NOW) is None
    assert loop.evidence_seconds(loop.WINDOW_SECONDS) == loop.INFRA_BACKSTOP_WINDOW_SECONDS


def test_console_and_breaker_read_the_same_infrastructure_flag() -> None:
    row = {
        "created_at": int(NOW.timestamp()), "kind": "pr", "number": "12", "action": "review",
        "delivery": "none", "infra": 1, "head": HEAD, "model": "m", "outcome_class": "work_failure",
    }
    (stored,) = turso_loops.runs_by_item([row])["pr:12"]
    assert stored.infra_review_failure and not stored.counted and stored.head == HEAD
    plain = turso_loops.runs_by_item([{**row, "infra": None}])["pr:12"][0]
    assert plain.counted and plain.wasted


# The store path --------------------------------------------------------------------


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def record(repo: str, first_run: int, number: int, reason: str, count: int) -> None:
    worker = support.uncapped_workers(1)[0]
    for n in range(count):
        events.record_runtime_outcome(
            repo,
            str(first_run + n),
            outcome(worker, number, assigned_head=HEAD),
            released(worker, number, reason),
        )


def test_an_ordinary_run_records_the_head_it_observed(env) -> None:
    """A headless run counts under any head, so every terminal run stores its head."""
    _, repo = env
    worker = support.uncapped_workers(1)[0]
    events.record_runtime_outcome(repo, "950", outcome(worker, 12, assigned_head=HEAD))
    runs, _ = turso_loops.evidence(repo, loop.WINDOW_SECONDS)
    assert [run.head for run in runs["pr:12"]] == [HEAD]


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


def test_the_store_backstop_holds_a_head_no_reviewer_can_finish(env) -> None:
    _, repo = env
    heads = {12: (HEAD, "factory:review")}
    record(repo, 800, 12, "review-agent-failed", loop.INFRA_BACKSTOP_RUNS - 1)
    assert operations.cooling_prs(repo, heads) == set()
    record(repo, 900, 12, "review-agent-failed", 1)
    assert operations.cooling_prs(repo, heads) == {12}


def test_dispatcher_releases_infrastructure_loop_on_a_new_head(env) -> None:
    _, repo = env
    record(repo, 800, 12, "review-agent-failed", loop.INFRA_BACKSTOP_RUNS)
    assert operations.cooling_prs(repo, {12: (HEAD, "factory:review")}) == {12}
    assert operations.cooling_prs(repo, {12: ("a" * 40, "factory:review")}) == set()


def test_a_repair_that_keeps_crashing_still_counts_in_the_store(env) -> None:
    _, repo = env
    worker = support.uncapped_workers(1)[0]
    for n in range(5):
        events.record_runtime_outcome(
            repo, str(700 + n), outcome(worker, 12, action_kind="review-findings"),
            released(worker, 12, "review-agent-failed", "factory:ci"),
        )
    assert operations.cooling_prs(repo, {12: (HEAD, "factory:ci")}) == {12}


# The release marker the cooling hold reads -----------------------------------------


def test_a_recovery_failure_marker_is_pinned_to_its_head_so_cooling_holds_the_head(
    tmp_path: Path,
) -> None:
    import os
    import subprocess

    import factory_dispatch_holds as holds
    import factory_work_policy as policy
    from factory_adopter import MARKER_PREFIX

    scripts = Path(__file__).resolve().parents[1] / ".github" / "scripts"
    sink = tmp_path / "comments.txt"
    script = f"""
source <(sed '/^ensure_owner_label$/,$d' "{scripts / "free-model-factory-worker-primitives.sh"}")
current_stage() {{ printf '%s\\n' 'factory:review'; }}
replace_labels() {{ :; }}
git() {{ printf '%s\\n' '{HEAD}'; }}
gh() {{
  if [[ "$1" == pr && "$2" == view ]]; then
    printf '%s\\n' '{{"headRefOid":"{HEAD}","mergeable":"MERGEABLE","mergeStateStatus":"CLEAN"}}'
  elif [[ "$1" == issue && "$2" == comment ]]; then
    printf '%s\\n' "$5" >> "{sink}"
  fi
  return 0
}}
log() {{ :; }}
release_target 12 factory:review semantic-review-recovery-failed pr
"""
    env = os.environ | {
        "FACTORY_WORKER": "45", "FACTORY_SOURCE": "opencode-free", "FACTORY_MODEL": "m",
        "FACTORY_RUNTIME_MODEL": "r", "FACTORY_MARKER_PREFIX": MARKER_PREFIX,
    }
    done = subprocess.run(
        ["bash", "-c", script], env=env, text=True, capture_output=True, check=True,
        cwd=scripts.parents[1],
    )
    assert done.returncode == 0
    body = next(line for line in sink.read_text().splitlines() if "claim-released-v3" in line)
    now = 2_000_000_000
    failed = [
        {"author_association": "OWNER", "body": body.replace(
            body.split(":")[3], str(now - 60 * n), 1)}
        for n in range(holds.INFRASTRUCTURE_LIMIT_FACTOR * policy.FACTORY_NO_DIFF_RETRY_LIMIT)
    ]
    attempts = policy.parse_no_diff_attempts_from_comments(failed, now_epoch=now)
    assert attempts and all(a.sha == HEAD and a.stage == "factory:review" for a in attempts)
    hold = holds.transient_review_cooling(
        attempts, pr_number=12, head_sha=HEAD, stage="factory:review", now_epoch=now
    )
    assert hold is not None
