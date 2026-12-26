"""The local board: work chosen from webhook deliveries, claimed and reported without GitHub."""

from __future__ import annotations

import importlib
import json
import threading
import urllib.error
import urllib.parse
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

    def review(self, number: int, body: str, who: str = "OWNER", state: str = "commented") -> None:
        review = {"state": state, "body": body, "author_association": who, "commit_id": A}
        self.deliver(
            "pull_request_review", "submitted", pull_request={"number": number}, review=review
        )

    def post(self, path: str, **fields: str) -> tuple[int, str]:
        request = urllib.request.Request(self.url + path, urllib.parse.urlencode(fields).encode())
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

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


def claim_of(text: str) -> str:
    return text.split("Claim: ")[1].split()[0]


def test_an_agent_gets_does_and_reports_a_job(board: Board) -> None:
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    status, text = board.post("/next", key=key)
    assert status == 200 and "Build this issue: Issue 5" in text and "Closes #5" in text
    assert board.post("/next", key=key)[1] == text, "asking again returns the same claimed job"
    assert board.post("/renew", key=key, claim=claim_of(text))[0] == 200
    report = {"key": key, "claim": claim_of(text), "result": "done", "note": "opened it"}
    assert board.post("/report", **report)[0] == 200
    assert board.post("/report", **report)[0] == 409, "a finished claim cannot be reported twice"
    assert "no job for you" in board.post("/next", key=key)[1], "it does not get the same job again"


def test_a_claim_that_ran_out_can_still_be_reported(board: Board) -> None:
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    claim = claim_of(board.post("/next", key=key)[1])
    support.expire(board.db, board.repo, claim)
    status, text = board.post("/renew", key=key, claim=claim)
    assert status == 409 and "Not saved" in text
    report = {"claim": claim, "result": "done", "note": "opened it late"}
    assert board.post("/report", key=key, **report)[0] == 200
    assert board.db.read("SELECT result FROM factory_board_outcome")[0]["result"] == "done"


def test_a_worker_whose_claim_ran_out_gets_a_fresh_one(board: Board) -> None:
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    old = claim_of(board.post("/next", key=key)[1])
    support.expire(board.db, board.repo, old)
    text = board.post("/next", key=key)[1]
    assert "Issue 5" in text and claim_of(text) != old


def test_a_report_survives_a_failed_release(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    claim = claim_of(board.post("/next", key=key)[1])

    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ValueError("the store went away")

    with monkeypatch.context() as patched:
        patched.setattr(board.jobs, "external_lease_action", broken)
        assert board.post("/report", key=key, claim=claim, result="done", note="did it")[0] == 400
    assert len(board.db.read("SELECT 1 AS x FROM factory_board_outcome")) == 1
    assert "no job for you" in board.post("/next", key=key)[1], "it is not handed out again"
    assert board.db.read("SELECT 1 AS x FROM factory_lease WHERE claim_id = :c", {"c": claim}) == []


def test_unknown_keys_get_nothing_and_a_new_key_replaces_the_old(board: Board) -> None:
    board.issue(5, "factory")
    assert board.post("/next", key="wrong")[0] == 401
    assert board.post("/next")[0] == 401
    old = board.jobs.new_key(board.repo, "dot")
    new = board.jobs.new_key(board.repo, "dot")
    assert board.post("/next", key=old)[0] == 401
    assert board.post("/next", key=new)[0] == 200
    stored = board.db.read(
        "SELECT digest FROM factory_board_key WHERE repo = :r", {"r": board.repo}
    )
    assert new not in json.dumps([dict(row) for row in stored])


def test_racing_agents_never_share_a_job(board: Board) -> None:
    keys = [board.jobs.new_key(board.repo, f"agent-{n}") for n in range(6)]
    for number in (5, 6, 7):
        board.issue(number, "factory")
    with ThreadPoolExecutor(6) as pool:
        texts = [text for _, text in pool.map(lambda key: board.post("/next", key=key), keys)]
    got = sorted(text.split("Issue ")[1][0] for text in texts if "Claim: " in text)
    assert got == ["5", "6", "7"]


def test_one_agent_can_run_several_workers(board: Board) -> None:
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    board.issue(6, "factory")
    first = board.post("/next", key=key, worker="1")[1]
    second = board.post("/next", key=key, worker="2")[1]
    assert "Issue 5" in first and "Issue 6" in second
    stolen = {"claim": claim_of(first), "result": "done", "note": "x"}
    assert board.post("/report", key=key, worker="2", **stolen)[0] == 409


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
    author, other = (board.jobs.new_key(board.repo, name) for name in ("dot", "buffy"))
    board.issue(5, "factory")
    text = board.post("/next", key=author)[1]
    board.post("/report", key=author, claim=claim_of(text), result="done", note="opened")
    board.pr(8, body="Closes #5")
    board.check(A, "success")
    assert "no job for you" in board.post("/next", key=author)[1]
    text = board.post("/next", key=other)[1]
    assert "Review this pull request" in text
    report = {"key": other, "claim": claim_of(text), "result": "done", "note": "reads well"}
    assert board.post("/report", **report)[0] == 400, "a review must say its verdict"
    assert board.post("/report", **report, verdict="approve")[0] == 200
    assert board.todo() == []


def test_a_job_everyone_gives_up_on_stops_going_round(board: Board) -> None:
    board.issue(5, "factory")
    limit = board.jobs.FACTORY_NO_DIFF_RETRY_LIMIT
    for n in range(limit + 1):
        key = board.jobs.new_key(board.repo, f"agent-{n}")
        text = board.post("/next", key=key)[1]
        assert ("Claim: " in text) == (n < limit)
        if n < limit:
            board.post("/report", key=key, claim=claim_of(text), result="gave-up", note="stuck")


def test_a_pause_stops_new_jobs(board: Board) -> None:
    cursors = importlib.import_module("factory_turso_cursors")
    key = board.jobs.new_key(board.repo, "dot")
    board.issue(5, "factory")
    cursors.advance(board.repo, cursors.PAUSE, 1, {"reason": "owner"})
    assert "no job for you" in board.post("/next", key=key)[1]


def test_the_page_shows_the_work_and_escapes_titles(board: Board) -> None:
    board.issue(5, "factory", title="<script>alert(1)</script>")
    with urllib.request.urlopen(board.url + "/", timeout=20) as response:
        text = response.read().decode()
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
