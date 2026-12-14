"""A parked PR closes as a failed attempt; the second failed attempt splits its issue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import factory_review_policy as policy
import factory_self_heal as heal
import factory_self_heal_loops as loops
import factory_self_heal_park_retry as retry
import factory_self_heal_rules as rules
import factory_split_plan as plans
from factory_adopter import MARKER_PREFIX
import pytest
from tests.test_factory_item_loop import HEAD, heal_budget

from tests import turso_support as support

PR, ISSUE = 12, 40
BRANCH = f"factory/7-{ISSUE}-normalize"


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def files(count: int = 10, lines: int = 100) -> list[dict[str, Any]]:
    """A PR file list; the default is large enough to be a failed attempt."""
    return [
        {
            "filename": f"frontend/src/file{index}.tsx",
            "additions": lines // 2,
            "deletions": lines // 2,
        }
        for index in range(count)
    ]


class Hub:
    def __init__(
        self,
        repo: str,
        issue_labels: tuple[str, ...] = ("factory", "factory:unowned", "factory:review"),
        issue_comments: tuple[str, ...] = (),
        issue_body: str = "Normalize the key.",
        issue_state: str = "open",
        pr_files: list[dict[str, Any]] | None = None,
    ) -> None:
        self.repo = repo
        self.writes: list[tuple[str, tuple[str, ...], Any]] = []
        self.issue_labels = issue_labels
        self.issue_comments = issue_comments
        self.issue_body = issue_body
        self.issue_state = issue_state
        self.pr_files = files() if pr_files is None else pr_files

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if not args and path == f"issues/{ISSUE}":
            return {
                "number": ISSUE,
                "state": self.issue_state,
                "body": self.issue_body,
                "labels": [{"name": name} for name in self.issue_labels],
            }
        if not args and path.startswith("pulls/") and path.endswith("/files?per_page=100"):
            return self.pr_files
        if not args:
            return {
                "number": ISSUE,
                "state": self.issue_state,
                "body": self.issue_body,
                "labels": [{"name": name} for name in self.issue_labels],
            }
        self.writes.append((path, args, payload))
        return {}

    def comments(self, number: int) -> list[dict[str, Any]]:
        if number == ISSUE:
            return [{"body": body} for body in self.issue_comments]
        if number != PR:
            return []
        first = policy.review_marker(
            pr=PR, head=HEAD, reviewer="8", producer="7", verdict="repair"
        )
        verdict = f"{first}\nThe change misses the null case."
        old = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        return [
            {
                "body": verdict,
                "user": {"login": policy.TRUSTED_COMMENT_LOGIN},
                "created_at": old,
            }
        ]

    def review_activity(self, number: int) -> list[dict[str, Any]]:
        return self.comments(number)

    def graphql(self, query: str, **variables: object) -> dict[str, Any]:
        raise AssertionError(query)

    def paths(self) -> list[str]:
        return [path for path, _args, _payload in self.writes]


def pull(*labels: str, merge_state: str = "MERGEABLE") -> dict[str, Any]:
    names = ["factory", "factory:unowned", "factory:review", "factory:parked", *labels]
    return {
        "number": PR,
        "title": "Normalize the API key",
        "body": f"Closes #{ISSUE}",
        "html_url": f"https://github.com/o/r/pull/{PR}",
        "head": {"sha": HEAD, "ref": BRANCH},
        "mergeStateStatus": merge_state,
        "labels": [{"name": name} for name in names],
    }


def park(db: Any, repo: str, hours: float) -> None:
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.LOOP_PARKED,
                pr=PR,
                head=HEAD,
                ref="review-x",
                text="4 of 4 worker runs changed nothing.",
                stage="factory:review",
            )
        ]
    )
    age(db, repo, rules.LOOP_PARKED, hours)


def age(db: Any, repo: str, kind: str, hours: float) -> None:
    db.batch(
        [
            (
                "UPDATE factory_state_events SET created_at = created_at - :s"
                " WHERE repo = :repo AND detail ->> 'kind' = :kind",
                {"s": int(hours * 3600), "repo": repo, "kind": kind},
            )
        ]
    )


def sweep(repo: str, hub: Hub | None = None, *labels: str) -> tuple[Hub, list[dict[str, Any]]]:
    hub = hub or Hub(repo)
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [pull(*labels)], heal_budget())
    return hub, found


def written(hub: Hub, path: str) -> Any:
    return next(payload for at, _args, payload in hub.writes if at == path)


def earlier_closure(pr: int) -> str:
    return f"<!-- {MARKER_PREFIX}-{retry.NOTE_MARKER}:issue-{ISSUE}:pr-{pr}:park-1 -->"


def test_a_fresh_park_closes_the_pr_and_requeues_the_issue(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo)
    assert found[0]["kind"] == rules.PARK_CLOSED and found[0]["issue_status"] == "requeued"
    assert hub.paths()[-1] == f"pulls/{PR}"
    assert hub.writes[-1][2] == {"state": "closed"}
    assert not any("git/refs" in path or "dispatches" in path for path in hub.paths())
    text = str(written(hub, f"issues/{PR}/comments")["body"])
    assert "failed attempt" in text and BRANCH in text
    assert "4 of 4 worker runs changed nothing." in text
    assert "repair at `dddddddddddd`: The change misses the null case." in text
    assert f"pull/{PR}" in str(written(hub, f"issues/{ISSUE}/comments")["body"])
    labels = written(hub, f"issues/{ISSUE}/labels")["labels"]
    assert "factory:review" not in labels and retry.SPLIT_LABEL not in labels


def closed(db: Any, repo: str, *, head: str = HEAD, park: int = 1, hours: float = 1) -> None:
    """A closure the factory recorded at one head, older than the park's retry."""
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.PARK_CLOSED,
                pr=PR,
                head=head,
                ref=f"closed-{park}",
                text="Closed as a failed attempt.",
                park=park,
            )
        ]
    )
    age(db, repo, rules.PARK_CLOSED, hours)


def test_a_reopened_pr_is_not_closed_again(env) -> None:
    db, repo = env
    park(db, repo, 0)
    sweep(repo)
    reopened, found = sweep(repo)
    assert f"pulls/{PR}" not in reopened.paths()
    assert found == [{"pr": PR, "status": "reopened after closure"}]


def test_a_closure_at_the_current_head_is_never_repeated(env) -> None:
    """comic-pile #6726: the owner reopened the same unreviewed head at 02:56 and
    the sweep closed it again at 03:06 because the park id, not the head, changed."""
    db, repo = env
    park(db, repo, 3)
    closed(db, repo, park=1797216100, hours=1)
    hub, found = sweep(repo)
    assert found == [{"pr": PR, "status": "reopened after closure"}]
    assert f"pulls/{PR}" not in hub.paths()


def test_a_closure_at_an_older_head_does_not_block_the_current_one(env) -> None:
    db, repo = env
    park(db, repo, 3)
    closed(db, repo, head="e" * 40, hours=1)
    hub, found = sweep(repo)
    assert found[0]["kind"] == rules.PARK_CLOSED
    assert f"pulls/{PR}" in hub.paths()


def test_an_approved_head_is_not_closed_as_a_failed_attempt(env) -> None:
    db, repo = env
    park(db, repo, 0)

    class Approved(Hub):
        def comments(self, number: int) -> list[dict[str, Any]]:
            rows = super().comments(number)
            if number != PR:
                return rows
            line = policy.review_marker(
                pr=PR, head=HEAD, reviewer="9", producer="7", verdict="approve"
            )
            approved = {
                "body": f"{line}\nThe exact head is approved.",
                "user": {"login": policy.TRUSTED_COMMENT_LOGIN},
            }
            return [*rows, approved]

    hub, found = sweep(repo, Approved(repo))
    assert found == [{"pr": PR, "status": "approved at the current head"}]
    assert f"pulls/{PR}" not in hub.paths()


def test_a_repair_review_after_the_park_is_not_closed_as_a_failed_attempt(env) -> None:
    """Any verdict after the park is engagement, not 'nothing changed'."""
    db, repo = env
    park(db, repo, 3)

    class Repaired(Hub):
        def comments(self, number: int) -> list[dict[str, Any]]:
            rows = super().comments(number)
            if number != PR:
                return rows
            fresh = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            return [{**row, "created_at": fresh} for row in rows]

    hub, found = sweep(repo, Repaired(repo))
    assert found == [{"pr": PR, "status": "reviewed at the current head"}]
    assert f"pulls/{PR}" not in hub.paths()


@pytest.mark.parametrize(
    "record",
    [
        {"state": "APPROVED", "body": ""},
        {"state": "CHANGES_REQUESTED", "body": ""},
        {"state": "COMMENTED", "body": "The null case is unhandled."},
        {"body": "The null case is unhandled.", "path": "src/key.py", "diff_hunk": "@@ -1 +1 @@"},
    ],
    ids=["approved", "changes-requested", "comment-only", "inline-comment"],
)
def test_a_formal_review_at_the_parked_head_prevents_closure(env, record) -> None:
    """A reviewer engaging through the reviews endpoint is still engagement.

    Issue comments were the only source the guard read, so a changes-requested
    review submitted as a formal review was invisible and the park still fired.
    """
    db, repo = env
    park(db, repo, 3)

    class Reviewed(Hub):
        def review_activity(self, number: int) -> list[dict[str, Any]]:
            rows = super().review_activity(number)
            if number != PR:
                return rows
            fresh = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            return [
                *rows,
                {
                    "commit_id": HEAD,
                    "submitted_at": fresh,
                    "created_at": fresh,
                    "user": {"login": "reviewer"},
                    "author_association": "MEMBER",
                    **record,
                },
            ]

    hub, found = sweep(repo, Reviewed(repo))
    assert found == [{"pr": PR, "status": "reviewed at the current head"}]
    assert f"pulls/{PR}" not in hub.paths()


def test_unreadable_review_activity_preserves_the_park(env) -> None:
    db, repo = env
    park(db, repo, 0)

    class Unreadable(Hub):
        def review_activity(self, number: int) -> list[dict[str, Any]]:
            raise RuntimeError("reviews endpoint unavailable")

    hub, found = sweep(repo, Unreadable(repo))
    assert found == [
        {"pr": PR, "status": "preserve", "reason": "review activity unreadable"}
    ]
    assert hub.writes == []


def test_a_review_before_the_park_does_not_block_the_closure(env) -> None:
    db, repo = env
    park(db, repo, 3)
    hub, found = sweep(repo)
    assert found[0]["kind"] == rules.PARK_CLOSED
    assert f"pulls/{PR}" in hub.paths()


def test_the_second_failed_attempt_labels_the_issue_for_a_split(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, Hub(repo, issue_comments=(earlier_closure(7),)))
    assert found[0]["issue_status"] == "split"
    assert retry.SPLIT_LABEL in written(hub, f"issues/{ISSUE}/labels")["labels"]
    note = str(written(hub, f"issues/{ISSUE}/comments")["body"])
    assert "2 failed attempts" in note and "splits it" in note


def test_the_same_pr_closed_before_does_not_count_twice(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, Hub(repo, issue_comments=(earlier_closure(PR),)))
    assert found[0]["issue_status"] == "requeued"


def test_a_split_child_is_requeued_without_the_split_label(env) -> None:
    db, repo = env
    park(db, repo, 0)
    child = f"<!-- {MARKER_PREFIX}-{plans.CHILD_MARKER}:parent-3:index-1 -->\nPart of #3."
    hub, found = sweep(repo, Hub(repo, issue_comments=(earlier_closure(7),), issue_body=child))
    assert found[0]["issue_status"] == "requeued"
    assert retry.SPLIT_LABEL not in written(hub, f"issues/{ISSUE}/labels")["labels"]


def test_an_owner_override_keeps_the_pr_open(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, None, "factory:override")
    assert hub.writes == [] and found == [{"pr": PR, "status": "owner"}]


@pytest.mark.parametrize(("login", "kept"), [("owner", True), ("github-actions[bot]", False)])
def test_an_owner_authored_pr_stays_open(env, login: str, kept: bool) -> None:
    db, repo = env
    park(db, repo, 0)
    row = {**pull(), "user": {"login": repo.split("/")[0] if login == "owner" else login}}
    hub = Hub(repo)
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())
    closed = f"pulls/{PR}" in hub.paths()
    assert closed is not kept
    if kept:
        assert found == [{"pr": PR, "status": "owner"}]


def test_a_pushed_head_is_no_longer_parked(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo)
    moved = {**pull(), "head": {"sha": "e" * 40, "ref": BRANCH}}
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [moved], heal_budget())
    assert found == [] and hub.writes == []


def test_one_sweep_closes_at_most_three_parks(env) -> None:
    db, repo = env
    numbers = (12, 13, 14, 15)
    heal.LedgerStore(repo).record(
        [
            heal.event(kind=rules.LOOP_PARKED, pr=n, head=HEAD, ref="review-x", text="t",
                       stage="factory:review")
            for n in numbers
        ]
    )
    hub = Hub(repo)
    pulls = [{**pull(), "number": n} for n in numbers]
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), pulls, heal_budget())
    assert [p for p in hub.paths() if p.startswith("pulls/")] == ["pulls/12", "pulls/13", "pulls/14"]
    assert {"pr": 15, "status": "would-failed"} in found


@pytest.mark.parametrize(
    "branch, body",
    [
        (f"factory/work-checkpoints/issue-{ISSUE}/m/1", "No closing line."),
        ("feature/slice", f"Part of #{ISSUE}."),
    ],
)
def test_a_checkpoint_or_slice_pr_still_requeues_its_issue(env, branch: str, body: str) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo)
    row = {**pull(), "body": body, "head": {"sha": HEAD, "ref": branch}}
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())
    assert found[0]["issue"] == ISSUE and found[0]["issue_status"] == "requeued"


def test_a_closed_issue_closes_the_pr_as_superseded(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, Hub(repo, issue_state="closed"))
    assert found[0]["kind"] == rules.PARK_CLOSED and found[0]["issue_status"] == "closed"
    text = str(written(hub, f"issues/{PR}/comments")["body"])
    assert "superseded" in text and "already closed" in text


def test_a_small_real_diff_releases_the_park_for_a_targeted_repair(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo, pr_files=files(2, 10))
    found = retry.resolve_long_parks(
        hub, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    assert found[0]["status"] == "salvaged" and found[0]["action"] == "merge-conflict"
    assert f"pulls/{PR}" not in hub.paths()
    labels = written(hub, f"issues/{PR}/labels")["labels"]
    assert "factory:parked" not in labels and "factory:merge-conflict" in labels
    assert retry.evidence(repo)["retries"][PR] == 1


def test_a_second_park_after_salvage_closes_as_failed(env) -> None:
    db, repo = env
    park(db, repo, 0)
    small = Hub(repo, pr_files=files(2, 10))
    retry.resolve_long_parks(
        small, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.LOOP_PARKED,
                pr=PR,
                head=HEAD,
                ref="review-y",
                text="4 of 4 worker runs changed nothing.",
                stage="factory:review",
            )
        ]
    )
    hub = Hub(repo, pr_files=files(2, 10))
    found = retry.resolve_long_parks(
        hub, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    assert found[0]["kind"] == rules.PARK_CLOSED
    assert f"pulls/{PR}" in hub.paths()


def test_unreadable_issue_state_preserves_the_park(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo, issue_state="")
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [pull()], heal_budget())
    assert found == [
        {"pr": PR, "status": "preserve", "reason": "linked issue state unreadable"}
    ]
    assert hub.writes == []
