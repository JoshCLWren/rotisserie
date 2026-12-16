"""``baste refill``: group the claimable queue, suggest lanes and flag stale claims."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    FakeClock,
    FakeGitHub,
    fake,
    invoke,
)

from rotisserie.factory_console import work
from rotisserie.factory_console.service import main_health, pull_backlog, refill

__all__ = ["fake"]

NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
REPO = "acme/widgets"


def pull(
    number: int,
    blocker: str,
    *,
    labels: tuple[str, ...] = (),
    age_hours: float = 1.0,
) -> pull_backlog.Pull:
    return pull_backlog.Pull(
        number=number,
        title=f"Pull request {number}",
        url=f"https://github.com/{REPO}/pull/{number}",
        blocker=blocker,
        blocker_text=pull_backlog.BLOCKER_TEXT[blocker],
        age_hours=age_hours,
        mergeable="MERGEABLE",
        checks="SUCCESS",
        labels=("factory", *labels),
    )


def item(
    number: int,
    *labels: str,
    age_minutes: float | None = 5,
    kind: str = "pr",
) -> work.Item:
    return work.Item(
        kind=kind,
        number=number,
        title=f"Item {number}",
        labels={"factory", *labels},
        updated=None if age_minutes is None else NOW - timedelta(minutes=age_minutes),
        url=f"https://github.com/{REPO}/issues/{number}",
    )


# Grouping -------------------------------------------------------------------


def test_queue_groups_reuse_the_prs_blocker_classification() -> None:
    groups = refill.queue_groups(
        [
            pull(1, "merge-conflict", age_hours=5),
            pull(2, "changes-requested"),
            pull(3, "checks-failing"),
            pull(4, "gate-rejected"),
            pull(5, "review"),
            pull(6, "ready"),
            pull(7, "parked"),
            pull(8, "unowned"),
        ]
    )
    assert [row.target for row in groups["needs-repair"]] == ["pr:1", "pr:2", "pr:3", "pr:4"]
    assert [row.target for row in groups["needs-review"]] == ["pr:5"]
    assert [row.target for row in groups["ready-to-merge"]] == ["pr:6"]
    assert groups["needs-repair"][0].blocker_text == pull_backlog.BLOCKER_TEXT["merge-conflict"]


def test_queue_skips_owned_pulls_and_fresh_local_claims_but_not_stale_ones() -> None:
    groups = refill.queue_groups(
        [
            pull(1, "changes-requested", labels=("factory:1234",)),
            pull(2, "changes-requested", labels=("factory:local",)),
            pull(3, "changes-requested", labels=("factory:local",)),
        ],
        fresh_local=frozenset({2}),
    )
    assert [row.target for row in groups["needs-repair"]] == ["pr:3"]


def test_queue_keeps_the_oldest_first_and_summarizes_labels() -> None:
    groups = refill.queue_groups(
        [
            pull(1, "review", labels=("factory:review", "via:local/x"), age_hours=2),
            pull(2, "review", labels=("factory:review",), age_hours=9),
        ]
    )
    rows = groups["needs-review"]
    assert [row.target for row in rows] == ["pr:2", "pr:1"]
    assert rows[0].labels == ("factory:review",)


# Dispatch suggestions -------------------------------------------------------


def test_dispatch_alternates_implementers_and_never_suggests_ember_to_review() -> None:
    groups = refill.queue_groups(
        [
            pull(1, "merge-conflict", age_hours=10),
            pull(2, "review", age_hours=9),
            pull(3, "checks-failing", age_hours=8),
            pull(4, "review", age_hours=7),
            pull(5, "changes-requested", age_hours=6),
            pull(6, "review", age_hours=5),
            pull(7, "ready", age_hours=4),
            pull(8, "gate-rejected", age_hours=3),
        ]
    )
    suggestions = refill.dispatch(groups, limit=20)
    assert [row.target for row in suggestions] == [
        "pr:1",
        "pr:2",
        "pr:3",
        "pr:4",
        "pr:5",
        "pr:6",
        "pr:7",
        "pr:8",
    ]
    repair = [row.model for row in suggestions if row.lane == "repair"]
    assert repair == [
        "subq-savant-1.4-free",
        "muse-ember-1.1-free",
        "iceman-contributor-free",
        "subq-savant-1.4-free",
    ]
    review = [row.model for row in suggestions if row.lane == "review"]
    assert review == ["codex", "claude-sonnet", "codex"]
    assert "muse-ember-1.1-free" not in review
    merge = [row for row in suggestions if row.lane == "merge"]
    assert [row.model for row in merge] == [""]


def test_dispatch_puts_a_young_main_breakage_fix_first() -> None:
    groups = refill.queue_groups(
        [
            pull(1, "checks-failing", age_hours=20),
            pull(2, "review", labels=("main-breakage",), age_hours=1),
        ]
    )
    suggestions = refill.dispatch(groups, limit=20)
    assert [row.target for row in suggestions] == ["pr:2", "pr:1"]
    assert suggestions[0].lane == "review"


def test_dispatch_respects_the_limit_after_ordering() -> None:
    groups = refill.queue_groups([pull(n, "review", age_hours=n) for n in (1, 2, 3)])
    assert [row.target for row in refill.dispatch(groups, limit=2)] == ["pr:3", "pr:2"]
    assert refill.dispatch(groups, limit=0) == ()


# Local claims ---------------------------------------------------------------


def test_local_claims_read_the_via_model_and_flag_stale_activity() -> None:
    claims = refill.local_claims(
        [
            item(1, "factory:local", "via:local/subq-savant-1.4-free", age_minutes=90),
            item(2, "factory:local", "via:local/muse-ember-1.1-free", age_minutes=10),
            item(3, "factory:local", age_minutes=None),
            item(4, "factory:review"),
        ],
        now=NOW,
    )
    assert [claim.target for claim in claims] == ["pr:1", "pr:2", "pr:3"]
    first, second, third = claims
    assert (first.model, first.stale) == ("subq-savant-1.4-free", True)
    assert (second.model, second.stale) == ("muse-ember-1.1-free", False)
    assert third.age_minutes is None and third.stale is False


def test_hot_does_not_count_stale_claims_and_reports_the_gap() -> None:
    claims = refill.local_claims(
        [
            item(1, "factory:local", age_minutes=90),
            item(2, "factory:local", age_minutes=5),
            item(3, "factory:local", age_minutes=5),
        ],
        now=NOW,
    )
    assert refill.hot(claims, 4) == {"count": 2, "target": 4, "gap": 2}
    assert refill.hot(claims, 1) == {"count": 2, "target": 1, "gap": 0}


# Main caution ---------------------------------------------------------------


def test_main_caution_says_what_a_red_main_does_to_waiting_merges() -> None:
    red = refill.main_caution("red", ready=2, main_breakage=1)
    assert "Main is red" in red and "2 ready merge(s) wait" in red
    assert "1 main-breakage PR(s) may still merge" in red
    assert "fast lane" in red and "unlabeled ready" not in red
    assert "Main is green" in refill.main_caution("green", ready=0)
    assert "merges may wait" in refill.main_caution("unknown", ready=3)


def test_main_caution_guides_unlabeled_ready_prs_on_red_main() -> None:
    red = refill.main_caution("red", ready=2, main_breakage=0, unlabeled_ready=2)
    assert "No main-breakage PR is waiting" in red
    assert "2 unlabeled ready PR(s) may be preview-validated" in red
    assert "synthetic merged-tree CI run" in red
    assert "add main-breakage to a main-repair PR for the fast lane" in red


def test_main_caution_suppresses_preview_when_a_labeled_repair_is_ready() -> None:
    red = refill.main_caution("red", ready=2, main_breakage=1, labeled_ready=1, unlabeled_ready=1)
    assert "1 main-breakage PR(s) may still merge" in red
    assert "unlabeled ready" not in red


def test_main_caution_previews_when_breakage_is_not_ready() -> None:
    red = refill.main_caution("red", ready=2, main_breakage=1, unlabeled_ready=1)
    assert "1 main-breakage PR(s) may still merge" in red
    assert "1 unlabeled ready PR(s) may be preview-validated" in red


def test_ready_breakage_counts_split_labeled_from_unlabeled_ready_pulls() -> None:
    pulls = [
        pull(1, "ready"),
        pull(2, "ready", labels=("main-breakage",)),
        pull(3, "review"),
        pull(4, "checks-failing"),
        pull(5, "ready", labels=("factory:ready",)),
    ]
    assert refill.ready_breakage_counts(pulls) == (1, 2)


# CLI smoke ------------------------------------------------------------------


def node(
    number: int, *labels: str, created_hours: float = 3, checks: str = "SUCCESS"
) -> dict[str, Any]:
    created = (NOW - timedelta(hours=created_hours)).isoformat().replace("+00:00", "Z")
    return {
        "number": number,
        "title": f"Pull request {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "isDraft": False,
        "createdAt": created,
        "mergeable": "MERGEABLE",
        "headRefOid": "a" * 40,
        "reviewDecision": None,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]},
    }


def graphql(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "totalCount": len(rows),
                    "pageInfo": {"hasNextPage": False},
                    "nodes": list(rows),
                }
            }
        }
    }


def open_item(number: int, *labels: str, minutes_ago: float = 5) -> dict[str, Any]:
    updated = NOW - timedelta(minutes=minutes_ago)
    return {
        "number": number,
        "title": f"Item {number}",
        "labels": [{"name": name} for name in ("factory", *labels)],
        "updated_at": updated.isoformat().replace("+00:00", "Z"),
        "html_url": f"https://github.com/{REPO}/issues/{number}",
    }


def test_baste_refill_reads_one_queue_and_degrades_an_unknown_main(
    fake: FakeGitHub,
) -> None:
    fake.routes["graphql"] = graphql(
        node(1, "factory:changes-requested", created_hours=8),
        node(2, "factory:review", created_hours=6),
        node(3, "factory:ready", created_hours=4),
        node(4, "factory:review", "factory:1234", created_hours=2),
    )
    fake.routes[r"issues\?state=open"] = [
        open_item(11, "factory:local", "via:local/subq-savant-1.4-free", minutes_ago=5),
        open_item(12, "factory:local", "via:local/muse-ember-1.1-free", minutes_ago=90),
    ]
    code, out = invoke(["refill", "--target", "3"], clock=_clock())
    assert code == 0
    assert "Hot lanes 1/3" in out and "(2 to fill)" in out
    assert "needs-repair (1)" in out and "needs-review (1)" in out
    assert "ready-to-merge (1)" in out
    assert "issue:12 STALE-RELEASE" in out
    assert "main verification: unknown" in out

    code, out = invoke(["refill", "--target", "3", "--json"], clock=_clock())
    data = json.loads(out)
    assert code == 0
    assert data["queue_counts"] == {"needs-repair": 1, "needs-review": 1, "ready-to-merge": 1}
    assert [row["model"] for row in data["dispatch"] if row["lane"] == "review"] == ["codex"]
    assert data["main"]["state"] == "unknown"
    assert data["hot"] == {"count": 1, "target": 3, "gap": 2}


def test_refill_red_main_surfaces_a_needs_review_breakage_fix_as_waiting(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: the breakage count used to read only the ready-to-merge
    # group, so a fix still needing review reported "No main-breakage PR
    # is waiting" while main was red.
    monkeypatch.setattr(
        main_health,
        "assess",
        lambda github: main_health.MainHealth(
            sha="a" * 40, state="red", explanation="product CI failed", workflows=()
        ),
    )
    fake.routes["graphql"] = graphql(
        node(1, "factory:review", "main-breakage", created_hours=1),
        node(2, "factory:changes-requested", created_hours=8),
    )
    fake.routes[r"issues\?state=open"] = []
    code, out = invoke(["refill", "--json"], clock=_clock())
    assert code == 0, out
    data = json.loads(out)
    assert data["main"]["state"] == "red"
    assert "1 main-breakage PR(s) may still merge" in data["main"]["caution"]
    assert "No main-breakage PR is waiting" not in data["main"]["caution"]
    assert data["dispatch"][0]["target"] == "pr:1"
    assert data["dispatch"][0]["lane"] == "review"


def test_refill_red_main_prefers_a_labeled_ready_repair_over_preview(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main_health,
        "assess",
        lambda github: main_health.MainHealth(
            sha="a" * 40, state="red", explanation="product CI failed", workflows=()
        ),
    )
    fake.routes["graphql"] = graphql(
        node(1, "factory:ready", created_hours=2),
        node(2, "factory:ready", "main-breakage", created_hours=1),
    )
    fake.routes[r"issues\?state=open"] = []
    code, out = invoke(["refill", "--json"], clock=_clock())
    assert code == 0, out
    data = json.loads(out)
    caution = data["main"]["caution"]
    assert "1 main-breakage PR(s) may still merge" in caution
    assert "unlabeled ready" not in caution
    assert data["dispatch"][0]["target"] == "pr:2"


def test_refill_red_main_previews_unlabeled_ready_without_a_labeled_repair(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main_health,
        "assess",
        lambda github: main_health.MainHealth(
            sha="a" * 40, state="red", explanation="product CI failed", workflows=()
        ),
    )
    fake.routes["graphql"] = graphql(node(1, "factory:ready", created_hours=2))
    fake.routes[r"issues\?state=open"] = []
    code, out = invoke(["refill", "--json"], clock=_clock())
    assert code == 0, out
    data = json.loads(out)
    caution = data["main"]["caution"]
    assert "No main-breakage PR is waiting" in caution
    assert "1 unlabeled ready PR(s) may be preview-validated" in caution
    assert "add main-breakage to a main-repair PR for the fast lane" in caution


def test_refill_target_reads_the_environment_and_rejects_bad_values(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.routes["graphql"] = graphql()
    fake.routes[r"issues\?state=open"] = []
    monkeypatch.setenv("FACTORY_HOT_TARGET", "5")
    code, out = invoke(["refill"], clock=_clock())
    assert code == 0 and "Hot lanes 0/5" in out
    monkeypatch.setenv("FACTORY_HOT_TARGET", "many")
    code, out = invoke(["refill"], clock=_clock())
    assert code == 2 and "FACTORY_HOT_TARGET" in out


def _clock() -> FakeClock:
    clock = FakeClock()
    clock.current = NOW
    return clock
