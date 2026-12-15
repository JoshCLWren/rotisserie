"""Blocked-label reconcile: just-in-time targets, overlapped comment reads.

Split out of test_factory_gh_budget_paths.py (file-size cap). Pins the
freshness invariant: no PUT writes a target snapshot fetched earlier
than sequential would, while read-only comment reads overlap.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

claim_labels = importlib.import_module("factory_claim_label_write")


def _issue_row(number, *label_names, body=""):
    return {"number": number, "state": "OPEN", "body": body,
            "labels": [{"name": name} for name in label_names]}


class _CommentTracker:
    """Thread-safe comment-read fake: staggered completion, peak concurrency."""

    def __init__(self, delays):
        self._delays = delays
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls: list[int] = []

    def fetch_comment_bodies(self, number):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append(number)
        try:
            time.sleep(self._delays.get(number, 0.0))
            return []
        finally:
            with self._lock:
                self.active -= 1


def test_blocked_label_targets_stay_just_in_time_comments_overlap():
    """Target reads interleave with PUTs (never prefetched); comments overlap.

    Pinned invariant: fetch_target(i) runs immediately before candidate
    i's PUT and after candidate i-1's PUT, so no PUT replays a stale
    target snapshot. Comment reads (read-only) run concurrently and are
    consumed in issue order.
    """
    rows = [
        _issue_row(11, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(12, "factory", "factory:unowned"),
        _issue_row(13, "factory", "factory:unowned"),
        _issue_row(14, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(15, "factory", "factory:unowned", "factory:blocked", "ralph-status:blocked"),
        _issue_row(16, "factory", "factory:unowned"),
    ]
    live = {row["number"]: row for row in rows}
    events: list[tuple[str, int]] = []
    tracker = _CommentTracker({11: 0.30, 14: 0.0})
    puts: dict[int, list[str]] = {}
    refreshed: list[int] = []

    class Graph:
        def held(self, number):
            return number in (12, 13, 16)

    def fetch_target(number):
        events.append(("fetch", number))
        return live[number]

    def put_labels(number, labels):
        events.append(("put", number))
        puts[number] = labels

    result = claim_labels.reconcile_blocked_labels(
        "o/r", rows, Graph(),
        fetch_target=fetch_target,
        fetch_comment_bodies=tracker.fetch_comment_bodies,
        put_labels=put_labels,
        refresh=lambda number, target: refreshed.append(number),
    )

    assert result == {"released": [11, 14], "applied": [12, 13, 16]}
    assert refreshed == [11, 12, 13, 14, 16]
    assert list(puts) == [11, 12, 13, 14, 16]
    # Just-in-time targets: fetch(i) strictly between put(i-1) and put(i);
    # snapshot-screened #15 is never fetched.
    expected: list[tuple[str, int]] = []
    for number in (11, 12, 13, 14, 16):
        expected += [("fetch", number), ("put", number)]
    assert events == expected
    # Comments: only removal candidates, overlapped, consumed in order.
    assert sorted(tracker.calls) == [11, 14]
    assert 2 <= tracker.peak <= 6


def test_blocked_label_write_failure_is_isolated_per_issue():
    rows = [
        _issue_row(21, "factory", "factory:unowned"),
        _issue_row(22, "factory", "factory:unowned"),
        _issue_row(23, "factory", "factory:unowned"),
    ]
    live = {row["number"]: row for row in rows}
    puts: list[int] = []

    class Graph:
        def held(self, number):
            return True

    def put_labels(number, labels):
        if number == 22:
            raise claim_labels.factory_crash.GitHubCallError("put boom")
        puts.append(number)

    result = claim_labels.reconcile_blocked_labels(
        "o/r", rows, Graph(),
        fetch_target=lambda number: live[number],
        fetch_comment_bodies=lambda number: [],
        put_labels=put_labels,
    )

    assert result == {"released": [], "applied": [21, 23]}
    assert puts == [21, 23]


def test_blocked_label_fetch_failure_aborts_at_its_issue_after_prior_writes():
    rows = [
        _issue_row(31, "factory", "factory:unowned"),
        _issue_row(32, "factory", "factory:unowned"),
        _issue_row(33, "factory", "factory:unowned"),
    ]
    live = {row["number"]: row for row in rows}
    puts: list[int] = []
    fetches: list[int] = []

    class Graph:
        def held(self, number):
            return True

    def fetch_target(number):
        fetches.append(number)
        if number == 32:
            time.sleep(0.05)
            raise RuntimeError("fetch boom")
        return live[number]

    with pytest.raises(RuntimeError, match="fetch boom"):
        claim_labels.reconcile_blocked_labels(
            "o/r", rows, Graph(),
            fetch_target=fetch_target,
            fetch_comment_bodies=lambda number: [],
            put_labels=lambda number, labels: puts.append(number),
        )

    assert puts == [31]
    # Just-in-time targets: candidate 33 is never fetched after the abort.
    assert fetches == [31, 32]


def test_blocked_label_comment_failure_aborts_at_its_issue_without_later_fetches():
    rows = [
        _issue_row(41, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(42, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(43, "factory", "factory:unowned"),
    ]
    live = {row["number"]: row for row in rows}
    puts: list[int] = []
    fetches: list[int] = []

    class Graph:
        def held(self, number):
            return number == 43

    def fetch_target(number):
        fetches.append(number)
        return live[number]

    def fetch_comment_bodies(number):
        if number == 42:
            raise RuntimeError("comments boom")
        return []

    with pytest.raises(RuntimeError, match="comments boom"):
        claim_labels.reconcile_blocked_labels(
            "o/r", rows, Graph(),
            fetch_target=fetch_target,
            fetch_comment_bodies=fetch_comment_bodies,
            put_labels=lambda number, labels: puts.append(number),
        )

    assert puts == [41]
    assert fetches == [41, 42]


def test_blocked_label_changed_live_target_skips_put_despite_prefetched_comments():
    """Disclosed delta pinned: a removal candidate whose live labels gained
    an owner is not written; its comment read was already prefetched."""
    rows = [
        _issue_row(51, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(52, "factory", "factory:unowned", "factory:blocked"),
    ]
    live = {
        51: _issue_row(51, "factory", "factory:7", "factory:blocked"),
        52: rows[1],
    }
    puts: list[int] = []
    comment_calls: list[int] = []

    class Graph:
        def held(self, number):
            return False

    result = claim_labels.reconcile_blocked_labels(
        "o/r", rows, Graph(),
        fetch_target=lambda number: live[number],
        fetch_comment_bodies=lambda number: comment_calls.append(number) or [],
        put_labels=lambda number, labels: puts.append(number),
    )

    assert result == {"released": [52], "applied": []}
    assert puts == [52]
    assert sorted(comment_calls) == [51, 52]
