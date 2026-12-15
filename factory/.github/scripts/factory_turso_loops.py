"""Store reads behind the item-loop breaker: recent terminal worker runs and loop parks.

Two reads on the events time index. The rule itself is ``factory_item_loop``.
A park holds a PR while its head is one it was parked at, whatever its stage or
the kind of work offered: a failed worker's own release flips the stage. The
live rule holds a PR or an issue from the moment it loops until the sweep
parks it or its runs age out of the window.
"""

from __future__ import annotations

import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import factory_item_loop as loop
import factory_roster_cache as roster_cache

PARK_LOOKBACK_SECONDS = 30 * 86400
PARKED = "held: loop-parked"
LOOPING = "held: looping"


def _moment(epoch: Any) -> datetime:
    return datetime.fromtimestamp(int(epoch), UTC)


def runs_statement(repo: str, seconds: int) -> tuple[str, dict[str, Any]]:
    return (
        "SELECT created_at, detail ->> 'selected_kind' AS kind,"
        " detail ->> 'selected_number' AS number, detail ->> 'action_kind' AS action,"
        " detail ->> 'delivery_outcome' AS delivery,"
        " detail ->> 'review_infra_failure' AS infra, detail ->> 'head' AS head,"
        " detail ->> 'review_head' AS review_head, model, outcome_class"
        " FROM factory_state_events"
        " WHERE repo = :repo AND event_type IN ('worker_completed', 'worker_idle', 'worker_failed')"
        " AND created_at > unixepoch() - :seconds AND subject_type = 'worker'",
        {"repo": repo, "seconds": seconds},
    )


def runs_by_item(rows: list[dict[str, Any]]) -> dict[str, list[loop.Run]]:
    found: dict[str, list[loop.Run]] = {}
    for row in rows:
        kind, number = str(row["kind"] or ""), str(row["number"] or "")
        if kind not in ("issue", "pr") or not number.isdecimal():
            continue
        found.setdefault(f"{kind}:{int(number)}", []).append(
            loop.Run(
                at=_moment(row["created_at"]),
                kind=str(row["action"] or ""),
                model=str(row["model"] or ""),
                outcome=str(row["outcome_class"] or "unknown_failure"),
                delivered=row.get("delivery") == "persisted",
                infra_review_failure=str(row.get("infra") or "").lower() in ("1", "true"),
                head=str(row.get("head") or row.get("review_head") or ""),
            )
        )
    return found


def parks_statement(repo: str) -> tuple[str, dict[str, Any]]:
    return (
        "SELECT id, created_at, detail ->> 'pr' AS pr, detail ->> 'head' AS head,"
        " detail ->> 'stage' AS stage, detail ->> 'kind' AS kind FROM factory_state_events"
        " INDEXED BY idx_factory_events_loop_parks"
        " WHERE repo = :repo AND event_type = 'factory_self_heal'"
        " AND detail ->> 'kind' IN (:kind, :release) AND created_at > unixepoch() - :lookback",
        {
            "repo": repo,
            "kind": loop.PARK_KIND,
            "release": loop.RELEASE_KIND,
            "lookback": PARK_LOOKBACK_SECONDS,
        },
    )


def parks(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per PR target: the newest park time and every (head, stage) it was parked at.

    A release (a forced or targeted run) newer than every park ends them all:
    the target keeps no parked head, and its runs count from the release.
    """
    found: dict[str, dict[str, Any]] = {}
    # Events share a one-second created_at; the autoincrement id is the only
    # total order, so a park recorded after a release in the same second wins.
    if all("id" in row for row in rows):
        ordered = sorted(rows, key=lambda row: int(row["id"]))
    else:
        ordered = sorted(
            rows,
            key=lambda row: (int(row["created_at"]), row.get("kind") == loop.RELEASE_KIND),
        )
    for row in ordered:
        if not str(row["pr"] or "").isdecimal():
            continue
        entry = found.setdefault(
            f"pr:{int(row['pr'])}", {"at": None, "at_heads": set(), "released": None}
        )
        at = _moment(row["created_at"])
        entry["at"] = at if entry["at"] is None or entry["at"] < at else entry["at"]
        if row.get("kind") == loop.RELEASE_KIND:
            entry["at_heads"] = set()
            entry["released"] = at
        else:
            entry["at_heads"].add((str(row["head"] or ""), str(row["stage"] or "")))
    return found


def park_ref(stage: str, head: str, park: Mapping[str, Any] | None) -> str:
    """The park event's ref; a park after a release gets a new one, so it can be recorded."""
    ref = f"{stage.removeprefix('factory:')}-{head[:12] or 'none'}"
    released = (park or {}).get("released")
    return f"{ref}-r{int(released.timestamp())}" if released else ref


class StoreParkUnknown(RuntimeError):
    """The store could not say which head (if any) a pull request is parked at."""


@dataclass(frozen=True)
class ParkRecord:
    """One store answer about a PR's park.

    ``heads`` is empty for both "never parked" and "park released", so
    ``recorded`` says whether the store knew the PR at all and ``released``
    says whether its newest park/release sequence ended in a release. Only
    ``explicit_no_park`` is a positive statement that no park is live.
    """

    heads: frozenset[str]
    recorded: bool
    released: bool

    @property
    def explicit_no_park(self) -> bool:
        return self.recorded and not self.heads and self.released


def park_record(repo: str, number: int) -> ParkRecord:
    """The store's park for one PR, or :class:`StoreParkUnknown`.

    A store that cannot be read, a malformed row, or a park row with no head
    raises: none of them may read as "not parked". An empty head set is a real
    answer only together with ``recorded``/``released``.
    """
    import factory_turso_core as core

    if not core.enabled():
        raise StoreParkUnknown("the factory store is not enabled on this machine")
    try:
        rows = core.store().reads([parks_statement(repo)])[0]
    except Exception as exc:  # noqa: BLE001 - any store failure is unknown, never no park
        raise StoreParkUnknown(f"the factory store park read failed: {exc}") from exc
    if not isinstance(rows, list):
        raise StoreParkUnknown("the factory store returned a malformed park read")
    target = f"pr:{number}"
    for row in rows:
        if not isinstance(row, Mapping):
            raise StoreParkUnknown("the factory store returned a malformed park row")
        try:
            row_pr = int(str(row["pr"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise StoreParkUnknown(
                "a store park row has an unreadable pull request number"
            ) from exc
        if f"pr:{row_pr}" != target:
            continue
        kind = row.get("kind")
        if kind not in (loop.PARK_KIND, loop.RELEASE_KIND):
            raise StoreParkUnknown(f"PR #{number}: a store park row has an unknown kind {kind!r}")
        if row.get("created_at") is None:
            raise StoreParkUnknown(f"PR #{number}: a store park row has no time")
        if kind == loop.PARK_KIND and not str(row.get("head") or ""):
            raise StoreParkUnknown(f"PR #{number}: a store park record has no head")
    try:
        park = parks(rows).get(target)
    except Exception as exc:  # noqa: BLE001 - a row that will not parse is unknown
        raise StoreParkUnknown(
            f"PR #{number}: the store park rows could not be read: {exc}"
        ) from exc
    if park is None:
        return ParkRecord(frozenset(), False, False)
    return ParkRecord(frozenset(parked_heads(park)), True, park["released"] is not None)


def release(repo: str, number: int, head: str, run: str) -> bool:
    """Record that an owner-directed run ended this PR's park; True when a park was on.

    An unreadable store or an unrecorded release raises: only a genuine "no
    park at this head" answer is False.
    """
    import factory_turso_core as core

    if not core.enabled():
        raise StoreParkUnknown("the factory store is not enabled on this machine")
    try:
        parked = parks(core.store().reads([parks_statement(repo)])[0]).get(f"pr:{number}")
    except Exception as exc:  # noqa: BLE001 - any store failure is unknown, never no park
        raise StoreParkUnknown(f"the factory store park read failed: {exc}") from exc
    if not parked or not parked["at_heads"]:
        return False
    import factory_self_heal as heal

    entry = heal.event(
        kind=loop.RELEASE_KIND, pr=number, head=head, ref=f"run-{run}", text="forced run"
    )
    recorded = heal.LedgerStore(repo).record([entry])
    if not isinstance(recorded, int) or recorded < 1:
        raise StoreParkUnknown(f"the factory store did not record the release ({recorded!r})")
    return True


def _loop_payload_valid(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    return all(
        isinstance(payload.get(name), list)
        and all(
            isinstance(row, dict) and type(row.get("created_at")) is int for row in payload[name]
        )
        for name in ("runs", "parks")
    )


def _loop_rows(db: Any, repo: str, seconds: int, now: float) -> dict[str, Any]:
    """Raw run/park rows, shared across one roster pass; the breaker rule stays per call.

    Only :func:`held` loads through the roster cache. ``park_record``,
    ``release`` and ``evidence`` always read the store live.
    """

    def fetch() -> dict[str, Any]:
        run_rows, park_rows = db.reads([runs_statement(repo, seconds), parks_statement(repo)])
        return {"runs": run_rows, "parks": park_rows}

    return roster_cache.load(
        "FACTORY_ROSTER_LOOP_CACHE", repo, now, fetch, valid=_loop_payload_valid, tag=seconds
    )


def held(
    db: Any,
    repo: str,
    heads: Mapping[int, str],
    issues: Collection[int] = (),
    exempt: Collection[int] = (),
) -> dict[int, str]:
    """Why the breaker holds each PR (by head) or issue: a park at that head, or a loop now."""
    targets = {f"pr:{number}": number for number in heads if number not in exempt}
    targets |= {f"issue:{number}": number for number in issues if number not in exempt}
    if not targets:
        return {}
    threshold, window = loop.limits()
    moment = datetime.now(UTC)
    payload = _loop_rows(db, repo, loop.evidence_seconds(window), moment.timestamp())
    run_rows, park_rows = payload["runs"], payload["parks"]
    parked = parks(park_rows)
    hold = {
        number: PARKED
        for target, number in targets.items()
        if (park := parked.get(target)) and heads.get(number) in parked_heads(park)
    }
    loops = loop.find(
        runs_by_item(run_rows),
        now=moment,
        open_items={target: () for target in targets},
        current_heads={f"pr:{number}": head for number, head in heads.items()},
        parked_at={target: park["at"] for target, park in parked.items()},
        threshold=threshold,
        window_seconds=window,
    )
    for found in loops:
        hold.setdefault(targets[found.target], LOOPING)
        print(
            f"[factory-controller] item loop hold: {found.target}: {found.text()}", file=sys.stderr
        )
    return hold


def parked_heads(park: Mapping[str, Any]) -> set[str]:
    return {head for head, _ in park["at_heads"] if head}


def latest_roster_pass(repo: str) -> dict[str, Any] | None:
    """The newest roster-pass telemetry event, or None when unavailable.

    Recorded by ``factory_roster_cache.record_pass`` as a self-heal event
    with kind ``roster_pass``; duration and per-source fetch counts live in
    its detail. Returns None when the store is disabled or no pass has been
    recorded yet; store errors propagate to the caller.
    """
    import factory_turso_core as core

    if not core.enabled():
        return None
    rows = core.store().read(
        "SELECT created_at, detail FROM factory_state_events"
        " WHERE repo = :repo AND event_type = 'factory_self_heal'"
        " AND detail ->> 'kind' = 'roster_pass'"
        " ORDER BY created_at DESC LIMIT 1",
        {"repo": repo},
    )
    if not rows:
        return None
    row = rows[0]
    detail = row.get("detail")
    if isinstance(detail, str):
        import json

        try:
            detail = json.loads(detail)
        except ValueError:
            return None
    if not isinstance(detail, dict):
        return None
    reads = detail.get("reads")
    return {
        "at": row.get("created_at"),
        "duration_seconds": detail.get("duration_seconds"),
        "reads": reads if isinstance(reads, dict) else {},
    }


def evidence(
    repo: str, seconds: int
) -> tuple[dict[str, list[loop.Run]], dict[str, dict[str, Any]]]:
    import factory_turso_core as core

    statements = [runs_statement(repo, seconds), parks_statement(repo)]
    run_rows, park_rows = core.store().reads(statements)
    return runs_by_item(run_rows), parks(park_rows)
