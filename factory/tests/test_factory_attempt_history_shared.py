"""Retry history carries from one dispatch job to the next through one store row."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
NOW = 2_000_000_000
HEAD = "a" * 40
sys.path.insert(0, str(SCRIPTS))

core = importlib.import_module("factory_turso_core")
cursors = importlib.import_module("factory_turso_cursors")


def _load() -> ModuleType:
    name = "factory_history_shared_controller"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "factory-work-controller.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CONTROLLER = _load()


@pytest.fixture(autouse=True)
def _enable_recorded_retry_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1")

    def unavailable(_: object) -> object:
        raise RuntimeError("test has no authoritative live history")

    monkeypatch.setattr(CONTROLLER, "gh_json", unavailable)


def _stamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def _attempt(identity: int, epoch: int) -> dict[str, object]:
    prefix = CONTROLLER.MARKER_PREFIX
    return {
        "id": identity,
        "author_association": "OWNER",
        "updated_at": _stamp(epoch),
        "body": (
            f"Released.\n<!-- {prefix}-factory-claim-released-v3:pr-2264:worker:"
            f"{epoch}:review-agent-failed:sha={HEAD}:stage=factory:review:conflicted=0 -->"
        ),
    }


def _ordinary(identity: int) -> dict[str, object]:
    return {
        "id": identity,
        "author_association": "NONE",
        "body": "ordinary comment",
        "updated_at": _stamp(NOW - 50),
    }


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.sqlite"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    core.use_store(None)
    yield core.store()
    core.use_store(None)


class RecordedPages:
    def __init__(self, responses: list[list[list[dict[str, object]]]]) -> None:
        self.responses = responses
        self.pages: list[int] = []
        self.since: list[int] = []

    def __call__(self, repo: str, target: int | None, since: int, start: int, now: int) -> object:
        self.since.append(since)
        response = self.responses.pop(0)
        self.pages.append(len(response))
        return response


def _job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, now: int) -> list[object]:
    monkeypatch.setenv("FACTORY_ATTEMPT_HISTORY_CACHE", str(tmp_path / f"{name}.json"))
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: now)
    return CONTROLLER.load_no_diff_attempt_records(now)


def _full_history() -> list[list[dict[str, object]]]:
    pages = [[_ordinary(page * 100 + row + 1) for row in range(100)] for page in range(12)]
    pages[0][:2] = [_attempt(1, NOW - 10), _attempt(2, NOW - 9)]
    return pages


def test_the_next_job_reads_one_delta_page_instead_of_the_whole_window(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = RecordedPages([_full_history(), [[_attempt(3, NOW + 100)]]])
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", recorded)
    first = _job(monkeypatch, tmp_path, "job-1", NOW)
    second = _job(monkeypatch, tmp_path, "job-2", NOW + 200)
    assert recorded.pages == [12, 1]
    assert recorded.since[1] == (NOW - 1) - (NOW - 1) % 60
    assert len(first) == 2
    assert [attempt.epoch for attempt in second] == [NOW - 10, NOW - 9, NOW + 100]


def test_the_store_row_keeps_only_trusted_markers(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = {**_attempt(9, NOW - 5), "performed_via_github_app": {"slug": "worker-app"}}
    history = _full_history()
    history[1][0] = forged
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", RecordedPages([history]))
    _job(monkeypatch, tmp_path, "job-1", NOW)
    found = cursors.get(CONTROLLER.REPO, "attempt-history")
    assert found is not None
    cursor_at, detail = found
    assert cursor_at == NOW
    assert [row["id"] for row in detail["comments"]] == [1, 2]
    assert all(row["body"].startswith("<!--") for row in detail["comments"])
    assert len(json.dumps(detail)) < 1500


def test_an_edit_that_removes_a_marker_removes_the_attempt(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    withdrawn = {
        "id": 2,
        "author_association": "OWNER",
        "body": "withdrawn",
        "updated_at": _stamp(NOW + 50),
    }
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", RecordedPages([_full_history(), [[withdrawn]]]))
    _job(monkeypatch, tmp_path, "job-1", NOW)
    second = _job(monkeypatch, tmp_path, "job-2", NOW + 100)
    assert [attempt.epoch for attempt in second] == [NOW - 10]


def test_a_snapshot_older_than_six_hours_is_read_in_full(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = RecordedPages([_full_history(), _full_history()])
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", recorded)
    _job(monkeypatch, tmp_path, "job-1", NOW)
    _job(monkeypatch, tmp_path, "job-2", NOW + 6 * 3600 + 1)
    assert recorded.pages == [12, 12]


def test_a_store_failure_costs_only_a_full_read(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(cursors, "get", broken)
    monkeypatch.setattr(cursors, "advance", broken)
    recorded = RecordedPages([_full_history(), _full_history()])
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", recorded)
    _job(monkeypatch, tmp_path, "job-1", NOW)
    assert len(_job(monkeypatch, tmp_path, "job-2", NOW + 100)) == 2
    assert recorded.pages == [12, 12]


def test_a_cursor_never_moves_backwards(store: object) -> None:
    assert cursors.advance("acme/widgets", "x", 200, {"v": 2})
    assert not cursors.advance("acme/widgets", "x", 100, {"v": 1})
    assert cursors.get("acme/widgets", "x") == (200, {"v": 2})


def test_one_caller_claims_each_interval(store: object) -> None:
    assert cursors.claim_interval("acme/widgets", "sweep", 3600)
    assert not cursors.claim_interval("acme/widgets", "sweep", 3600)
    assert cursors.claim_interval("acme/widgets", "sweep", 0)


def test_an_app_authored_marker_stays_trusted_after_compaction(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted = {**_attempt(1, NOW - 10), "author_association": "CONTRIBUTOR",
              "performed_via_github_app": {"slug": "github-actions", "id": 15368, "owner": {}}}
    forged = {**_attempt(2, NOW - 9), "author_association": "CONTRIBUTOR",
              "performed_via_github_app": {"slug": "worker-app"}}
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "pages", RecordedPages([[[posted, forged]], [[]]]))
    _job(monkeypatch, tmp_path, "job-1", NOW)
    found = cursors.get(CONTROLLER.REPO, "attempt-history")
    assert found is not None
    assert found[1]["comments"][0]["performed_via_github_app"] == {"slug": "github-actions"}
    second = _job(monkeypatch, tmp_path, "job-2", NOW + 100)
    assert [attempt.epoch for attempt in second] == [NOW - 10]


def test_handout_reads_only_recorded_retry_comments(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory_github_webhook as webhook

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("retry history called GitHub")

    monkeypatch.setattr(CONTROLLER, "run_gh", forbidden)
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "PAGE", 1)
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)

    def deliver(
        delivery: str, comment: dict[str, object], action: str = "created",
        number: int = 2264, repo: str = CONTROLLER.REPO,
    ) -> None:
        payload = {"issue": {"number": number}, "action": action, "comment": comment}
        webhook.record(store, delivery, "issue_comment", payload, repo)

    _cover(NOW)
    deliver("first", _attempt(1, NOW - 10))
    deliver("second", _attempt(2, NOW - 8))
    deliver("foreign", _attempt(3, NOW - 7), repo="other/repo")
    deliver("forged", {**_attempt(4, NOW - 6), "performed_via_github_app": {"slug": "worker"}})
    other = _attempt(5, NOW - 5)
    other["body"] = str(other["body"]).replace("pr-2264:", "pr-2700:")
    deliver("other", other, number=2700)
    assert [row["id"] for row in CONTROLLER.recent_factory_comments(NOW, target_pr=2264)] == [1, 2, 4]
    targeted = CONTROLLER.load_no_diff_attempt_records(NOW, target_pr=2264)
    assert [a.epoch for a in targeted] == [NOW - 10, NOW - 8]
    assert [a.number for a in _job(monkeypatch, tmp_path, "first", NOW)] == [2264, 2264, 2700]

    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW + 90)
    _cover(NOW + 100)
    deliver("edit", {**_attempt(1, NOW + 80), "body": "withdrawn"}, "edited")
    deliver("delete", _attempt(2, NOW - 8), "deleted")
    assert [a.number for a in _job(monkeypatch, tmp_path, "second", NOW + 100)] == [2700]

    # A delayed creation must neither resurrect a marker nor hide a late new one.
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW + 200)
    _cover(NOW + 210)
    deliver("late", _attempt(1, NOW - 10))
    deliver("older", _attempt(2, NOW - 8))
    deliver("missed", _attempt(6, NOW - 3))
    assert [a.epoch for a in _job(monkeypatch, tmp_path, "third", NOW + 210)] == [NOW - 5, NOW - 3]


def test_invalid_recorded_store_does_not_fall_back_to_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    monkeypatch.setattr(CONTROLLER, "run_gh", lambda *_: pytest.fail("called GitHub"))
    with pytest.raises(RuntimeError, match="not configured"):
        CONTROLLER.recent_factory_comments(NOW)
    monkeypatch.setattr(CONTROLLER, "FACTORY_NO_DIFF_RETRY_RESET_SECONDS", 8 * 86400)
    with pytest.raises(RuntimeError, match="retention"):
        CONTROLLER.recent_factory_comments(NOW)


def test_recorded_history_never_caches_an_incomplete_page(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory_github_webhook as webhook

    recorded = CONTROLLER.factory_recorded_comments
    monkeypatch.setattr(recorded.libsql, "connect", lambda: store)
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    _cover(NOW)
    assert CONTROLLER.recent_factory_comments(NOW) == []
    payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(1, NOW)}
    webhook.record(store, "first", "issue_comment", payload, CONTROLLER.REPO)
    cache = tmp_path / "pass.json"
    monkeypatch.setenv("FACTORY_ATTEMPT_HISTORY_CACHE", str(cache))
    before = store.read

    def prune_after_selection(sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        rows = before(sql, params)
        if sql == recorded.QUERY:
            store.batch([("DELETE FROM factory_github_delivery WHERE delivery_id='first'", {})])
        return rows

    monkeypatch.setattr(store, "read", prune_after_selection)
    with pytest.raises(RuntimeError, match="expired during pagination"):
        CONTROLLER.recent_factory_comments(NOW, target_pr=2264)
    assert not cache.exists()


def _cover(now: int, *, start: int | None = None, repo: str = CONTROLLER.REPO) -> None:
    first = now - CONTROLLER.FACTORY_NO_DIFF_RETRY_RESET_SECONDS
    assert cursors.advance(repo.lower(), "issue-comment-coverage", now,
                           {"since": first if start is None else start})


@pytest.mark.parametrize("target", [None, 2264])
@pytest.mark.parametrize("gap", ["absent", "late", "stale", "foreign"])
def test_dispatch_rejects_unverified_history(store: object, target: int | None, gap: str) -> None:
    if gap == "late":
        _cover(NOW, start=NOW - 1)
    elif gap == "stale":
        _cover(NOW - 1)
    elif gap == "foreign":
        _cover(NOW, repo="other/repo")
    with pytest.raises(RuntimeError, match="coverage"):
        CONTROLLER.load_no_diff_attempt_records(NOW, target_pr=target)


@pytest.mark.parametrize("target", [None, 2264])
def test_dispatch_accepts_verified_quiet_window(store: object, target: int | None) -> None:
    _cover(NOW)
    assert CONTROLLER.load_no_diff_attempt_records(NOW, target_pr=target) == []


def test_dispatch_only_ranks_pr_with_covered_history(
    store: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    ranked = []

    def rank(issues: object, prs: object, records: object, **kwargs: object) -> SimpleNamespace:
        ranked.append(records)
        return SimpleNamespace(candidates=[])

    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    monkeypatch.setattr(CONTROLLER, "list_issues", lambda: [])
    monkeypatch.setattr(CONTROLLER, "list_prs", lambda: [])
    monkeypatch.setattr(CONTROLLER.factory_dispatch_holds, "stamp", lambda *_: [])
    monkeypatch.setattr(CONTROLLER, "ready_pool", rank)
    with pytest.raises(RuntimeError, match="coverage"):
        CONTROLLER.assign_from_pool("worker", target=("pr", 2264))
    assert ranked == []
    _cover(NOW)
    with pytest.raises(RuntimeError, match="No eligible work"):
        CONTROLLER.assign_from_pool("worker", target=("pr", 2264))
    assert ranked == [[]]


def test_delta_requires_full_window_coverage(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cover(NOW)
    assert _job(monkeypatch, tmp_path, "initial", NOW) == []
    _cover(NOW + 10, start=NOW - 100)
    with pytest.raises(RuntimeError, match="coverage"):
        _job(monkeypatch, tmp_path, "next", NOW + 10)


def test_tied_edits_cannot_restore_retry_marker(store: object, monkeypatch: pytest.MonkeyPatch) -> None:
    import factory_github_webhook as webhook

    _cover(NOW)
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "PAGE", 1)
    marker = _attempt(1, NOW - 10)
    for offset, body in [(2, "withdrawn"), (1, marker["body"])]:
        monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW - offset)
        payload = {"issue": {"number": 2264}, "action": "edited", "comment": {**marker, "body": body}}
        webhook.record(store, str(offset), "issue_comment", payload, CONTROLLER.REPO)
    with pytest.raises(RuntimeError, match="conflicting"):
        CONTROLLER.recent_factory_comments(NOW)


def test_mixed_case_delivery_scope(store: object, monkeypatch: pytest.MonkeyPatch) -> None:
    import factory_github_webhook as webhook

    _cover(NOW)
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    for identity, repo in enumerate([CONTROLLER.REPO.swapcase(), "other/repo"], 1):
        payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(identity, NOW)}
        webhook.record(store, str(identity), "issue_comment", payload, repo)
    assert CONTROLLER.recent_factory_comments(NOW, target_pr=2264) == [_attempt(1, NOW)]


@pytest.mark.parametrize("target", [2264, None])
def test_delta_uses_indexed_receipts_and_comment_lookup(store: object, target: int | None) -> None:
    rows = store.read("EXPLAIN QUERY PLAN " + CONTROLLER.factory_recorded_comments.QUERY,
                      {"repo": CONTROLLER.REPO, "target": target, "since": NOW})
    plan = [row["detail"] for row in rows]
    assert any("SEARCH" in step and "received_at>?" in step for step in plan), plan
    assert any("SEARCH" in step and "<expr>=?" in step for step in plan), plan


def test_body_page_looks_up_delivery_keys(store: object) -> None:
    rows = store.read("EXPLAIN QUERY PLAN " + CONTROLLER.factory_recorded_comments.BODIES,
                      {"repo": CONTROLLER.REPO, "ids": '["one"]'})
    assert any("delivery_id=?" in row["detail"] for row in rows), rows


def test_first_verified_job_discards_pre_coverage_snapshot(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory_github_webhook as webhook

    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW - 600)
    payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(1, NOW - 600)}
    webhook.record(store, "before", "issue_comment", payload, CONTROLLER.REPO)
    cursors.advance(CONTROLLER.REPO, "attempt-history", NOW - 50, {
        "created_at": NOW - 50, "reset_seconds": CONTROLLER.FACTORY_NO_DIFF_RETRY_RESET_SECONDS,
        "comments": [],
    })
    _cover(NOW)
    assert [a.number for a in _job(monkeypatch, tmp_path, "verified", NOW)] == [2264]


@pytest.mark.parametrize("trusted", [False, True])
def test_roster_ignores_tied_prose_edits(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted: bool
) -> None:
    import factory_github_webhook as webhook

    _cover(NOW)
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    monkeypatch.setattr(CONTROLLER.factory_recorded_comments, "PAGE", 1)
    payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(1, NOW - 10)}
    webhook.record(store, "marker", "issue_comment", payload, CONTROLLER.REPO)
    comment = _attempt(2, NOW - 5) if trusted else _ordinary(2)
    for text in ("first", "second"):
        edit = {**comment, "body": f"{text}\n{comment['body']}"}
        payload = {"issue": {"number": 2700}, "action": "edited", "comment": edit}
        webhook.record(store, text, "issue_comment", payload, CONTROLLER.REPO)
    expected = [NOW - 10, NOW - 5] if trusted else [NOW - 10]
    assert [a.epoch for a in _job(monkeypatch, tmp_path, "roster", NOW)] == expected


def test_receiver_prune_before_selection_invalidates_covered_window(
    store: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory_github_webhook as webhook

    recorded = CONTROLLER.factory_recorded_comments
    monkeypatch.setattr(recorded.libsql, "connect", lambda: store)
    monkeypatch.setattr(CONTROLLER, "FACTORY_NO_DIFF_RETRY_RESET_SECONDS", webhook.RETENTION_SECONDS)
    _cover(NOW)
    epoch = NOW - webhook.RETENTION_SECONDS + 1
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: epoch)
    payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(1, epoch)}
    webhook.record(store, "marker", "issue_comment", payload, CONTROLLER.REPO.swapcase())
    assert [a.epoch for a in CONTROLLER.load_no_diff_attempt_records(NOW)] == [epoch]
    read = store.read

    def prune_before_selection(sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        if sql == recorded.QUERY:
            monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW + 2)
            webhook.record(store, "other", "issues", {"issue": {"number": 7}}, "other/repo")
        return read(sql, params)

    monkeypatch.setattr(store, "read", prune_before_selection)
    with pytest.raises(RuntimeError, match="retention"):
        CONTROLLER.load_no_diff_attempt_records(NOW)
