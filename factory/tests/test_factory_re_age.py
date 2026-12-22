"""Re-age: one fresh commit, one replacement, no lost work (no network)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "factory/.github/scripts"))
import factory_re_age as re_age
from factory_branch_sync import HubError

REPO = "acme/shop"
MAIN, HEAD = "m" * 40, "a" * 40


class Crash(RuntimeError):
    pass


class Hub:
    """A small GitHub: enough state for a re-age to read back what it wrote."""

    def __init__(self) -> None:
        self.main = MAIN
        self.pulls: dict[int, dict] = {}
        self.commits = {MAIN: {"tree": {"sha": "tree-main"}, "parents": []}}
        self.refs: dict[str, str] = {}
        self.comments: dict[int, list[dict]] = {}
        self.reviews: dict[int, list[dict]] = {}
        self.threads: list[dict] = []
        self.log = [
            {
                "parents": [{}],
                "commit": {
                    "message": "work\n\nModel: glm-5.3",
                    "author": {"name": "Ada", "email": "ada@example.com"},
                },
            }
        ]
        self.moved = ["db.rs", "only-main.rs"]
        self.files = ["db.rs", "only-pr.rs"]
        self.writes: list[tuple[str, str]] = []
        self.crash_on = ""

    def add(self, number: int = 7, **changes) -> dict:
        merge = f"merge-{number}"
        pull = {
            "number": number, "state": "open", "draft": False, "title": "Fix the shelf",
            "body": "Closes #5.", "created_at": "2026-12-01T10:00:00Z",
            "user": {"login": "ada"}, "mergeable": True, "merge_commit_sha": merge,
            "head": {"sha": HEAD, "ref": "fix/shelf", "repo": {"full_name": REPO}},
            "base": {"ref": "main"}, "labels": [{"name": "factory"}, {"name": "factory:review"}],
        }  # fmt: skip
        pull.update(changes)
        self.pulls[number] = pull
        parents = [{"sha": self.main}, {"sha": pull["head"]["sha"]}]
        self.commits[merge] = {"tree": {"sha": "tree-both"}, "parents": parents}
        return pull

    def labels(self, number: int) -> set[str]:
        return {label["name"] for label in self.pulls[number]["labels"]}

    def __call__(self, path, method="GET", body=None):
        path = path.removeprefix(f"repos/{REPO}/")
        if path == "graphql":
            page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.threads}
            return {"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}
        if method != "GET":
            self.writes.append((method, path))
            if self.crash_on and re.search(self.crash_on, f"{method} {path}"):
                self.crash_on = ""
                raise Crash("connection lost")
        base, _, query = path.partition("?")
        parts = base.split("/")
        if base == "pulls" and method == "GET":
            branch = re.search(r"head=acme:([^&]+)", query)[1]
            return [p for p in self.pulls.values() if p["head"]["ref"] == branch]
        if base == "pulls":
            number = max(self.pulls) + 1
            pull = self.add(number, title=body["title"], body=body["body"], labels=[])
            pull["head"] = {**pull["head"], "ref": body["head"], "sha": self.refs[body["head"]]}
            self.commits[f"merge-{number}"]["parents"][1]["sha"] = pull["head"]["sha"]
            return pull
        if parts[0] == "pulls" and len(parts) == 2:
            pull = self.pulls[int(parts[1])]
            pull.update(body or {})
            return json.loads(json.dumps(pull))
        if parts[0] == "pulls":
            rows = {
                "reviews": self.reviews.get(int(parts[1]), []),
                "commits": self.log,
                "files": [{"filename": name} for name in self.files],
            }[parts[2]]
            return rows
        if parts[0] == "compare":
            return {"files": [{"filename": name} for name in self.moved]}
        if parts[2:] == ["labels"]:
            self.pulls[int(parts[1])]["labels"] = [{"name": name} for name in body["labels"]]
            return None
        if parts[2:] == ["comments"]:
            rows = self.comments.setdefault(int(parts[1]), [])
            if method == "POST":
                rows.append(body)
            return rows
        if base.startswith("git/ref/heads/"):
            return {"object": {"sha": self.main}}
        if base.startswith("git/matching-refs/"):
            return [{"ref": f"refs/heads/{name}"} for name in self.refs]
        if base == "git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return None
        if base == "git/commits":
            sha = f"fresh-{len(self.commits)}"
            tree, parents = {"sha": body["tree"]}, [{"sha": p} for p in body["parents"]]
            self.commits[sha] = {"tree": tree, "parents": parents, "message": body["message"]}
            return {"sha": sha}
        if base.startswith("git/commits/"):
            return self.commits[parts[2]]
        raise AssertionError(f"unexpected request: {method} {path}")


class Leases:
    consulted = True

    def __init__(self, holder=None, token: str | None = "token") -> None:
        self.held, self.token = holder, token
        self.released: list[int] = []

    def holder(self, number):
        return self.held

    def acquire(self, number):
        return self.token

    def release(self, number, token):
        self.released.append(number)


def ager(hub, leases=None, sleep=lambda _: None):
    return re_age.ReAger(hub, leases or Leases(), REPO, sleep=sleep)


@pytest.fixture
def hub() -> Hub:
    return Hub()


def test_the_change_becomes_one_commit_on_main_in_a_new_pull_request(hub) -> None:
    hub.add(labels=[{"name": n} for n in ("factory", "factory:review", "factory:unowned", "bug",
                                          "via:zai/glm-5.3", "ralph-priority:low")])  # fmt: skip
    leases = Leases()
    outcome = ager(hub, leases).run(7)
    assert (outcome.status, outcome.replacement, outcome.count) == (re_age.RE_AGED, 8, 1)
    fresh = hub.pulls[8]
    commit = hub.commits[fresh["head"]["sha"]]
    assert commit["tree"]["sha"] == "tree-both"
    assert [parent["sha"] for parent in commit["parents"]] == [MAIN]
    assert commit["message"].endswith(
        "Co-Authored-By: Ada <ada@example.com>\nModel: glm-5.3\n"
    )
    assert hub.labels(8) == {"factory", "factory:review", "factory:unowned", "bug",
                             "via:zai/glm-5.3", "ralph-priority:critical"}  # fmt: skip
    assert "Closes #5." in fresh["body"] and "First opened 2026-12-01" in fresh["body"]
    assert hub.pulls[7]["state"] == "closed"
    assert "Re-aged as #8" in hub.comments[7][0]["body"]
    assert leases.released == [7]
    # The old branch is never moved or deleted.
    assert not any(method == "DELETE" for method, _ in hub.writes)
    assert "fix/shelf" not in hub.refs


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"state": "closed"}, "not open"),
        ({"draft": True}, "draft"),
        ({"head": {"sha": HEAD, "ref": "x", "repo": {"full_name": "eve/shop"}}}, "fork"),
        ({"head": {"sha": HEAD, "ref": "x", "repo": None}}, "fork"),
        ({"user": {"login": "dependabot[bot]"}}, "dependency bot"),
        ({"body": "<!-- factory-execution:manual-only -->"}, "manual-only"),
        ({"labels": [{"name": "factory:blocked"}]}, "on hold"),
        ({"labels": [{"name": "factory:ready"}]}, "approved"),
    ],
)
def test_each_protected_pull_request_is_left_alone(hub, change, reason) -> None:
    hub.add(**change)
    outcome = ager(hub).run(7)
    assert outcome.status == re_age.SKIPPED and reason in outcome.text
    assert hub.writes == []


def _review(state: str, commit: str = HEAD, login: str = "bo") -> dict:
    return {"state": state, "commit_id": commit, "user": {"login": login},
            "body": "Handle an empty shelf.", "html_url": "https://example.com/r1"}  # fmt: skip


def test_an_approval_protects_only_the_commit_it_names(hub) -> None:
    hub.add()
    hub.reviews[7] = [_review("APPROVED")]
    assert "approved" in ager(hub).run(7).text
    assert hub.writes == []
    hub.reviews[7] = [_review("APPROVED", "b" * 40)]
    assert ager(hub).run(7).status == re_age.RE_AGED
    assert 8 not in hub.reviews


@pytest.mark.parametrize("leases", [Leases(holder="worker 12"), Leases(token=None)])
def test_a_claimed_pull_request_is_left_alone(hub, leases) -> None:
    hub.add()
    assert ager(hub, leases).run(7).status == re_age.SKIPPED
    assert hub.writes == []


def test_open_findings_move_to_the_new_pull_request(hub) -> None:
    hub.add()
    hub.reviews[7] = [_review("CHANGES_REQUESTED")]
    comment = {"nodes": [{"body": "Off by one", "url": "https://example.com/t1"}]}
    hub.threads = [
        {"isResolved": False, "path": "db.rs", "line": 4, "comments": comment},
        {"isResolved": True, "path": "done.rs", "line": 1, "comments": comment},
    ]
    ager(hub).run(7)
    body = hub.pulls[8]["body"]
    assert "> Handle an empty shelf." in body and "`db.rs:4`" in body and "> Off by one" in body
    assert "done.rs" not in body
    assert "factory:changes-requested" in hub.labels(8) and "factory:review" not in hub.labels(8)


def test_a_conflict_changes_no_code_and_goes_first_in_line(hub) -> None:
    hub.add(mergeable=False, merge_commit_sha=None)
    for _ in range(2):  # the next tick must not repeat the comment
        outcome = ager(hub).run(7)
        assert (outcome.status, outcome.files) == (re_age.CONFLICTS, ("db.rs",))
    assert hub.labels(7) == {"factory", "factory:review", "ralph-priority:critical"}
    assert len(hub.comments[7]) == 1 and "`db.rs`" in hub.comments[7][0]["body"]
    assert list(hub.pulls) == [7] and hub.pulls[7]["state"] == "open" and hub.refs == {}


@pytest.mark.parametrize(
    "crash_on", ["POST git/commits", "POST git/refs", "POST pulls$", "PUT issues/8/labels",
                 "POST issues/7/comments", "PATCH pulls/7"],
)  # fmt: skip
def test_a_rerun_finishes_after_a_crash_without_a_duplicate(hub, crash_on) -> None:
    hub.add()
    hub.crash_on = crash_on
    first = ager(hub).run(7)
    assert first.status == re_age.ERROR and hub.pulls[7]["state"] == "open"
    assert ager(hub).run(7).status == re_age.RE_AGED
    assert sorted(hub.pulls) == [7, 8] and len(hub.refs) == 1
    assert hub.pulls[7]["state"] == "closed" and len(hub.comments[7]) == 1
    assert "factory:review" in hub.labels(8)


def test_repeated_re_aging_keeps_the_first_date_and_counts(hub) -> None:
    hub.add()
    ager(hub).run(7)
    hub.pulls[8]["created_at"] = "2026-12-05T10:00:00Z"
    outcome = ager(hub).run(8)
    assert (outcome.replacement, outcome.count) == (9, 2)
    body = hub.pulls[9]["body"]
    assert "First opened 2026-12-01; re-aged 2 times" in body
    assert body.count("## Re-aged") == 1 and body.count("Closes #5.") == 1


def test_a_trial_merge_from_an_older_main_is_never_used(hub) -> None:
    hub.add()
    hub.commits["merge-7"]["parents"][0]["sha"] = "0" * 40
    waits: list[float] = []
    outcome = ager(hub, sleep=waits.append).run(7)
    assert outcome.status == re_age.ERROR and "try again" in outcome.text
    assert waits == list(re_age.REBUILD_WAITS) and hub.writes == []

    def rebuilt(_: float) -> None:
        hub.commits["merge-7"]["parents"][0]["sha"] = MAIN

    assert ager(hub, sleep=rebuilt).run(7).status == re_age.RE_AGED


def test_a_change_main_already_has_is_left_for_a_person(hub) -> None:
    hub.add()
    hub.commits["merge-7"]["tree"]["sha"] = "tree-main"
    assert "main already contains" in ager(hub).run(7).text
    assert hub.writes == []


def test_a_push_during_the_re_age_wins(hub) -> None:
    hub.add()

    class Pushed(Leases):
        def acquire(self, number):
            hub.pulls[7]["head"]["sha"] = "c" * 40
            return "token"

    leases = Pushed()
    assert "changed while" in ager(hub, leases).run(7).text
    assert hub.writes == [] and leases.released == [7]


def test_unreadable_findings_stop_the_re_age_before_any_write(hub) -> None:
    hub.add()

    def api(path, method="GET", body=None):
        if path == "graphql":
            raise HubError("bad gateway")
        return hub(path, method, body)

    assert ager(api).run(7).status == re_age.ERROR
    assert hub.writes == []


@pytest.mark.parametrize("change", [{}, {"mergeable": False}])
def test_a_dry_run_writes_nothing(hub, change) -> None:
    hub.add(**change)
    assert ager(hub).run(7, dry_run=True).status in (re_age.WOULD, re_age.CONFLICTS)
    assert hub.writes == []


def test_a_branch_link_becomes_a_written_link(hub) -> None:
    hub.add(body="No issue here", head={"sha": HEAD, "ref": "factory/12-77-fix",
                                        "repo": {"full_name": REPO}})  # fmt: skip
    ager(hub).run(7)
    assert "Part of #77." in hub.pulls[8]["body"]


def test_the_scheduled_run_takes_the_oldest_first_and_stops_at_its_limit(
    hub, tmp_path, monkeypatch, capsys
) -> None:
    for number, digit in ((7, "a"), (8, "b"), (9, "c")):
        hub.add(number, head={"sha": digit * 40, "ref": f"fix/{number}",
                              "repo": {"full_name": REPO}})  # fmt: skip
    rows = [
        {"pr": 7, "status": "stale-preserved", "age_seconds": 10},
        {"pr": 8, "status": "not-stale", "age_seconds": 99},
        {"pr": 9, "status": "stale-preserved", "age_seconds": 20},
    ]
    report = tmp_path / "stale.json"
    report.write_text(json.dumps({"results": rows}))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(re_age, "gh_api", hub)
    monkeypatch.setattr(re_age, "leases_for", lambda *_: Leases())
    assert re_age.main(["--report", str(report), "--holder", "t", "--max", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["pr"] == 9
    assert hub.pulls[7]["state"] == "open" and hub.pulls[9]["state"] == "closed"


def test_the_dispatcher_re_ages_only_with_a_token_that_starts_checks() -> None:
    path = ROOT / ".github/workflows/fixed-model-factory-dispatch.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])]
    names = [step.get("name") for step in steps]
    step = steps[names.index("Re-age stale pull requests")]
    assert step["env"]["GH_TOKEN"] == "${{ secrets.PR_REBASE_TOKEN }}"
    assert "main_health.outputs.state != 'red'" in step["if"]
    assert names.index("Review aged PRs with Jev without discarding code") < names.index(
        "Re-age stale pull requests"
    )
