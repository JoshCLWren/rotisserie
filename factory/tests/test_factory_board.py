"""The local board: jobs asked for by push, claimed and ended without calling GitHub."""

from __future__ import annotations

import importlib
import os
import subprocess
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests import turso_support as support

A, B = "a" * 40, "b" * 40


class Board:
    """One board over a fresh store, driven only by recorded deliveries and HTTP."""

    def __init__(self, db: Any, repo: str) -> None:
        self.webhook = importlib.import_module("factory_github_webhook")
        self.jobs = importlib.import_module("factory_board_jobs")
        self.items = importlib.import_module("factory_board_items")
        self.db, self.repo, self.sent = db, repo, 0
        module = importlib.import_module("factory_board_server")
        self.server = module.Server(("127.0.0.1", 0), repo)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def deliver(self, event: str, action: str, **payload: Any) -> None:
        self.sent += 1
        body = {"action": action, **payload}
        self.webhook.record(self.db, f"{self.repo}-{self.sent}", event, body, self.repo)

    def pr(self, number: int, head: str = A, action: str = "opened", **extra: Any) -> None:
        subject = {
            "number": number,
            "state": "open",
            "title": f"Change {number}",
            "body": "",
            "draft": False,
            "head": {"sha": head, "ref": f"work-{number}"},
            "mergeable_state": "unknown",
            "labels": [],
            "created_at": f"2026-12-01T00:00:{number:02d}Z",
            "updated_at": f"2026-12-02T00:00:{self.sent:02d}Z",
        }
        self.deliver("pull_request", action, pull_request=subject | extra)

    def issue(self, number: int, *labels: str, action: str = "opened", **extra: Any) -> None:
        subject = {
            "number": number,
            "state": "open",
            "title": f"Issue {number}",
            "body": "",
            "labels": [{"name": name} for name in labels],
            "created_at": f"2026-12-01T00:00:{number:02d}Z",
            "updated_at": f"2026-12-02T00:00:{self.sent:02d}Z",
        }
        self.deliver("issues", action, issue=subject | extra)

    def check(self, head: str, conclusion: str | None, run: int = 1, name: str = "tests") -> None:
        run_ = {
            "id": run,
            "name": name,
            "head_sha": head,
            "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion,
        }
        self.deliver("check_run", "completed" if conclusion else "created", check_run=run_)

    def review(
        self,
        number: int,
        body: str,
        who: str = "OWNER",
        state: str = "commented",
        action: str = "submitted",
        review_id: int = 0,
    ) -> int:
        """Deliver one review event and return the review's id."""
        found = review_id or self.sent + 1
        review = {
            "id": found,
            "state": state,
            "body": body,
            "author_association": who,
            "commit_id": A,
        }
        self.deliver("pull_request_review", action, pull_request={"number": number}, review=review)
        return found

    def push(self, *messages: str, branch: str = "board") -> None:
        commits = [{"message": message} for message in messages]
        self.deliver("push", "", ref=f"refs/heads/{branch}", commits=commits)

    def get(self, path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(self.url + path, timeout=20) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def ask(self, name: str, words: str = "next {}") -> str:
        """Push an ask, then read that worker's page."""
        self.push(words.format(name))
        return self.get(f"/{name}")[1]

    def outcomes(self) -> list[tuple[str, int, str]]:
        rows = self.db.read("SELECT agent, number, result FROM factory_board_outcome ORDER BY at")
        return [(str(r["agent"]), int(r["number"]), str(r["result"])) for r in rows]

    def todo(self) -> list[tuple[int, str]]:
        self.items.refresh(self.repo)
        return [(job.number, job.action) for job in self.jobs.jobs(self.repo)]


@pytest.fixture(params=support.kinds())
def board(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Board]:
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    # Any attempt to run gh fails: the board must never need it.
    monkeypatch.setenv("PATH", str(tmp_path))
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        running = Board(db, repo)
        yield running
        running.server.shutdown()


NONE = "There is no job for"


def test_a_push_gets_a_job_and_the_pull_request_ends_it(board: Board) -> None:
    board.issue(5, "factory")
    assert NONE in board.get("/dot-1")[1], "looking at a page never takes work"
    text = board.ask("dot-1")
    assert "Build this issue: Issue 5" in text and "Closes #5" in text
    assert board.get("/dot-1")[1] == text, "the job stays on the page"
    board.pr(8, body="Closes #5")
    assert NONE in board.get("/dot-1")[1]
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
    assert NONE in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 9, "done")]


def test_running_a_cancelled_check_again_ends_its_repair(board: Board) -> None:
    board.pr(9)
    board.check(A, "success", name="lint")
    board.check(A, "cancelled")
    assert "Fix the failing checks" in board.ask("dot-1")
    board.check(A, None, run=2)
    assert "Claimed for dot-1" in board.get("/dot-1")[1], "it has not passed yet"
    board.check(A, "success", run=2)
    assert NONE in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 9, "done")]


def test_a_repair_that_is_no_longer_needed_ends(board: Board) -> None:
    board.pr(8, mergeable_state="dirty")
    assert "Resolve the merge conflict" in board.ask("dot-1")
    board.pr(8, action="edited", mergeable_state="clean")
    assert NONE in board.get("/dot-1")[1]
    board.check(A, "success")
    board.review(8, "Verdict: changes-requested")
    assert "Fix the review comments" in board.ask("dot-1")
    board.review(8, "Verdict: approve")
    assert NONE in board.get("/dot-1")[1]
    assert board.outcomes() == [("dot", 8, "done")] * 2


def test_only_a_well_formed_push_to_the_board_branch_counts(board: Board) -> None:
    board.issue(5, "factory")
    board.push("next dot-1", branch="main")
    board.push("next <b>dot</b>-1", "please next dot-1", "next dot-1 now", "next -1")
    assert NONE in board.get("/dot-1")[1]
    board.deliver("issue_comment", "created", issue={"number": 5}, comment={"body": "next dot-1"})
    assert NONE in board.get("/dot-1")[1]
    assert board.get("/<b>")[0] == 404
    assert "Issue 5" in board.ask("dot-1")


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
    assert NONE in board.ask("dot-1", "stuck {}: the issue is unclear")
    note = board.db.read("SELECT note FROM factory_board_outcome")[0]["note"]
    assert note == "the issue is unclear"
    assert NONE in board.ask("dot-1"), "it does not get the same job again"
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
    assert NONE in board.get("/dot-1")[1]
    assert NONE in board.get("/dot-1")[1], "the older ask must not take a new job later"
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
    assert NONE in board.get("/dot-1")[1]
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


def test_nobody_reviews_their_own_work(board: Board) -> None:
    board.issue(5, "factory")
    board.ask("dot-1")
    board.pr(8, body="Closes #5")
    board.check(A, "success")
    assert NONE in board.ask("dot-2")
    assert "Review this pull request" in board.ask("buffy-1")
    board.review(8, "Verdict: approve")
    assert board.todo() == []


def test_a_job_everyone_gives_up_on_stops_going_round(board: Board) -> None:
    board.issue(5, "factory")
    limit = board.jobs.FACTORY_NO_DIFF_RETRY_LIMIT
    names = [f"agent{chr(97 + n)}-1" for n in range(limit + 1)]
    for n, name in enumerate(names):
        assert ("Claimed for" in board.ask(name)) == (n < limit)
        board.ask(name, "stuck {}: no idea")


def test_a_pause_stops_new_jobs(board: Board) -> None:
    cursors = importlib.import_module("factory_turso_cursors")
    board.issue(5, "factory")
    cursors.advance(board.repo, cursors.PAUSE, 1, {"reason": "owner"})
    assert "The factory is paused. There is no job" in board.ask("dot-1")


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
