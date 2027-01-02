"""What the board offers, in which order, and what it never hands out."""

from __future__ import annotations

import pytest
from tests.board_support import A, B, Board


def test_a_pull_request_moves_through_its_stages(board: Board) -> None:
    board.pr(9)
    assert board.todo() == [], "nothing to do until its checks finish"
    board.check(A, None)
    assert board.todo() == []
    board.check(A, "failure")
    assert board.todo() == [(9, "ci-repair")]
    board.check(A, "success", run=2)
    assert board.todo() == [(9, "review")]
    board.review(9, "Bad.\nVerdict: changes-requested")
    assert board.todo() == [(9, "review-findings")]
    board.pr(9, B, "synchronize")
    board.check(B, "success", run=3)
    assert board.todo() == [(9, "review")]
    board.review(9, "", state="approved")
    assert board.todo() == []
    board.pr(9, A, "synchronize")
    assert board.todo() == [], "an approval stands after a later push"
    board.pr(9, A, "edited", mergeable_state="dirty")
    assert board.todo() == [(9, "merge-conflict")]
    board.pr(9, A, "closed", state="closed")
    assert board.todo() == []


def test_integrated_failure_receipt_routes_approved_pr_to_repair(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    board.review(9, "", state="approved")
    assert board.todo() == []
    # The preview finished before its tested merge commit became the PR head.
    board.check(B, "failure", run=2)
    assert board.todo() == []
    board.pr(9, B, "synchronize")
    assert board.todo() == [(9, "ci-repair")]
    board.check(B, "success", run=3)
    assert board.todo() == [], "maintenance does not invalidate source approval"


@pytest.mark.parametrize("conclusion", ["cancelled", "stale", "startup_failure", "brand_new"])
def test_a_check_without_a_result_blocks_review_until_it_runs(
    board: Board, conclusion: str
) -> None:
    board.pr(9)
    board.check(A, "success", name="lint")
    board.check(A, conclusion, name="tests")
    assert board.todo() == [(9, "ci-repair")]
    board.check(A, "success", run=2, name="tests")
    assert board.todo() == [(9, "review")]


def test_an_issue_waits_while_a_change_for_part_of_it_is_open(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.pr(9, body="Part of #5.")
    assert board.todo() == [(6, "implement")]
    board.pr(9, body="Part of #5.", action="closed", state="closed")
    assert board.todo() == [(5, "implement"), (6, "implement")]


def test_a_change_whose_checks_are_all_skipped_still_gets_a_review(board: Board) -> None:
    board.pr(9)
    assert board.todo() == [], "no check has reported yet"
    board.check(A, "skipped")
    assert board.todo() == [(9, "review")]


def test_optional_and_housekeeping_checks_do_not_block_review(board: Board) -> None:
    board.pr(9)
    board.check(A, "success", name="tests")
    board.check(A, "skipped", name="docs")
    board.check(A, "neutral", name="advice")
    board.check(A, "cancelled", name="rotisserie / wake")
    assert board.todo() == [(9, "review")]


def test_a_verdict_that_is_taken_back_no_longer_counts(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    first = board.review(9, "", state="changes_requested")
    assert board.todo() == [(9, "review-findings")]
    board.review(9, "", state="dismissed", action="dismissed", review_id=first)
    assert board.todo() == [(9, "review")]
    second = board.review(9, "Verdict: changes-requested")
    board.review(9, "I was wrong.", action="edited", review_id=second)
    assert board.todo() == [(9, "review")]


def test_taking_back_an_old_review_keeps_a_newer_approval(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    first = board.review(9, "", state="changes_requested")
    board.review(9, "", state="approved")
    board.review(9, "", state="dismissed", action="dismissed", review_id=first)
    assert board.todo() == []


def test_taking_back_the_newest_verdict_asks_for_a_fresh_review(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    board.review(9, "", state="changes_requested")
    newest = board.review(9, "", state="approved")
    board.review(9, "", state="dismissed", action="dismissed", review_id=newest)
    assert board.todo() == [(9, "review")], "an older verdict does not come back"


def test_a_strangers_verdict_does_not_count(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    board.review(9, "Verdict: approve", who="NONE")
    assert board.todo() == [(9, "review")]


def test_order_and_what_is_never_handed_out(board: Board) -> None:
    board.issue(1, "factory", "epic")
    board.issue(2, "enhancement")
    board.issue(6, "factory", "factory:blocked")
    board.issue(3, "factory")
    board.issue(4, "factory", "ralph-priority:critical")
    board.issue(5, "factory")
    board.pr(8, body="Closes #5")
    board.check(A, "success")
    assert board.todo() == [(8, "review"), (4, "implement"), (3, "implement")]
    board.issue(3, "factory", "blocked", action="labeled")
    board.issue(4, action="closed", state="closed")
    assert board.todo() == [(8, "review")]


def test_giving_up_on_a_job_does_not_bar_the_review(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    board.push("stuck dot-1: no access")
    board.get("/dot-1")
    assert board.outcomes() == [("dot", 5, "gave-up")]
    board.pr(8, body="Closes #5")
    board.check(A, "success")
    assert "Review this pull request" in board.ask("dot-2")


def test_own_work_is_reviewed_only_when_nothing_else_is_left(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    board.pr(8, body="Closes #5")
    board.check(A, "success")
    board.issue(6, "factory")
    assert "Issue 6" in board.ask("dot-2")
    assert "Review this pull request" in board.ask("dot-3")


def test_the_page_shows_the_work_and_escapes_titles(board: Board) -> None:
    board.issue(5, "factory", title="<script>alert(1)</script>")
    text = board.get("/")[1]
    assert "&lt;script&gt;" in text and "<script>" not in text and "Waiting (1)" in text


def test_a_first_load_keeps_newer_deliveries(board: Board) -> None:
    board.issue(5, "factory", title="New title", updated_at="2026-12-03T00:00:00Z")
    board.items.refresh(board.repo)
    old = {"number": 5, "state": "open", "title": "Old title", "labels": []}
    board.items.load(board.repo, [old | {"updated_at": "2026-12-01T00:00:00Z"}])
    assert [job.title for job in board.jobs.jobs(board.repo)] == ["New title"]


def test_a_load_drops_items_that_closed_unseen(board: Board) -> None:
    board.issue(5, "factory", updated_at="2026-12-01T00:00:00Z")
    board.issue(6, "factory", updated_at="2026-12-04T00:00:00Z")
    board.items.refresh(board.repo)
    kept = {"number": 7, "state": "open", "title": "Kept", "updated_at": "2026-12-03T00:00:00Z"}
    board.items.load(board.repo, [kept | {"labels": [{"name": "factory"}]}])
    numbers = sorted(job.number for job in board.jobs.jobs(board.repo))
    assert numbers == [6, 7], "5 closed unseen; 6 changed after the list was made"
    board.items.load(board.repo, [])
    assert board.jobs.jobs(board.repo) == [], "an empty list means that nothing is open"


def test_a_catchup_snapshot_drops_items_closed_before_its_scan(board: Board) -> None:
    import json
    import time

    board.issue(5, "factory", updated_at="2026-12-01T00:00:00Z")
    board.issue(6, "factory", updated_at="2026-12-03T00:00:00Z")
    board.issue(7, "factory", updated_at="2099-01-01T00:00:00Z")
    board.items.refresh(board.repo)
    started = int(time.time())
    inventory = {
        "finished": started,
        "items": {"6": {"state": "open", "labels": ["factory"]}},
        "updates": {"6": "2026-12-03T00:00:00Z"},
        "prior": [],
    }
    board.db.batch(
        [
            (
                "INSERT INTO factory_github_snapshot (repo, started_ns, inventory)"
                " VALUES (:repo, :ns, :items)",
                {
                    "repo": board.repo,
                    "ns": started * 1_000_000_000,
                    "items": json.dumps(inventory),
                },
            )
        ]
    )
    board.items.refresh(board.repo)
    rows = board.db.read(
        "SELECT number FROM factory_board_item WHERE repo = :repo ORDER BY number",
        {"repo": board.repo},
    )
    assert [int(row["number"]) for row in rows] == [6, 7]
    labels = board.db.read(
        "SELECT number FROM factory_board_label WHERE repo = :repo AND number = 5",
        {"repo": board.repo},
    )
    assert labels == []
