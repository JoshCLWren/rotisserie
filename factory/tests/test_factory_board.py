"""The local board: jobs asked for by push, claimed and ended without calling GitHub."""

from __future__ import annotations

import importlib
import os
import subprocess
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from tests.board_support import HELD, NONE, A, B, Board

from tests import turso_support as support


def test_a_push_gets_a_job_and_the_pull_request_ends_it(board: Board) -> None:
    board.issue(5, "factory")
    assert HELD not in board.get("/dot-1")[1], "looking at a page never takes work"
    text = board.get("/dot-1")[1]
    assert "Ask for one now" in text and "stop here" not in text and NONE not in text
    text = board.ask("dot-1")
    assert "Build this issue: Issue 5" in text and "Closes #5" in text
    assert board.get("/dot-1")[1] == text, "the job stays on the page"
    board.pr(8, body="Closes #5")
    assert HELD not in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 5, "done")]
    assert board.db.read("SELECT 1 AS x FROM factory_lease") == []


@pytest.mark.parametrize(
    ("setup", "finish"),
    [
        (("success", ""), "review"),
        (("failure", ""), "push"),
        (("success", "Verdict: changes-requested"), "push"),
        (("success", ""), "close"),
    ],
)
def test_the_work_itself_ends_each_job(board: Board, setup: tuple[str, str], finish: str) -> None:
    conclusion, verdict = setup
    board.pr(9)
    board.check(A, conclusion)
    if verdict:
        board.review(9, verdict)
    assert "Claimed for dot-1" in board.ask("dot-1")
    board.check("c" * 40, "success", run=7)
    assert "Claimed for dot-1" in board.get("/dot-1")[1], "other work does not end it"
    if finish == "review":
        board.review(9, "Verdict: approve")
    elif finish == "push":
        board.pr(9, B, "synchronize")
    else:
        board.pr(9, action="closed", state="closed")
    assert HELD not in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 9, "done")]


def test_running_a_cancelled_check_again_ends_its_repair(board: Board) -> None:
    board.pr(9)
    board.check(A, "success", name="lint")
    board.check(A, "cancelled")
    assert "Fix the failing checks" in board.ask("dot-1")
    board.check(A, None, run=2)
    assert "Claimed for dot-1" in board.get("/dot-1")[1], "it has not passed yet"
    board.check(A, "success", run=2)
    assert HELD not in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 9, "done")]


def test_a_repair_that_is_no_longer_needed_ends(board: Board) -> None:
    board.pr(8, mergeable_state="dirty")
    assert "Resolve the merge conflict" in board.ask("dot-1")
    board.pr(8, action="edited", mergeable_state="clean")
    assert HELD not in board.get("/dot-1")[1]
    board.check(A, "success")
    board.review(8, "Verdict: changes-requested")
    assert "Fix the review comments" in board.ask("dot-1")
    board.review(8, "Verdict: approve")
    assert HELD not in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 8, "done")] * 2


def test_only_a_well_formed_push_to_the_board_branch_counts(board: Board) -> None:
    board.issue(5, "factory")
    board.push("next dot-1", branch="main")
    board.push("next <b>dot</b>-1", "please next dot-1", "next dot-1 now", "next -1")
    assert HELD not in board.get("/dot-1")[1]
    board.deliver("issue_comment", "created", issue={"number": 5}, comment={"body": "next dot-1"})
    assert HELD not in board.get("/dot-1")[1]
    assert board.get("/<b>")[0] == 404
    assert "Issue 5" in board.ask("dot-1")


def test_a_finished_worker_is_told_to_ask_again(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    board.pr(8, body="Closes #5")
    text = board.get("/dot-1")[1]
    assert "#5, has ended: The pull request is open." in text
    assert "Now ask for the next one" in text and "stop here" not in text
    assert "has ended" not in board.get("/dot-2")[1], "another worker's job says nothing here"


def test_finished_list_names_the_worker_with_its_number(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("duet-2")
    board.push("stuck duet-2: no access")
    text = board.get("/")[1]
    assert "<td>duet-2</td>" in text
    assert "<td>duet</td>" not in text


def test_a_worker_who_finds_nothing_is_told_to_stop(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    board.pr(8, body="Closes #5")
    board.push("next dot-1")
    for _ in range(2):
        text = board.get("/dot-1")[1]
        assert NONE in text and "stop here" in text and "Now ask" not in text


def test_the_pages_accept_nothing(board: Board) -> None:
    request = urllib.request.Request(board.url + "/dot-1", b"agent=dot")
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=20)
    assert refused.value.code == 501


def test_asking_again_keeps_an_open_job(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    board.db.batch([("UPDATE factory_lease SET expires_at = unixepoch() + 60", {})])
    assert "Issue 5" in board.ask("dot-1")
    left = board.db.read("SELECT min(expires_at) - unixepoch() AS n FROM factory_lease")[0]["n"]
    assert int(left) > 3000


def test_an_ask_that_overtakes_the_finished_work_still_gets_the_next_job(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    assert "Issue 5" in board.ask("dot-1"), "its pull request has not arrived yet"
    board.pr(8, body="Closes #5")
    assert "Issue 6" in board.get("/dot-1")[1]


def test_a_stuck_worker_gives_the_job_back(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    assert HELD not in board.ask("dot-1", "stuck {}: the issue is unclear")
    note = board.db.read("SELECT note FROM factory_board_outcome")[0]["note"]
    assert note == "the issue is unclear"
    assert HELD not in board.ask("dot-1"), "it does not get the same job again"
    assert "Issue 5" in board.ask("buffy-1")


def test_both_words_in_one_push_are_answered_in_order(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    board.push("stuck dot-1: no access", "next dot-1")
    assert "Issue 6" in board.get("/dot-1")[1]


def test_stuck_cancels_an_earlier_ask_to_keep_the_job(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    board.push("next dot-1", "stuck dot-1: no access")
    assert HELD not in board.get("/dot-1")[1]
    assert HELD not in board.get("/dot-1")[1], "the older ask must not take a new job later"
    assert "Issue 6" in board.ask("dot-1")


def test_stuck_after_the_time_ran_out_gives_up_only_the_old_job(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    claim = board.db.read("SELECT claim_id FROM factory_lease LIMIT 1")[0]["claim_id"]
    support.expire(board.db, board.repo, claim)
    board.push("next dot-1", "stuck dot-1: no access", "next dot-1")
    assert "Issue 6" in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 5, "gave-up")]


def test_a_job_whose_time_ran_out_goes_back(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    claim = board.db.read("SELECT claim_id FROM factory_lease LIMIT 1")[0]["claim_id"]
    support.expire(board.db, board.repo, claim)
    assert HELD not in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 5, "gave-up")]
    assert "Issue 5" in board.ask("buffy-1")


def test_asking_after_the_time_ran_out_gets_a_job_at_once(board: Board) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    claim = board.db.read("SELECT claim_id FROM factory_lease LIMIT 1")[0]["claim_id"]
    support.expire(board.db, board.repo, claim)
    assert "Issue 6" in board.ask("dot-1")
    assert board.outcomes() == [("dot", 5, "gave-up")]


def test_a_job_taken_over_after_its_time_never_wedges_the_first_worker(board: Board) -> None:
    board.issue(5, "factory")
    assert "5" in board.ask("dot-1")
    old = board.db.read("SELECT claim_id FROM factory_lease WHERE kind = 'external'")[0]
    support.expire(board.db, board.repo, old["claim_id"])
    assert HELD in board.ask("glm-1"), "the second worker takes the expired job"
    assert NONE in board.ask("dot-1"), "the first worker no longer has it"
    assert HELD in board.get("/glm-1")[1]
    rows = board.db.read("SELECT claim_id FROM factory_lease WHERE kind = 'external'")
    assert len(rows) == 1 and rows[0]["claim_id"] != old["claim_id"]


def test_a_failed_release_is_tried_again(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    board.issue(5, "factory")
    board.issue(6, "factory")
    board.ask("dot-1")
    board.pr(8, body="Closes #5")
    board.push("next dot-1")
    with monkeypatch.context() as patched:
        patched.setattr(board.jobs, "external_lease_action", lambda *a, **k: {"status": "conflict"})
        board.jobs.settle(board.repo)
        held = board.db.read("SELECT 1 AS x FROM factory_lease WHERE kind = 'external'")
        assert len(held) == 1, "no second job while the first is still held"
        board.db.batch([("UPDATE factory_board_ask SET at = at - 900 WHERE answered = 0", {})])
        board.jobs.settle(board.repo)
        assert board.db.read("SELECT 1 AS x FROM factory_board_ask WHERE answered = 0"), "kept"
    assert "Issue 6" in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 5, "done")]


def test_racing_agents_never_share_a_job(board: Board) -> None:
    for number in (5, 6, 7):
        board.issue(number, "factory")
    with ThreadPoolExecutor(6) as pool:
        for n in range(6):
            board.push(f"next agent-{n}")
        texts = [text for _, text in pool.map(lambda n: board.get(f"/agent-{n}"), range(6))]
    got = sorted(text.split("Issue ")[1][0] for text in texts if "Claimed for" in text)
    assert got == ["5", "6", "7"]


def test_the_printed_command_works_in_a_real_clone(board: Board, tmp_path: Path) -> None:
    server = importlib.import_module("factory_board_server")
    env = {**os.environ, "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path)}
    for role in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{role}_NAME": "t", f"GIT_{role}_EMAIL": "t@example.com"}

    def sh(line: str, where: Path) -> str:
        done = subprocess.run(
            ["sh", "-c", line], cwd=where, env=env, capture_output=True, text=True, timeout=30
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    sh("git init -q --bare origin.git && git init -q -b board one", tmp_path)
    sh("git commit -q --allow-empty -m start && git push -q ../origin.git board", tmp_path / "one")
    sh("git clone -q origin.git two", tmp_path)
    for words in ("next dot-1", "stuck dot-1: it is odd"):
        sh(server.command(words), tmp_path / "two")
    log = sh("git log --format=%s board", tmp_path / "origin.git").splitlines()
    assert log == ["stuck dot-1: it is odd", "next dot-1", "start"]


def test_a_job_everyone_gives_up_on_stops_going_round(board: Board) -> None:
    board.issue(5, "factory")
    limit = board.jobs.FACTORY_NO_DIFF_RETRY_LIMIT
    names = [f"agent{chr(97 + n)}-1" for n in range(limit + 1)]
    for n, name in enumerate(names):
        assert ("Claimed for" in board.ask(name)) == (n < limit)
        board.ask(name, "stuck {}: no idea")


def test_an_issue_found_already_done_is_not_offered_again(board: Board) -> None:
    board.issue(5, "factory")
    assert "`already done`" in board.ask("dot-1")
    board.ask("dot-1", "stuck {}: Already done by pull request 4")
    assert HELD not in board.ask("buffy-1")
    page = board.get("/")[1]
    assert "Waiting (0)" in page
    assert "Check and close (1)" in page and "Already done by pull request 4" in page
    board.issue(6, "factory")
    assert "Issue 6" in board.ask("buffy-1"), "other issues are still offered"

    board.issue(5, "factory", action="closed", state="closed")
    assert "Check and close" not in board.get("/")[1]
    board.issue(5, "factory", action="reopened")
    assert "Check and close" not in board.get("/")[1]
    assert "Issue 5" in board.ask("dot-1"), "reopening it gives everybody a fresh try"


def test_a_pause_stops_new_jobs(board: Board) -> None:
    cursors = importlib.import_module("factory_turso_cursors")
    board.issue(5, "factory")
    cursors.advance(board.repo, cursors.PAUSE, 1, {"reason": "owner"})
    text = board.ask("dot-1")
    assert "The factory is paused" in text and "ask again" in text and HELD not in text
    cursors.clear(board.repo, cursors.PAUSE)
    assert HELD not in board.get("/dot-1")[1], "nobody is waiting for it, so nothing is claimed"
    assert HELD in board.ask("dot-1")


def test_work_that_arrives_before_the_release_counts_as_done(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    with monkeypatch.context() as patched:
        patched.setattr(board.jobs, "external_lease_action", lambda *a, **k: {"status": "conflict"})
        board.ask("dot-1", "stuck {}: too hard")
        assert board.outcomes() == [("dot", 5, "gave-up")]
    board.pr(8, body="Closes #5")
    board.jobs.settle(board.repo)
    assert board.outcomes() == [("dot", 5, "done")]


def test_a_conflict_nobody_announced_becomes_a_repair_job(board: Board) -> None:
    board.pr(9)
    board.check(A, "failure")
    assert board.todo() == [(9, "ci-repair")]
    found = {"number": 9, "headRefOid": A, "mergeable": "CONFLICTING"}
    assert board.items.mark_conflicts(board.repo, [found]) == 1
    assert board.todo() == [(9, "merge-conflict")]
    board.items.mark_conflicts(board.repo, [found | {"mergeable": "UNKNOWN"}])
    board.items.mark_conflicts(board.repo, [found | {"headRefOid": B, "mergeable": "MERGEABLE"}])
    assert board.todo() == [(9, "merge-conflict")], "no answer, or another head, changes nothing"
    board.items.mark_conflicts(board.repo, [found | {"mergeable": "MERGEABLE"}])
    assert board.todo() == [(9, "ci-repair")]


def test_an_approved_change_left_in_conflict_is_not_stranded(board: Board) -> None:
    board.pr(9)
    board.check(A, "success")
    board.review(9, "Verdict: approve")
    assert board.todo() == []
    board.items.mark_conflicts(
        board.repo, [{"number": 9, "headRefOid": A, "mergeable": "CONFLICTING"}]
    )
    assert board.todo() == [(9, "merge-conflict")]

def test_old_gave_ups_expire_after_24_hours(board: Board) -> None:
    import time

    board.issue(5, "factory")
    limit = board.jobs.FACTORY_NO_DIFF_RETRY_LIMIT
    names = [f"agent{chr(97 + n)}-1" for n in range(limit)]
    for name in names:
        assert "Claimed for" in board.ask(name)
        board.ask(name, "stuck {}: no idea")
    assert HELD not in board.ask("zack-1")

    old = int(time.time()) - 25 * 3600
    board.db.batch([("UPDATE factory_board_outcome SET at = :old WHERE result = 'gave-up'", {"old": old})])
    assert HELD in board.ask("zack-1")


def test_blocked_jobs_show_reason_on_board_page(board: Board) -> None:
    import time

    board.issue(5, "factory")
    limit = board.jobs.FACTORY_NO_DIFF_RETRY_LIMIT
    names = [f"agent{chr(97 + n)}-1" for n in range(limit)]
    for name in names:
        assert "Claimed for" in board.ask(name)
        board.ask(name, "stuck {}: no idea")

    status, text = board.get("/")
    assert status == 200
    assert "Blocked (1)" in text
    assert "gave up" in text
    assert "resets after 24h" in text
    assert "Waiting (0)" in text

    old = int(time.time()) - 25 * 3600
    board.db.batch([("UPDATE factory_board_outcome SET at = :old WHERE result = 'gave-up'", {"old": old})])
    status, text = board.get("/")
    assert "Blocked" not in text
    assert "Waiting (1)" in text

def test_a_body_only_repair_does_not_loop_or_trigger_same_head_review(board: Board) -> None:
    """Metadata/body-only repair at an unchanged head stops repair work, no re-review loop."""
    board.pr(9)
    board.check(A, "success")
    board.review(9, "Verdict: changes-requested")
    assert board.ask("dot-1").count("Fix the review comments") == 1
    assert HELD not in board.ask("dot-1", "stuck dot-1: body-only repair done, no code push")
    assert board.todo() == []
    board.pr(9, B, "synchronize")
    board.check(B, "success")
    assert board.todo() == [(9, "review")]
