"""A gap is re-requested once, and recorded state is compared with GitHub."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import factory_github_catchup as catchup
import factory_github_webhook as webhook
import factory_libsql as libsql


def included_page(page: list[dict[str, object]], cursor: str | None = None) -> str:
    link = (
        f'Link: <https://api.github.com/repositories/1/hooks/9/deliveries'
        f'?per_page=100&status=failure&cursor={cursor}>; rel="next"\n'
        if cursor
        else ""
    )
    return f"HTTP/2.0 200 OK\n{link}\n{json.dumps(page)}"


def test_only_messages_that_never_arrived_are_requested_again() -> None:
    first = [
        {"id": 1, "guid": "arrived", "status_code": 204},
        {"id": 2, "guid": "retried", "status_code": 502},
    ]
    second = [
        {"id": 5, "guid": "retried", "status_code": 204},
        {"id": 3, "guid": "lost", "status_code": 502},
        {"id": 3861663765883781123, "guid": "lost", "status_code": 0},
    ]
    calls: list[list[str]] = []

    def api(args: list[str]) -> str:
        calls.append(args)
        if args[0] == "--include":
            if "cursor=v1_next" in args[1]:
                return included_page(second)
            return included_page(first, "v1_next")
        return ""

    assert catchup.catch_up("o/r", 9, api) == 1
    assert calls[0] == [
        "--include",
        "repos/o/r/hooks/9/deliveries?per_page=100&status=failure",
    ]
    assert calls[1] == [
        "--include",
        "repos/o/r/hooks/9/deliveries?per_page=100&status=failure&cursor=v1_next",
    ]
    assert calls[2:] == [
        ["--method", "POST", "repos/o/r/hooks/9/deliveries/3861663765883781123/attempts"]
    ]


def test_bounded_pages_persist_cursor_and_resume_without_loss(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    pages = [
        included_page([{"id": 40, "guid": "g4", "status_code": 502}], "v1_p2"),
        included_page([{"id": 30, "guid": "g3", "status_code": 502}], "v1_p3"),
        included_page([{"id": 20, "guid": "g2", "status_code": 502}], "v1_p4"),
        included_page([{"id": 10, "guid": "g1", "status_code": 502}]),
    ]
    scanned: list[str] = []
    posted: list[str] = []

    def api(args: list[str]) -> str:
        if args[0] == "--include":
            scanned.append(args[1])
            return pages[len(scanned) - 1]
        posted.append(args[-1])
        return ""

    assert catchup.catch_up("o/r", 9, api, store=store, max_pages=2) == 0
    assert len(scanned) == 2
    saved = catchup._load_cursor(store, "o/r", "github-hook-catchup:9")
    assert saved["cursor"] == "v1_p3"
    assert set(saved["seen"]) == {"g3", "g4"}
    assert posted == []

    assert catchup.catch_up("o/r", 9, api, store=store, max_pages=2, max_replays=1) == 1
    assert len(scanned) == 4
    assert "cursor=v1_p3" in scanned[2]
    assert posted == ["repos/o/r/hooks/9/deliveries/10/attempts"]
    saved = catchup._load_cursor(store, "o/r", "github-hook-catchup:9")
    assert [pair[0] for pair in saved["pending"]] == [20, 30, 40]

    assert catchup.catch_up("o/r", 9, api, store=store, max_pages=2, max_replays=2) == 2
    assert len(scanned) == 4  # pending replay resumed without rescanning
    assert posted == [
        "repos/o/r/hooks/9/deliveries/10/attempts",
        "repos/o/r/hooks/9/deliveries/20/attempts",
        "repos/o/r/hooks/9/deliveries/30/attempts",
    ]
    assert catchup.catch_up("o/r", 9, api, store=store) == 1
    assert posted[-1] == "repos/o/r/hooks/9/deliveries/40/attempts"


def test_interrupted_scan_resumes_same_page_after_save_failure(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    pages = [
        included_page([{"id": 20, "guid": "g2", "status_code": 502}], "v1_p2"),
        included_page([{"id": 10, "guid": "g1", "status_code": 502}]),
    ]
    scanned: list[str] = []
    posted: list[str] = []

    def interrupted(args: list[str]) -> str:
        if args[0] == "--include":
            if len(scanned) == 1:
                raise RuntimeError("network interrupted before second page")
            scanned.append(args[1])
            return pages[0]
        posted.append(args[-1])
        return ""

    with pytest.raises(RuntimeError):
        catchup.catch_up("o/r", 9, interrupted, store=store, max_pages=2)
    saved = catchup._load_cursor(store, "o/r", "github-hook-catchup:9")
    assert saved["cursor"] == "v1_p2"
    assert saved["seen"] == {"g2": [20, False]}

    def resumed(args: list[str]) -> str:
        if args[0] == "--include":
            scanned.append(args[1])
            return pages[1]
        posted.append(args[-1])
        return ""

    assert catchup.catch_up("o/r", 9, resumed, store=store, max_pages=2) == 2
    assert scanned[-1].endswith("cursor=v1_p2")
    assert posted == [
        "repos/o/r/hooks/9/deliveries/10/attempts",
        "repos/o/r/hooks/9/deliveries/20/attempts",
    ]


def test_pruned_delivery_is_dropped_and_later_ones_still_replayed(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    page = included_page(
        [
            {"id": 10, "guid": "gone", "status_code": 502},
            {"id": 20, "guid": "new", "status_code": 502},
        ]
    )
    posted: list[str] = []

    def api(args: list[str]) -> str:
        if args[0] == "--include":
            return page
        posted.append(args[-1])
        if "/10/" in args[-1]:
            raise subprocess.CalledProcessError(
                1, ["gh", "api"], stderr="gh: Not Found (HTTP 404)"
            )
        return ""

    assert catchup.catch_up("o/r", 9, api, store=store, max_replays=1) == 1
    assert posted == [
        "repos/o/r/hooks/9/deliveries/10/attempts",
        "repos/o/r/hooks/9/deliveries/20/attempts",
    ]
    saved = catchup._load_cursor(store, "o/r", "github-hook-catchup:9")
    assert saved["pending"] == []
    assert saved["replayed"] == {"gone": 10, "new": 20}


def test_locally_delivered_guid_is_not_requested_again(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    webhook.record(
        store, "g1", "issues", {"issue": {"number": 1, "state": "open", "labels": []}}, "o/r"
    )
    posted: list[str] = []

    def api(args: list[str]) -> str:
        if args[0] == "--include":
            return included_page(
                [
                    {"id": 20, "guid": "g2", "status_code": 502},
                    {"id": 10, "guid": "g1", "status_code": 502},
                ]
            )
        posted.append(args[-1])
        return ""

    assert catchup.catch_up("o/r", 9, api, store=store) == 1
    assert posted == ["repos/o/r/hooks/9/deliveries/20/attempts"]


def test_compare_uses_the_newest_state_even_when_an_old_delivery_is_last(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    for delivery, updated, label in (("new", "2026-01-02", "b"), ("old", "2026-01-01", "a")):
        item = {"number": 7, "state": "open", "updated_at": updated, "labels": [{"name": label}]}
        webhook.record(store, delivery, "issues", {"issue": item}, "o/r")

    def live(label: str) -> catchup.Api:
        return lambda args: json.dumps({"number": 7, "state": "open", "labels": [label]})

    assert catchup.differences(store, "o/r", live("b")) == []
    assert len(catchup.differences(store, "o/r", live("a"))) == 1
    assert catchup.differences(store, "o/r", lambda args: "") == [
        "#7: recorded open, closed on GitHub"
    ]


@pytest.mark.parametrize("partial", [False, True])
def test_compare_reports_live_items_missing_from_recorded_inventory(
    tmp_path: Path, partial: bool
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    items = [
        {"number": 9, "state": "open", "labels": []},
        {"number": 7, "state": "open", "labels": ["a"]},
    ]

    def live(args: list[str]) -> str:
        return "\n".join(map(json.dumps, items))

    if partial:
        item = {"number": 7, "state": "open", "updated_at": "2026-01-02", "labels": [{"name": "a"}]}
        webhook.record(store, "first", "issues", {"issue": item}, "o/r")
    expected = ["#9: open on GitHub, no recorded state"]
    if not partial:
        expected.insert(0, "#7: open on GitHub, no recorded state")
    assert catchup.differences(store, "o/r", live) == expected


def test_recorded_state_is_read_in_pages(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    total = catchup.PAGE * 2 + 1
    for number in range(total):
        item = {"number": number, "state": "open", "labels": []}
        webhook.record(store, f"d{number:04}", "issues", {"issue": item}, "o/r")
    assert len(catchup.recorded(store, "o/r")) == total


def test_catch_up_after_gap_then_compare_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    monkeypatch.setattr(catchup.time, "time_ns", lambda: 1_767_225_600_000_000_000)
    old = {"state": "open", "updated_at": "2025-12-31T23:59:59Z", "labels": []}
    for number in (1, 2):
        webhook.record(store, str(number), "issues", {"issue": old | {"number": number}}, "o/r")

    # While offline, #1 closed, #2 changed labels and a PR opened.
    items = [
        {"state": "open", "number": 2, "labels": ["b", "a"]},
        {"state": "open", "number": 3, "labels": []},
    ]
    calls = []

    def api(args: list[str]) -> str:
        calls.append(args)
        return "\n".join(map(json.dumps, items))

    assert len(catchup.differences(store, "o/r", api)) == 3
    assert catchup.refresh(store, "o/r", api) == 2
    webhook.record(store, "late", "issues", {"issue": old | {"number": 1}}, "o/r")
    assert catchup.differences(store, "o/r", api) == []
    assert len(calls) == 3
    assert all(
        call[:2] == ["--paginate", "repos/o/r/issues?state=open&per_page=100"] for call in calls
    )
    assert catchup.recorded(store, "other/repo") == {}

    items.pop()
    assert catchup.differences(store, "o/r", api) == ["#3: recorded open, closed on GitHub"]
    closed = dict(old, number=3, state="closed", updated_at="2026-01-01T00:00:01Z")
    webhook.record(store, "close", "pull_request", {"pull_request": closed}, "o/r")
    assert catchup.differences(store, "o/r", api) == []


def test_incomplete_scan_does_not_replace_snapshot(tmp_path: Path) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    item = json.dumps({"number": 1, "state": "open", "labels": []})
    catchup.refresh(store, "o/r", lambda args: item)
    with pytest.raises(json.JSONDecodeError):
        catchup.refresh(store, "o/r", lambda args: item + "\n{")
    assert catchup.differences(store, "o/r", lambda args: item) == []
    assert catchup.refresh(store, "o/r", lambda args: "") == 0
    assert catchup.differences(store, "o/r", lambda args: "") == []


def test_compare_before_upgrade_and_catch_up_without_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    store.batch(
        [
            ("DROP TABLE factory_github_snapshot", {}),
            ("DELETE FROM _schema_version WHERE version > 12", {}),
        ]
    )
    monkeypatch.setattr(libsql, "connect", lambda: store)
    item = json.dumps({"number": 4, "state": "open", "labels": []})

    def run(command: list[str], **kwargs: object) -> object:
        assert command[:3] == ["gh", "api", "--paginate"]
        return catchup.subprocess.CompletedProcess(command, 0, stdout=item)

    monkeypatch.setattr(catchup.subprocess, "run", run)
    argv = ["catchup", "compare", "--repo", "o/r"]
    monkeypatch.setattr(sys, "argv", argv)
    assert catchup.main() == 1
    assert store.read("SELECT max(version) AS v FROM _schema_version") == [{"v": 12}]
    argv[1] = "catch-up"
    assert catchup.main() == 0
    argv[1] = "compare"
    assert catchup.main() == 0
    assert capsys.readouterr().out.endswith("no differences\n")


def test_pre_scan_delivery_in_same_second_cannot_resurrect_closed_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    now = 1_767_225_600_100_000_000
    monkeypatch.setattr(webhook.time, "time", lambda: now / 1_000_000_000)
    monkeypatch.setattr(catchup.time, "time_ns", lambda: now)
    item = {"number": 1, "state": "open", "updated_at": "2026-01-01T00:00:00Z", "labels": []}
    webhook.record(store, "before", "issues", {"issue": item}, "o/r")
    now += 800_000_000
    assert catchup.refresh(store, "o/r", lambda args: "") == 0
    for _ in range(2):
        assert catchup.differences(store, "o/r", lambda args: "") == []

    now += 50_000_000
    webhook.record(store, "after", "issues", {"issue": item}, "o/r")
    assert catchup.differences(store, "o/r", lambda args: "") == [
        "#1: ambiguous recorded state; run catch-up again"
    ]


def test_later_page_supersedes_older_delivery_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    monkeypatch.setattr(catchup.time, "time_ns", lambda: 1_767_225_600_000_000_000)
    monkeypatch.setattr(webhook.time, "time", lambda: 1_767_225_603)
    item = {"number": 2, "state": "open", "updated_at": "2026-01-01T00:00:01Z", "labels": []}
    page = json.dumps(dict(item, updated_at="2026-01-01T00:00:02Z", labels=["new"]))

    def scan(args: list[str]) -> str:
        webhook.record(store, "during", "issues", {"issue": item}, "o/r")
        return page

    catchup.refresh(store, "o/r", scan)
    assert catchup.differences(store, "o/r", lambda args: page) == []
    closed = dict(item, state="closed", updated_at="2026-01-01T00:00:04Z")
    webhook.record(store, "later", "issues", {"issue": closed}, "o/r")
    assert catchup.differences(store, "o/r", lambda args: "") == []


def test_same_second_closure_requires_another_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    now = 1_767_225_600_100_000_000
    monkeypatch.setattr(catchup.time, "time_ns", lambda: now)
    monkeypatch.setattr(webhook.time, "time", lambda: now / 1_000_000_000)
    item = {"number": 1, "state": "open", "updated_at": "2026-01-01T00:00:00Z", "labels": []}
    catchup.refresh(store, "o/r", lambda args: json.dumps(item))
    now += 800_000_000
    webhook.record(store, "close", "issues", {"issue": dict(item, state="closed")}, "o/r")
    for _ in range(2):
        assert catchup.differences(store, "o/r", lambda args: "") == [
            "#1: ambiguous recorded state; run catch-up again"
        ]


@pytest.mark.parametrize("during_scan", [True, False])
def test_delayed_open_cannot_restore_item_missing_from_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_scan: bool
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    now = 1_767_225_600
    monkeypatch.setattr(catchup.time, "time_ns", lambda: now * 1_000_000_000)
    monkeypatch.setattr(webhook.time, "time", lambda: now)
    item = {"number": 1, "state": "open", "updated_at": "2026-01-01T00:00:01Z", "labels": []}

    def scan(args: list[str]) -> str:
        nonlocal now
        now += 3  # The closure at :02 was never delivered.
        if during_scan:
            webhook.record(store, "late", "issues", {"issue": item}, "o/r")
        return ""

    catchup.refresh(store, "o/r", scan)
    if not during_scan:
        webhook.record(store, "late", "issues", {"issue": item}, "o/r")
    for _ in range(2):
        assert catchup.differences(store, "o/r", lambda args: "") == [
            "#1: ambiguous recorded state; run catch-up again"
        ]


@pytest.mark.parametrize(
    ("baseline_open", "arrival", "live_open"),
    [
        (True, "during", False),  # A closure after page one and before the last page.
        (False, "during", True),  # A reopen after the listing passed the item.
        (False, "after", False),  # A stale open delivered after a missed closure.
        (False, "after", True),  # A genuine open with indistinguishable timestamps.
    ],
)
def test_conflicting_scan_and_delivery_defer_until_next_catchup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    baseline_open: bool,
    arrival: str,
    live_open: bool,
) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    now = 1_767_225_600_100_000_000
    monkeypatch.setattr(catchup.time, "time_ns", lambda: now)
    monkeypatch.setattr(webhook.time, "time", lambda: now / 1_000_000_000)
    item = {"number": 1, "state": "open", "updated_at": "2026-01-01T00:00:00Z", "labels": []}

    def deliver() -> None:
        payload = dict(item, state="closed" if baseline_open else "open")
        webhook.record(store, "event", "issues", {"issue": payload}, "o/r")

    def pages(args: list[str]) -> str:
        nonlocal now
        first_page = json.dumps(item) if baseline_open else ""
        now += 700_000_000
        if arrival == "during":
            deliver()
            now += 2_000_000_000
        return first_page

    catchup.refresh(store, "o/r", pages)
    if arrival == "after":
        now += 150_000_000
        deliver()

    def live(args: list[str]) -> str:
        return json.dumps(item) if live_open else ""

    for _ in range(2):
        assert catchup.differences(store, "o/r", live) == [
            "#1: ambiguous recorded state; run catch-up again"
        ]
    now += 2_000_000_000
    catchup.refresh(store, "o/r", live)
    assert catchup.differences(store, "o/r", live) == []


@pytest.mark.parametrize("closed_id", ["a", "z"])
def test_equal_delivery_updates_do_not_order_by_id(tmp_path: Path, closed_id: str) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    item = {"number": 7, "state": "open", "updated_at": "2026-01-01T00:00:01Z", "labels": []}
    webhook.record(store, "m", "issues", {"issue": item}, "o/r")
    closed = dict(item, state="closed")
    webhook.record(store, closed_id, "issues", {"issue": closed}, "o/r")
    assert catchup.differences(store, "o/r", lambda args: "") == [
        "#7: ambiguous recorded state; run catch-up again"
    ]
    webhook.record(
        store, "later", "issues", {"issue": dict(closed, updated_at="2026-01-01T00:00:02Z")}, "o/r"
    )
    assert catchup.differences(store, "o/r", lambda args: "") == []
