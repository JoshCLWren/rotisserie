"""Duplicate PRs are parked with context; the factory never closes them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import factory_duplicate_context as duplicate_context
import factory_review_policy as policy
import factory_self_heal as heal
import factory_self_heal_duplicates as dups
import factory_self_heal_rules as rules
import factory_state_labels as state
import pytest
from tests.test_factory_item_loop import heal_budget

from tests import turso_support as support
from tests.shell_split_support import entry_plus_modules, primitives_text

ISSUE = 5695
OLD, NEW = 5768, 5775
SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def pull(number: int, updated: str, *labels: str) -> dict[str, Any]:
    names = ["factory", "factory:unowned", "factory:review", *labels]
    return {
        "number": number,
        "title": f"Fix #{ISSUE}",
        "body": f"Closes #{ISSUE}",
        "state": "open",
        "base": {"sha": "f" * 40, "ref": "main"},
        "created_at": "2026-11-19T00:00:00Z",
        "updated_at": updated,
        "head": {"sha": str(number % 10) * 40, "ref": f"factory/7-{ISSUE}-try-{number}"},
        "labels": [{"name": name} for name in names],
    }


class Hub:
    def __init__(self, repo: str, *, green: set[int] = frozenset(),
                 threads: dict[int, int] | None = None) -> None:
        self.repo = repo
        self.green = green
        self.threads = threads or {}
        self.writes: list[tuple[str, Any]] = []
        self.posted: dict[int, list[dict[str, Any]]] = {}
        self.rows: dict[int, dict[str, Any]] = {}
        self.files = {OLD: ["app/reader.py"], NEW: ["app/reader.py"]}

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if payload is None and path.startswith("issues/"):
            return {"body": "## Acceptance\n- Read the issue."}
        if path.startswith("compare/"):
            sha = path.split("...")[1].split("?")[0]
            number = next(n for n, row in self.rows.items() if row["head"]["sha"] == sha)
            return {"merge_base_commit": {"sha": "f" * 40}, "files": [
                {"filename": name, "sha": "a" * 40, "status": "modified",
                 "patch": "@@ -1 +1 @@\n-return old\n+return new", "additions": 1, "deletions": 1}
                for name in self.files.get(number, ["app/reader.py"])
            ]}
        if path.startswith("pulls/") and path.count("/") == 1:
            return self.rows[int(path.split("/")[1])]
        if path.startswith("commits/"):
            sha = path.split("/")[1]
            number = next((n for n in (OLD, NEW) if str(n % 10) * 40 == sha), 0)
            conclusion = "success" if number in self.green else "failure"
            return {"check_runs": [{"status": "completed", "conclusion": conclusion}]}
        if path.endswith("/files?per_page=100"):
            return [{"filename": name} for name in self.files.get(int(path.split("/")[1]), [])]
        self.writes.append((path, payload))
        if path.endswith("/comments") and isinstance(payload, dict):
            row = {"body": payload["body"], "user": {"login": policy.TRUSTED_COMMENT_LOGIN}}
            self.posted.setdefault(int(path.split("/")[1]), []).append(row)
        return {}

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.posted.get(number, []))

    def graphql(self, query: str, **variables: object) -> dict[str, Any]:
        open_count = self.threads.get(int(variables["pr"]), 0)  # type: ignore[arg-type]
        nodes = [{"isResolved": False, "comments": {"nodes": [{"author": {"login": "r"}}]}}]
        threads = {"nodes": nodes * open_count}
        return {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}


def sweep(repo: str, hub: Hub, *rows: dict[str, Any]) -> list[dict[str, Any]]:
    hub.rows = {row["number"]: row for row in rows}
    return dups.resolve_duplicates(hub, heal.LedgerStore(repo), list(rows), heal_budget())


def parked(found: list[dict[str, Any]]) -> list[int]:
    return [row["pr"] for row in found if row.get("kind") == rules.DUPLICATE_PARKED]


def pull_writes(hub: Hub) -> list[str]:
    """Any write to a pull request; the duplicate pass must make none."""
    return [path for path, _payload in hub.writes if path.startswith("pulls/")]


def test_the_groups_name_every_open_pr_per_issue() -> None:
    rows = [{**pull(OLD, "a"), "headRefName": pull(OLD, "a")["head"]["ref"]},
            {**pull(NEW, "b"), "headRefName": pull(NEW, "b")["head"]["ref"]}]
    assert state.duplicate_groups(rows) == {ISSUE: [OLD, NEW]}
    hub = Hub("acme/widgets")
    hub.rows = {row["number"]: row for row in rows}
    assert state.duplicates(rows, hub.api) == {OLD: True, NEW: False}


def test_the_most_recently_updated_pr_wins(env) -> None:
    """No lease: a head push or activity on the newer PR makes it the live attempt."""
    _, repo = env
    hub = Hub(repo, green={OLD})
    found = sweep(repo, hub, pull(OLD, "2026-11-20"), pull(NEW, "2026-11-21"))
    assert parked(found) == [OLD]
    assert found[0]["kept"] == NEW and found[0]["files"] == []
    assert pull_writes(hub) == []


def test_an_actively_leased_pr_wins_over_a_newer_one(env) -> None:
    """The worker already advancing the old PR keeps it; the fresh duplicate is parked."""
    _, repo = env
    hub = Hub(repo)
    found = sweep(repo, hub, pull(OLD, "2026-11-20", "factory:7"), pull(NEW, "2026-11-21"))
    assert parked(found) == [NEW]
    assert pull_writes(hub) == []


def test_on_a_tie_the_higher_pr_number_wins(env) -> None:
    _, repo = env
    tie = Hub(repo)
    found = sweep(repo, tie, pull(OLD, "2026-11-21"), pull(NEW, "2026-11-21"))
    assert parked(found) == [OLD]
    assert pull_writes(tie) == []


def test_the_comment_and_the_kept_pr_name_the_extra_files(env) -> None:
    _, repo = env
    hub = Hub(repo, green={NEW})
    sweep(repo, hub, pull(OLD, "2026-11-20"), pull(NEW, "2026-11-21"))
    bodies = {path: str(p["body"]) for path, p in hub.writes if path.endswith("/comments")}
    parked_comment = bodies[f"issues/{OLD}/comments"]
    assert rules.parse_marker(parked_comment)["kind"] == rules.DUPLICATE_PARKED  # type: ignore[index]
    assert f"#{NEW} is the live attempt for issue #{ISSUE}" in parked_comment
    assert "superseded duplicate" in parked_comment and "`app/reader.py`" not in parked_comment
    assert "not closed" in parked_comment and "does not: none" in parked_comment
    issue_note = bodies[f"issues/{ISSUE}/comments"]
    assert duplicate_context.issue_marker(ISSUE, NEW, OLD) in issue_note
    assert "superseded duplicate" in issue_note
    kept = bodies[f"issues/{NEW}/comments"]
    line = duplicate_context.context(
        [{"body": kept, "user": {"login": policy.TRUSTED_COMMENT_LOGIN}}], NEW
    )
    assert line.startswith("Context: #5768 was parked as a superseded duplicate")
    assert duplicate_context.context([{"body": kept, "user": {"login": "someone"}}], NEW) == ""
    assert not any("git/refs" in path for path, _ in hub.writes)
    assert pull_writes(hub) == []
    writes = [path for path, _ in hub.writes]
    assert writes.index(f"issues/{OLD}/comments") < writes.index(f"issues/{OLD}/labels")


def test_a_handled_duplicate_is_not_parked_again(env) -> None:
    _, repo = env
    sweep(repo, Hub(repo, green={NEW}), pull(OLD, "2026-11-20"), pull(NEW, "2026-11-21"))
    again = Hub(repo, green={NEW})
    found = sweep(repo, again, pull(OLD, "2026-11-20"), pull(NEW, "2026-11-21"))
    assert parked(found) == [] and pull_writes(again) == []


def test_a_leased_pr_keeps_the_group_and_only_the_unheld_duplicate_is_parked(env) -> None:
    _, repo = env
    hub = Hub(repo)
    found = sweep(repo, hub, pull(OLD, "2026-11-20", "factory:7"), pull(NEW, "2026-11-21"))
    assert parked(found) == [NEW]
    assert pull_writes(hub) == []


@pytest.mark.parametrize("label", ["agent:codex", "factory:7", "factory:local"])
def test_a_held_pr_is_never_parked(env, label: str) -> None:
    _, repo = env
    hub = Hub(repo)
    found = sweep(repo, hub, pull(OLD, "2026-11-20", label), pull(NEW, "2026-11-21"))
    assert OLD not in parked(found)
    if label.startswith("agent:"):
        assert found[0]["status"] == "waiting for release"


def test_the_repair_mission_reads_the_duplicate_context() -> None:
    primitives = primitives_text(SCRIPTS / "free-model-factory-worker-primitives.sh")
    assert 'factory_duplicate_context.py" "$number" --repo' in primitives
    worker = entry_plus_modules(SCRIPTS / "free-model-factory-worker.sh", "free-model-factory-worker")
    staging = worker.split("stage_trusted_review_controller() {", 1)[1].split("\n}\n", 1)[0]
    assert ".github/scripts/factory_duplicate_context.py " in staging


def test_a_part_of_slice_or_checkpoint_pr_with_different_changes_is_not_parked(env) -> None:
    _, repo = env
    slice_pr = {**pull(NEW, "2026-11-21"), "body": f"Part of #{ISSUE}.", "title": "Slice"}
    checkpoint = {**pull(NEW, "2026-11-21"),
                  "head": {"sha": "5" * 40, "ref": f"factory/work-checkpoints/issue-{ISSUE}/x"}}
    for other in (slice_pr, checkpoint):
        hub = Hub(repo, green={OLD})
        hub.files[NEW] = ["app/another_operation.py"]
        assert sweep(repo, hub, pull(OLD, "2026-11-20"), other) == []
        assert pull_writes(hub) == []


def test_held_groups_never_starve_a_later_group(env) -> None:
    _, repo = env
    rows = []
    for offset, issue in enumerate((101, 102, 103)):
        labels = ("agent:codex",) if issue != 103 else ()
        for n in (1, 2):
            number = issue * 10 + n
            rows.append({**pull(number, f"2026-11-2{n}", *labels), "body": f"Closes #{issue}",
                         "head": {"sha": f"{offset}{n}" * 20, "ref": f"factory/7-{issue}-t{n}"}})
    hub = Hub(repo)
    found = sweep(repo, hub, *rows)
    assert [row.get("status") for row in found[:2]] == ["waiting for release"] * 2
    assert parked(found) == [1031]
    assert pull_writes(hub) == []


def test_extra_implementation_is_not_superseded(env) -> None:
    _, repo = env
    hub = Hub(repo)
    hub.files[OLD].append("app/extra.py")
    assert sweep(repo, hub, pull(OLD, "2026-11-20"), pull(NEW, "2026-11-21")) == []
    assert not hub.writes
