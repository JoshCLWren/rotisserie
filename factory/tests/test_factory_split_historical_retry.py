"""A missing accepted historical plan may regain an attempt only with confirmed evidence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from factory_split_retry import MAX_SENDS, retry_due

NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
TRIES = [NOW - timedelta(hours=3, minutes=n) for n in (30, 20, 10)]


def run(start: datetime, end: str, released: datetime) -> dict[str, Any]:
    return {
        "worker": "7",
        "claim_epoch": str(int(start.timestamp())),
        "end": end,
        "handoff_epoch": str(int(released.timestamp())),
    }


def accepted_history(*, release: datetime = NOW - timedelta(hours=1)) -> dict[str, Any]:
    return {
        "done_at": "",
        "children": 0,
        "runs": [
            run(TRIES[0], "rejected", TRIES[0]),
            run(TRIES[1], "rejected", TRIES[1]),
            run(TRIES[2], "handoff", release),
        ],
    }


def decide(
    history: dict[str, Any], *, absent: bool = True, tries: list[datetime] | None = None
) -> tuple[bool, int]:
    return retry_due(
        history, TRIES if tries is None else tries, 2, NOW, max_dispatches=3, accepted_absent=absent
    )


def test_historical_accepted_missing_plan_does_not_spend_attempt() -> None:
    assert decide(accepted_history()) == (True, 3)


@pytest.mark.parametrize("release", [NOW - timedelta(minutes=59), NOW + timedelta(minutes=1)])
def test_recent_or_future_handoff_is_not_confirmed_missing(release: datetime) -> None:
    assert decide(accepted_history(release=release)) == (False, 3)


def test_unknown_store_and_consumed_rejected_are_not_retryable() -> None:
    history = accepted_history()
    assert decide(history, absent=False) == (False, 3)
    history["runs"][-1]["end"] = "rejected"
    assert decide(history) == (False, 3)


@pytest.mark.parametrize("done", [{"done_at": NOW.isoformat()}, {"children": 2}])
def test_completed_or_existing_children_cannot_restart_split(done: dict[str, Any]) -> None:
    assert decide({**accepted_history(), **done}) == (False, 3)


def test_unmatched_old_claim_or_unresolved_successor_cannot_grant_retry() -> None:
    history = accepted_history()
    history["runs"][-1]["claim_epoch"] = str(int((TRIES[0] - timedelta(days=1)).timestamp()))
    assert decide(history) == (False, 3)
    history = accepted_history()
    history["runs"].append(run(NOW, "", NOW))
    assert decide(history) == (False, 4)


def test_total_send_cap_and_deferred_dispatch_stay_bounded() -> None:
    history = accepted_history()
    assert decide(history, tries=[TRIES[0]] * MAX_SENDS) == (False, 0)
    assert decide(history, tries=[*TRIES, NOW - timedelta(minutes=1)]) == (False, 3)
    assert decide(history, tries=[*TRIES, NOW - timedelta(minutes=21)]) == (True, 3)


def test_later_rejection_spends_the_recovered_attempt() -> None:
    history = accepted_history()
    fourth = NOW - timedelta(minutes=30)
    history["runs"].append(run(fourth, "rejected", fourth))
    assert decide(history, tries=[*TRIES, fourth]) == (False, 4)


@pytest.mark.parametrize(
    "mode", ["missing", "present", "unavailable", "child", "untrusted", "snapshot-failed"]
)
def test_dispatcher_historical_recovery_uses_exact_store_key(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    import factory_self_heal_split as split
    import factory_turso_core as core
    from factory_adopter import MARKER_PREFIX
    from factory_review_policy import TRUSTED_COMMENT_LOGIN
    from factory_self_heal_actions import Budget

    parent = 123
    repo = "example/repo"
    posted: list[dict[str, Any]] = []
    writes: list[str] = []
    records: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []
    for row in accepted_history()["runs"]:
        posted.extend(
            [
                {
                    "user": {"login": TRUSTED_COMMENT_LOGIN},
                    "body": f"<!-- {MARKER_PREFIX}-factory-controller-claim-v1:issue-{parent}:"
                    f"{row['worker']}:{row['claim_epoch']}:source=operator:action=split -->",
                },
                {
                    "user": {"login": TRUSTED_COMMENT_LOGIN},
                    "body": f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{parent}:"
                    f"opencode-free-model-factory-{row['worker']}:{row['handoff_epoch']}:"
                    f"split-plan-{row['end']} -->",
                },
            ]
        )
    if mode == "untrusted":
        posted[-1]["user"]["login"] = "untrusted"

    class Hub:
        def __init__(self) -> None:
            self.repo = repo

        def comments(self, number: int) -> list[dict[str, Any]]:
            assert number == parent
            return posted

        def api(self, path: str, *_args: str, **_kwargs: Any) -> Any:
            if path.startswith("issues?labels="):
                return [
                    {
                        "number": parent,
                        "state": "open",
                        "body": "x" * 20000,
                        "labels": [
                            {"name": name}
                            for name in ("factory", "factory:unowned", "factory:needs-split")
                        ],
                    }
                ]
            writes.append(path)
            return {}

    class Store:
        def enabled(self) -> bool:
            return True

        def record(self, events: list[dict[str, Any]]) -> int:
            records.extend(events)
            return len(events)

        def read(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert "origin = 'github-actions'" in sql
            assert "event_type = 'factory_split'" in sql
            assert "event_id = :split_id" in sql
            assert params == {"repo": repo, "split_id": f"split:plan:{parent}"}
            reads.append(params)
            if mode == "unavailable":
                raise RuntimeError("fixture exact inventory unavailable")
            return [{"event_id": f"split:plan:{parent}"}] if mode == "present" else []

    def snapshot(_repo: str) -> dict[int, dict[str, Any]]:
        if mode == "snapshot-failed":
            raise RuntimeError("fixture snapshot unavailable")
        return {
            parent: {
                "at": None,
                "plan": None,
                "children": {1: 999} if mode == "child" else {},
                "done": False,
                "dispatches": TRIES,
                "sources": [],
                "rejected": [NOW, NOW],
            }
        }

    monkeypatch.setattr(split, "state", snapshot)
    monkeypatch.setattr(core, "store", Store)
    monkeypatch.setattr(
        split, "dispatch_inputs", lambda *_: ({"target": f"split:{parent}"}, "m", "s")
    )
    if mode in {"unavailable", "snapshot-failed"}:
        with pytest.raises(RuntimeError, match="fixture .* unavailable"):
            split.advance_splits(Hub(), Store(), [], Budget(actions=1, syncs=0), now=NOW)
    else:
        split.advance_splits(Hub(), Store(), [], Budget(actions=1, syncs=0), now=NOW)
    if mode == "missing":
        assert [row["event_id"] for row in records] == [f"split:dispatch:{parent}:4"]
        assert writes == [f"actions/workflows/{split.DISPATCH_WORKFLOW}/dispatches"]
    else:
        assert records == [] and writes == []
    assert len(reads) == (1 if mode in {"missing", "present", "unavailable"} else 0)
