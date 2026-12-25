"""Backoff rows on the libSQL store: Fibonacci streaks and reset-timed capacity cooldowns.

A streak grows inside its own UPSERT (``streak = streak + 1``), so two runs
projected at once both count; the retired Neon path needed a per-key advisory lock
for that. The delay for the new streak comes from a fixed JSON table.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from factory_health_cooldown import end_sql
from factory_quota_reset import OVERSIZE, resolve, scope
from factory_roster_capacity import capacity_rows
from factory_state_operations_backoff import fibonacci_worker_delay
from factory_state_operations_quota import POOL_PREFIX, PROVIDER_PREFIX
from factory_track_record_cooldown import outcome_cap

STATE_TTL_SECONDS = 90 * 86400
AVAILABILITY_KEY_PREFIX = "factory-model-availability-v1"
MAX_STREAK_ROW = 40
DELAYS = json.dumps([fibonacci_worker_delay(n) for n in range(1, MAX_STREAK_ROW + 1)])
Guard = tuple[str, Mapping[str, Any]]


def _iso(epoch: Any) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(int(epoch), UTC).isoformat()


def _when(epoch: Any) -> datetime | None:
    return None if epoch is None else datetime.fromtimestamp(int(epoch), UTC)


def state(row: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON state the retired Neon payload held, rebuilt from typed columns."""
    found = json.loads(row.get("detail") or "{}")
    found.update(
        {
            "source": row.get("source") or None,
            "model": row.get("model") or None,
            "outcome": row.get("outcome") or None,
            "streak": int(row.get("streak") or 0),
            "run_id": int(row.get("run_id") or 0),
        }
    )
    if row.get("next_retry_at") is not None:
        found["next_retry_at"] = _iso(row["next_retry_at"])
    return {key: value for key, value in found.items() if value is not None}


def record(row: Mapping[str, Any]) -> dict[str, Any]:
    """A record in the retired Neon shape, so the shared backoff policy functions read it unchanged."""
    return {
        "payload": [state(row)],
        "expires_at": _when(row["expires_at"]),
        "updated_at": _when(row["updated_at"]),
        "cache_key": row["backoff_key"],
    }


def streak_upsert(
    *,
    key: str,
    repo: str,
    kind: str,
    source: str,
    model: str,
    worker: str,
    outcome: str,
    run_id: int,
    observed: int,
    fallback: int,
    keep_streak_sql: str,
    guard: Guard,
    detail: Mapping[str, Any] | None = None,
    delays: str = DELAYS,
) -> tuple[str, dict[str, Any]]:
    """Grow one Fibonacci streak; an older run never overwrites a newer one.

    ``keep_streak_sql`` decides, against the stored row, whether the stored
    streak continues; otherwise the historical ``fallback`` restarts it.
    ``delays`` is the JSON table of seconds per streak (a hot model's is shorter).
    """
    condition, guard_params = guard
    new_streak = f"CASE WHEN {keep_streak_sql} THEN factory_backoff.streak ELSE :fallback END + 1"
    delay = "json_extract(:delays, '$[' || (min({s}, :max_row) - 1) || ']')"
    sql = (
        "INSERT INTO factory_backoff (backoff_key, repo, kind, source, model, worker, outcome,"
        " streak, run_id, next_retry_at, expires_at, updated_at, detail)"
        " SELECT :key, :repo, :kind, :source, :model, :worker, :outcome, :fallback + 1, :run_id,"
        f" :observed + {delay.format(s=':fallback + 1')},"
        f" max(unixepoch(), :observed + {delay.format(s=':fallback + 1')}) + :ttl,"
        " unixepoch(), :detail"
        f" WHERE {condition}"
        " ON CONFLICT(backoff_key) DO UPDATE SET source = excluded.source, model = excluded.model,"
        f" outcome = excluded.outcome, streak = {new_streak}, run_id = excluded.run_id,"
        f" next_retry_at = :observed + {delay.format(s='(' + new_streak + ')')},"
        f" expires_at = max(unixepoch(), :observed + {delay.format(s='(' + new_streak + ')')})"
        " + :ttl, updated_at = unixepoch(), detail = excluded.detail"
        " WHERE factory_backoff.run_id <= excluded.run_id"
    )
    params = {
        **guard_params,
        "key": key,
        "repo": repo,
        "kind": kind,
        "source": source,
        "model": model,
        "worker": worker,
        "outcome": outcome,
        "fallback": fallback,
        "run_id": run_id,
        "observed": observed,
        "delays": delays,
        "max_row": MAX_STREAK_ROW,
        "ttl": STATE_TTL_SECONDS,
        "detail": json.dumps({"suspended": False, **(detail or {})}, sort_keys=True),
    }
    return sql, params


def clear_statement(key: str, run_id: int, guard: Guard) -> tuple[str, dict[str, Any]]:
    """Delete a backoff unless a newer run wrote it."""
    condition, guard_params = guard
    return (
        f"DELETE FROM factory_backoff WHERE backoff_key = :key AND run_id <= :run_id AND {condition}",
        {**guard_params, "key": key, "run_id": run_id},
    )


def capacity_statements(
    repo: str,
    source: str,
    model: str,
    outcome: str,
    marker_scope: str,
    hint: dict[str, object] | None,
    observed: datetime,
    run_id: int,
    guard: Guard,
    unavailable_cap: int | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """The one cooldown a capacity refusal earns.

    The model health row ends at the later of the new end and the older row's
    end clamped to its own cause's current cap (``factory_health_cooldown``),
    and names whichever cause owns that end. ``unavailable_cap`` is the cap for
    an older ``model_unavailable`` row: 15 minutes for a kept model.
    """
    reset = resolve(source, outcome, hint, observed)
    if reset.kind == OVERSIZE or reset.until is None:
        return []
    # An attested account scope (rejected credential) pauses the whole
    # source even though its reset kind alone would cool only the pair.
    where = marker_scope if marker_scope in ("account", "pool") else scope(source, reset.kind)
    until = int(reset.until.timestamp())
    condition, guard_params = guard
    statements: list[tuple[str, dict[str, Any]]] = []
    if where in ("account", "pool"):
        prefix = PROVIDER_PREFIX if where == "account" else POOL_PREFIX
        kind = "provider" if where == "account" else "pool"
        detail = {"kind": reset.kind, "scope": where, "reset_source": reset.reset_source}
        if hint and hint.get("basis"):
            detail["basis"] = hint["basis"]
        statements.append(
            (
                "INSERT INTO factory_backoff (backoff_key, repo, kind, source, model, outcome,"
                " run_id, next_retry_at, expires_at, updated_at, detail)"
                " SELECT :key, :repo, :kind, :source, :model, :outcome, :run_id, :until, :until,"
                f" unixepoch(), :detail WHERE {condition}"
                " ON CONFLICT(backoff_key) DO UPDATE SET source = excluded.source,"
                " model = excluded.model, outcome = excluded.outcome, run_id = excluded.run_id,"
                " next_retry_at = excluded.next_retry_at, expires_at = excluded.expires_at,"
                " updated_at = excluded.updated_at, detail = excluded.detail"
                " WHERE factory_backoff.expires_at <= excluded.expires_at",
                {
                    **guard_params,
                    "key": f"{prefix}:{repo}:source:{source}",
                    "repo": repo,
                    "kind": kind,
                    "source": source,
                    "model": model,
                    "outcome": outcome,
                    "run_id": run_id,
                    "until": until,
                    "detail": json.dumps(detail, sort_keys=True),
                },
            )
        )
    kept_end = (
        "CASE WHEN factory_model_health.status IN ('cooling', 'unavailable')"
        f" THEN coalesce({end_sql(':unavailable_cap')}, 0) ELSE 0 END"
    )
    older = f"{kept_end} > excluded.cooldown_until"
    if unavailable_cap is None:
        unavailable_cap = outcome_cap("model_unavailable")
    statements.append(
        (
            "INSERT INTO factory_model_health (repo, source, model, status, last_outcome,"
            " cooldown_until, last_run_id, updated_at)"
            " SELECT :repo, :source, :model, 'cooling', :outcome, :until, :run_id, unixepoch()"
            f" WHERE {condition}"
            " ON CONFLICT(repo, source, model) DO UPDATE SET"
            f" status = CASE WHEN {older} THEN factory_model_health.status"
            " ELSE excluded.status END,"
            f" last_outcome = CASE WHEN {older} THEN factory_model_health.last_outcome"
            " ELSE excluded.last_outcome END,"
            f" cooldown_until = max(excluded.cooldown_until, {kept_end}),"
            f" updated_at = CASE WHEN {older} THEN factory_model_health.updated_at"
            " ELSE unixepoch() END,"
            " last_run_id = excluded.last_run_id"
            " WHERE factory_model_health.last_run_id <= excluded.last_run_id"
            " AND factory_model_health.status != 'retired'",
            {
                **guard_params,
                "repo": repo,
                "source": source,
                "model": model,
                "outcome": outcome,
                "until": until,
                "run_id": run_id,
                "unavailable_cap": unavailable_cap,
            },
        )
    )
    return statements


def record_availability(
    repo: str, answers: list[dict[str, Any]], observed: datetime | None = None
) -> dict[str, int]:
    """Persist on-demand answers through the existing health/cooldown rows.

    A timed refusal uses ``capacity_statements``: a capacity cause keeps the
    stored end (``factory_health_cooldown``), so a free-tier daily reset that is
    hours or most of a day away is not shortened. A refusal without a duration
    writes health ``unknown`` with the basis in ``last_outcome`` and no
    cooldown, so nothing gates on an invented time.
    """
    import factory_turso_core as core

    if not core.REPO_RE.fullmatch(repo):
        raise ValueError("invalid repository")
    at = observed or datetime.now(UTC)
    db = core.store()
    rows = db.read(
        "SELECT coalesce((SELECT max(last_run_id) FROM factory_model_health WHERE repo = :repo), 0)"
        " AS health_run, coalesce((SELECT max(run_id) FROM factory_backoff WHERE repo = :repo), 0)"
        " AS backoff_run",
        {"repo": repo},
    )
    run_id = max(int(rows[0]["health_run"] or 0), int(rows[0]["backoff_run"] or 0)) + 1
    statements: list[tuple[str, dict[str, Any]]] = []
    timed = unknown = available = 0
    for answer in answers:
        source = str(answer.get("source") or "")
        model = str(answer.get("model") or "")
        status = str(answer.get("status") or "unknown")
        basis = str(answer.get("basis") or "unknown")
        kind = str(answer.get("kind") or "")
        until_raw = answer.get("available_after")
        try:
            until = datetime.fromisoformat(str(until_raw)) if until_raw else None
        except (TypeError, ValueError):
            until = None
        if not source or not model or not core.REPO_RE.fullmatch(repo):
            continue
        outcome = "provider_throttle" if kind == "throttle" else "provider_quota"
        if status == "limited" and until is not None and kind:
            hint = {
                "kind": kind,
                "reset_at": int(until.timestamp()),
                "reset_source": "header",
                "basis": basis,
            }
            statements += capacity_statements(
                repo, source, model, outcome, "model", hint, at, run_id, ("1", {})
            )
            if scope(source, kind) == "model":
                # The health row keeps the capacity cause; this separate,
                # non-blocking audit row keeps the exact basis for display.
                statements.append(
                    (
                        "INSERT INTO factory_backoff (backoff_key, repo, kind, source, model,"
                        " outcome, run_id, next_retry_at, expires_at, updated_at, detail)"
                        " VALUES (:key, :repo, 'model', :source, :model, :outcome, :run_id,"
                        " unixepoch(), unixepoch() + :ttl, unixepoch(), :detail)"
                        " ON CONFLICT(backoff_key) DO UPDATE SET outcome = excluded.outcome,"
                        " run_id = excluded.run_id, next_retry_at = excluded.next_retry_at,"
                        " expires_at = excluded.expires_at, updated_at = excluded.updated_at,"
                        " detail = excluded.detail"
                        " WHERE factory_backoff.run_id <= excluded.run_id",
                        {
                            "key": f"{AVAILABILITY_KEY_PREFIX}:{repo}:source:{source}:model:{model}",
                            "repo": repo,
                            "source": source,
                            "model": model,
                            "outcome": outcome,
                            "run_id": run_id,
                            "ttl": STATE_TTL_SECONDS,
                            "detail": json.dumps(
                                {
                                    "availability": "timed",
                                    "basis": basis,
                                    "kind": kind,
                                    "scope": "model",
                                    "reset_source": "header",
                                },
                                sort_keys=True,
                            ),
                        },
                    )
                )
            timed += 1
        elif status == "available":
            statements.append(
                (
                    "UPDATE factory_model_health SET status = 'healthy', last_outcome = 'success',"
                    " cooldown_until = NULL, updated_at = unixepoch(), last_run_id = :run_id"
                    " WHERE repo = :repo AND source = :source AND model = :model"
                    " AND last_run_id <= :run_id AND status != 'retired'"
                    " AND (last_outcome IN ('provider_quota', 'provider_throttle')"
                    " OR substr(last_outcome, 1, 14) = 'provider_quota'"
                    " OR substr(last_outcome, 1, 17) = 'provider_throttle')",
                    {
                        "repo": repo,
                        "source": source,
                        "model": model,
                        "run_id": run_id,
                    },
                )
            )
            available += 1
        else:
            statements.append(
                (
                    "INSERT INTO factory_model_health (repo, source, model, status, last_outcome,"
                    " cooldown_until, last_run_id, updated_at)"
                    " SELECT :repo, :source, :model, 'unknown', :outcome, NULL, :run_id,"
                    " unixepoch() WHERE 1"
                    " ON CONFLICT(repo, source, model) DO UPDATE SET status = 'unknown',"
                    " last_outcome = excluded.last_outcome, cooldown_until = NULL,"
                    " updated_at = unixepoch(), last_run_id = excluded.last_run_id"
                    " WHERE factory_model_health.last_run_id <= excluded.last_run_id"
                    " AND factory_model_health.status != 'retired'"
                    " AND coalesce(factory_model_health.cooldown_until, 0) <= unixepoch()",
                    {
                        "repo": repo,
                        "source": source,
                        "model": model,
                        "outcome": f"{outcome}:{basis}"[:80],
                        "run_id": run_id,
                    },
                )
            )
            unknown += 1
    if statements:
        db.batch(statements)
    return {
        "timed": timed,
        "available": available,
        "unknown": unknown,
        "rows": len(answers),
    }


def active_capacity_cooldowns(db: Any, repo: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Active account and pool cooldowns: {"account"|"pool": {source: state}}."""
    found: dict[str, dict[str, dict[str, Any]]] = {"account": {}, "pool": {}}
    rows = capacity_rows(db, repo)
    for row in rows:
        bucket = "account" if row["kind"] == "provider" else "pool"
        found[bucket][str(row["source"])] = {**state(row), "until": _when(row["expires_at"])}
    return found
