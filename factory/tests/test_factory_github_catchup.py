"""A gap is re-requested once, and recorded state is compared with GitHub."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import factory_github_catchup as catchup
import factory_github_webhook as webhook
import factory_libsql as libsql


def test_only_messages_that_never_arrived_are_requested_again() -> None:
    listed = [
        {"id": 1, "guid": "arrived", "status_code": 204},
        {"id": 2, "guid": "retried", "status_code": 502},
        {"id": 5, "guid": "retried", "status_code": 204},
        {"id": 3, "guid": "lost", "status_code": 502},
        {"id": 3861663765883781123, "guid": "lost", "status_code": 0},
    ]
    calls: list[list[str]] = []

    def api(args: list[str]) -> str:
        calls.append(args)
        return json.dumps(listed[:2]) + "\n" + json.dumps(listed[2:])

    assert catchup.catch_up("o/r", 9, api) == 1
    assert calls[1:] == [
        ["--method", "POST", "repos/o/r/hooks/9/deliveries/3861663765883781123/attempts"]
    ]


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
