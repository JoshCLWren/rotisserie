"""``baste answer``: claim commands answered without an Actions runner."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_comment_claims import CommentGitHub  # type: ignore[import-not-found]
from test_label_claims import REPO, Neon, neon  # type: ignore[import-not-found]

from rotisserie.factory_console.service import answer, labelclaims
from rotisserie.factory_console.service.claim_status import STATUS_MARKER, status_comment

__all__ = ["neon"]

NOW = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
MADE = "2026-12-22T05:50:00Z"


def comment(number: int, body: str, login: str = "sam", **extra: object) -> dict[str, Any]:
    return {
        "id": number,
        "body": body,
        "user": {"login": login, "type": "User"},
        "created_at": MADE,
        "updated_at": MADE,
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/7",
        "html_url": f"https://github.com/{REPO}/issues/7#issuecomment-{number}",
        "reactions": {"eyes": 0},
        **extra,
    }


class LocalGitHub(CommentGitHub):  # type: ignore[misc]
    """Serves the repository's recent comments and records who reacted with eyes."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        super().__init__({7: {"factory:available"}})
        self.rows = {row["id"]: row for row in rows}
        self.eyes: dict[int, list[str]] = {}

    def react(self, number: int, login: str) -> None:
        self.eyes.setdefault(number, []).append(login)
        self.rows[number]["reactions"] = {"eyes": len(self.eyes[number])}

    def whoami(self) -> str:
        return "sam"

    def repo_api(self, route: str) -> Any:
        if route.startswith("issues/comments?"):
            return list(reversed(self.rows.values()))
        if route.startswith("issues/comments/"):
            number = int(route.split("/")[2])
            return [{"user": {"login": login}} for login in self.eyes.get(number, [])]
        return super().repo_api(route)

    def gh(self, *args: str, **kwargs: Any) -> str:
        if args == ("api", f"repos/{REPO}"):
            return json.dumps({"full_name": REPO})
        if args[1].endswith("/reactions"):
            self.react(int(args[1].split("/")[-2]), "sam")
            return "{}"
        return str(super().gh(*args, **kwargs))


def job(github: LocalGitHub, number: int) -> dict[str, object]:
    """The Actions job handles the same comment."""
    payload = {
        "action": "created",
        "sender": {"login": "sam", "type": "User"},
        "issue": {"number": 7},
        "comment": github.rows[number],
    }
    return labelclaims.handle(github, "issue_comment", payload, {"GITHUB_ACTOR": "sam"})


def waiting(github: LocalGitHub) -> list[object]:
    return [row["id"] for row in answer.pending(github, login="sam", now=NOW)]


def test_a_claim_is_granted_once_by_whoever_answers_first(neon: Neon) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))

    first = answer.answer(github, now=NOW)

    assert [row["status"] for row in first] == ["reserved"]
    assert "Accepted" in github.comments[7][0]["body"]
    assert answer.answer(github, now=NOW) == []
    assert job(github, 1) == {"status": "ignored", "reason": "already answered"}


@pytest.mark.parametrize(
    "row",
    [
        comment(1, "/claim dot-abcd", login="someone-else"),
        comment(1, "/claim dot-abcd", updated_at="2026-12-22T05:55:00Z"),
        comment(1, "/claim dot-abcd", created_at="2026-12-22T01:00:00Z"),
        comment(1, "I will /claim this"),
        comment(1, "/release dot-abcd"),
    ],
    ids=["another account", "edited", "old", "not a command", "release"],
)
def test_the_job_keeps_what_this_computer_must_not_answer(row: dict[str, Any]) -> None:
    assert waiting(LocalGitHub(row)) == []


@pytest.mark.parametrize("login", ["sam", "github-actions[bot]"])
def test_a_mark_by_the_author_or_the_job_means_answered(login: str) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))
    github.react(1, login)
    assert waiting(github) == []


def test_a_strangers_reaction_does_not_block_the_answer(neon: Neon) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))
    github.react(1, "stranger")
    assert waiting(github) == [1]
    assert job(github, 1)["status"] == "reserved"


def test_a_claim_never_overtakes_or_revives_after_a_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(labelclaims, "_holder", lambda *_: {"claim_id": "dot"})
    released = comment(2, "/release dot-abcd")
    github = LocalGitHub(comment(1, "/claim dot-abcd"), released, comment(3, "/claim buffy-wxyz"))
    assert waiting(github) == []  # the job has not released it yet

    github.react(2, "github-actions[bot]")
    assert waiting(github) == [3]  # the older claim ended with the release


@pytest.mark.parametrize(
    ("name", "holder", "expected"),
    [
        ("buffy-wxyz", None, [3]),
        ("dot-abcd", None, [3]),
        ("buffy-wxyz", {"claim_id": "dot"}, []),
    ],
    ids=["moot", "same agent", "still held"],
)
def test_a_claim_waits_only_for_a_release_that_could_still_act(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    holder: dict[str, str] | None,
    expected: list[int],
) -> None:
    monkeypatch.setattr(labelclaims, "_holder", lambda *_: holder)
    github = LocalGitHub(comment(2, "/release dot-abcd"), comment(3, f"/claim {name}"))
    assert waiting(github) == expected


@pytest.mark.parametrize(
    ("later", "holder", "expected"),
    [
        ("oc-8091", None, [1]),
        ("oc-8091", {"claim_id": "oc"}, []),
        ("buffy-h4tx", None, []),
    ],
    ids=["another agent, item free", "another agent, still held", "the claimant"],
)
def test_a_later_release_by_another_agent_ends_no_claim_on_a_free_item(
    monkeypatch: pytest.MonkeyPatch,
    later: str,
    holder: dict[str, str] | None,
    expected: list[int],
) -> None:
    monkeypatch.setattr(labelclaims, "_holder", lambda *_: holder)
    github = LocalGitHub(comment(1, "/claim buffy-h4tx"), comment(2, f"/release {later}"))
    assert waiting(github) == expected


def test_an_agent_can_claim_again_before_the_job_answers_its_release(neon: Neon) -> None:
    github = reclaimed()

    results = answer.answer(github, now=NOW)

    assert [row["comment"] for row in results] == [3]
    assert job(github, 2) == {"status": "ignored", "reason": "already answered"}
    holder = labelclaims._holder(github, 7)
    assert holder is not None and holder["client"] == "agent.dot-abcd"


def reclaimed() -> LocalGitHub:
    """An agent claimed, then released and claimed again; the job answered nothing."""
    github = LocalGitHub(comment(1, "/claim dot-abcd"))
    answer.answer(github, now=NOW)
    github.rows[2] = comment(2, "/release dot-abcd")
    github.rows[3] = comment(3, "/claim dot-abcd")
    return github


def test_an_expired_lease_is_left_for_the_job(neon: Neon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(labelclaims, "_evidence", lambda *_: "")
    github = reclaimed()
    neon.claims[7]["expires_at"] = "2026-12-22T05:59:00+00:00"
    assert waiting(github) == []

    job(github, 2)

    assert [row["status"] for row in answer.answer(github, now=NOW)] == ["reserved"]


def test_a_claim_that_was_not_renewed_leaves_the_release_for_the_job(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = reclaimed()
    monkeypatch.setattr(labelclaims, "renew", lambda *_: {"status": "conflict"})

    answer.answer(github, now=NOW)

    assert 2 not in github.eyes


def test_a_failed_mark_is_retried_and_does_not_stop_the_next(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = reclaimed()
    github.rows[4] = comment(4, "/help")
    react = github.react

    def broken(number: int, login: str) -> None:
        if number == 2:
            raise RuntimeError("502")
        react(number, login)

    monkeypatch.setattr(github, "react", broken)
    assert [row["status"] for row in answer.answer(github, now=NOW)] == ["failed", "answered"]

    monkeypatch.setattr(github, "react", react)
    assert waiting(github) == [3]
    answer.answer(github, now=NOW)
    job(github, 2)
    assert neon.claims[7]["client"] == "agent.dot-abcd"


def test_a_refused_claim_leaves_the_release_for_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(labelclaims, "_holder", lambda *_: None)
    monkeypatch.setattr(labelclaims, "request", lambda *_, **__: {"status": "conflict"})
    github = LocalGitHub(comment(2, "/release dot-abcd"), comment(3, "/claim dot-abcd"))

    answer.answer(github, now=NOW)

    assert 2 not in github.eyes


def test_a_failed_claim_stays_waiting_and_does_not_stop_the_next(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"), comment(2, "/help"))

    def broken(*_: object, **__: object) -> dict[str, object]:
        raise RuntimeError("down")

    monkeypatch.setattr(labelclaims, "request", broken)

    results = answer.answer(github, now=NOW)

    assert [row["status"] for row in results] == ["failed", "answered"]
    assert waiting(github) == [1]


def test_an_unreadable_store_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))

    def unreadable(*_: object) -> None:
        raise RuntimeError("no store")

    monkeypatch.setattr(labelclaims, "_holder", unreadable)

    assert [row["status"] for row in answer.answer(github, now=NOW)] == ["failed"]
    assert (github.comments, github.writes, github.eyes) == ({}, [], {})


def test_the_job_does_not_mark_a_claim_the_store_could_not_decide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))
    monkeypatch.setattr(labelclaims, "request", lambda *_: {"status": "held", "store": "unknown"})
    job(github, 1)
    assert waiting(github) == [1]


def test_the_status_comment_renews_no_claim(neon: Neon, monkeypatch: pytest.MonkeyPatch) -> None:
    def renewed(*_: object) -> dict[str, object]:
        raise AssertionError("a status comment is not a sign of life")

    monkeypatch.setattr(labelclaims, "renew", renewed)
    github = LocalGitHub(comment(1, STATUS_MARKER + "\nAccepted"))
    assert job(github, 1) == {"status": "ignored", "reason": "status comment"}


def test_the_owner_comment_is_the_one_status_comment() -> None:
    github = LocalGitHub()
    status_comment(github, 7, ["one"])
    github.comments[7][0].update(user={"login": "sam"}, author_association="OWNER")
    status_comment(github, 7, ["two"])
    assert len(github.comments[7]) == 1

    github.comments[7][0].update(author_association="NONE", body=STATUS_MARKER)
    status_comment(github, 7, ["three"])
    assert len(github.comments[7]) == 2


@pytest.mark.parametrize("successor", ["dot-abcd", "other-wxyz", None])
@pytest.mark.parametrize("move_after_receipt_check", [False, True])
def test_local_release_runs_without_an_actions_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    successor: str | None,
    move_after_receipt_check: bool,
) -> None:
    """Actual local answer, issue-comment dispatch, disposable ledger and trusted replay."""
    from test_external_agent_claims import GitHubDouble  # type: ignore[import-not-found]

    from rotisserie.factory_console import runtime

    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "release.sqlite"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    state = runtime.module("factory_state_ledger")

    core = importlib.import_module("factory_turso_core")
    core.use_store(None)
    now = datetime.now(UTC).replace(microsecond=0)
    made = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    github = LocalGitHub(comment(12, "/release dot-abcd", created_at=made, updated_at=made))
    github.items[7].add("agent:dot-abcd")
    pr = GitHubDouble()
    pr.open_prs = [
        {
            "number": 9,
            "isDraft": False,
            "body": "Closes #7",
            "title": "Implement issue",
            "headRefName": "work-7",
        }
    ]
    default_gh = github.gh
    default_read = github.repo_api

    def gh(*args: str, **kwargs: Any) -> str:
        if args[:2] in (("pr", "list"), ("pr", "checks")) or args == ("api", f"repos/{REPO}"):
            return str(pr.gh(*args, **kwargs))
        if any("/pulls/9/" in arg or "/issues/9/" in arg for arg in args):
            if args[:3] == ("api", "--paginate", "--slurp") and "comments?" in args[3]:
                return json.dumps(
                    [
                        [
                            {"body": msg, "user": {"login": "github-actions[bot]"}}
                            for msg in pr.comments
                        ]
                    ]
                )
            return str(pr.gh(*args, **kwargs))
        return default_gh(*args, **kwargs)

    monkeypatch.setattr(github, "gh", gh)
    monkeypatch.setattr(
        github,
        "repo_api",
        lambda path: pr.repo_api(path) if path.startswith("pulls/") else default_read(path),
    )
    monkeypatch.setattr(labelclaims, "doctor_after", lambda *_: {"status": "clean"})

    def take(name: str = "dot-abcd") -> Any:
        return state.reserve_external(
            REPO,
            "sam",
            f"agent.{name}",
            [7],
            target="issue:7",
            action="implement",
            head=None,
            observed_wip=0,
            wip_limit=8,
            offer_at=now.isoformat(),
        )

    try:
        old = take()
        assert old["status"] == "reserved"
        core.store().batch([("UPDATE factory_lease SET acquired_at=unixepoch()-60", {})])
        results = answer.answer(github, now=now)
        assert [row["handoff"] for row in results] == ["waiting-for-job"]
        assert not pr.comments and "agent:dot-abcd" not in github.items[7]
        new = take(successor) if successor else None
        if new:
            assert new["status"] == "reserved"
            github.items[7].add(f"agent:{successor}")
            status_comment(github, 7, [f"Accepted successor: `{new['claim_id']}`"])
        before_status = github.comments[7][0]["body"]
        payload = {
            "action": "created",
            "sender": {"login": "sam", "type": "User"},
            "issue": {"number": 7},
            "comment": github.rows[12],
        }
        env = {
            "GITHUB_ACTOR": "sam",
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_NAME": "issue_comment",
        }
        if move_after_receipt_check:
            before = github.repo_api

            def moving_read(route: str) -> Any:
                row = before(route)
                if route == "pulls/9":
                    pr.head = "b" * 40
                return row

            monkeypatch.setattr(github, "repo_api", moving_read)
            rejected = labelclaims.handle(github, "issue_comment", payload, env)
            assert rejected["status"] == "released"
            assert rejected["handoff"] == "refused"
            assert rejected["reason"] == "the PR head does not match this release"
            assert rejected["status_projection"] == ("fence-lost" if successor else "written")
            receipt_store = runtime.module("factory_turso_comment_release")
            receipt = receipt_store.read(REPO, 12)
            assert receipt["evidence_head"] == "a" * 40
            assert not core.event_exists(core.store(), receipt["event_id"] + ":published")
            assert not pr.comments and pr.label_writes == 0
            if not successor:
                assert "Released" in github.comments[7][0]["body"]
                assert "Handoff refused" in github.comments[7][0]["body"]
                assert "Handed off" not in github.comments[7][0]["body"]
            monkeypatch.setattr(github, "repo_api", before)
            pr.head = "a" * 40

        assert labelclaims.handle(github, "issue_comment", payload, env)["handoff"] == "published"
        again = labelclaims.handle(github, "issue_comment", payload, env)
        assert again["handoff"] == "already-published"
        assert len(pr.comments) == 1
        assert set(pr.review_labels) == {"factory", "factory:unowned", "factory:review"}
        if new:
            assert state.external_holder(REPO, 7)["claim_id"] == new["claim_id"]
            assert f"agent:{successor}" in github.items[7]
            assert github.comments[7][0]["body"] == before_status
        else:
            assert state.external_holder(REPO, 7) is None
            assert "Handed off" in github.comments[7][0]["body"]
    finally:
        core.use_store(None)


def test_unreadable_release_receipt_never_projects_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rotisserie.factory_console.service import comment_release

    github = LocalGitHub(comment(61, "/release dot-abcd"))
    status_comment(github, 7, ["Accepted, no release verified"])

    receipt_reads: list[tuple[object, ...]] = []

    def unavailable(*args: object) -> None:
        receipt_reads.append(args)
        raise RuntimeError("private store detail")

    monkeypatch.setattr(comment_release, "_receipt", unavailable)
    result = comment_release.answer(github, 7, {"GITHUB_ACTOR": "sam"}, github.rows[61], "dot-abcd")
    assert len(receipt_reads) == 1
    assert receipt_reads[0][2:4] == (7, "sam")
    assert result["status"] == "unknown"
    assert "private store detail" not in str(result)
    assert "Accepted, no release verified" in github.comments[7][0]["body"]


class Cursors:
    """The store's cursor rows, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[int, dict[str, Any]]] = {}

    def get(self, _repo: str, name: str) -> tuple[int, dict[str, Any]] | None:
        return self.rows.get(name)

    def advance(self, _repo: str, name: str, at: int, detail: dict[str, Any]) -> bool:
        self.rows[name] = (at, detail)
        return True


def lookups(github: LocalGitHub, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The reaction lists this pass and later ones ask GitHub for."""
    asked: list[str] = []
    read = github.repo_api

    def repo_api(route: str) -> Any:
        if route.startswith("issues/comments/"):
            asked.append(route.split("/")[2])
        return read(route)

    monkeypatch.setattr(github, "repo_api", repo_api)
    return asked


def test_an_answered_command_is_looked_up_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cursors = Cursors()
    monkeypatch.setattr(answer.runtime, "module", lambda _name: cursors)
    github = LocalGitHub(
        comment(1, "/claim dot-abcd"), comment(2, "/claim dot-efgh"), comment(3, "/claim dot-ijkl")
    )
    github.react(1, "sam")
    github.react(2, "stranger")
    asked = lookups(github, monkeypatch)

    assert waiting(github) == [2, 3]
    assert asked == ["1", "2"]

    asked.clear()
    assert waiting(github) == [2, 3]
    assert asked == ["2"]  # a stranger's mark proves nothing, so it is never remembered


def test_an_unreadable_store_only_costs_the_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_name: str) -> Any:
        raise RuntimeError("no store")

    monkeypatch.setattr(answer.runtime, "module", unreadable)
    github = LocalGitHub(comment(1, "/claim dot-abcd"), comment(2, "/claim dot-efgh"))
    github.react(1, "sam")
    assert waiting(github) == [2]
    assert waiting(github) == [2]


def test_a_label_repair_never_delays_the_next_claim(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    repairs: list[object] = []
    monkeypatch.setattr(labelclaims, "doctor_after", lambda *args: repairs.append(args))
    github = LocalGitHub(comment(1, "/claim dot-abcd"))

    assert [row["status"] for row in answer.answer(github, now=NOW)] == ["reserved"]

    assert repairs == []
    assert "agent:dot-abcd" in github.items[7]
