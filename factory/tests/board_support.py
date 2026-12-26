"""One board over a fresh store, driven by recorded webhooks and page views."""

from __future__ import annotations

import importlib
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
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


HELD = "Claimed for"
