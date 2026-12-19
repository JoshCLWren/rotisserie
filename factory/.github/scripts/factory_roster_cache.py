"""Pass-scoped sharing of raw advisory store rows inside one roster step.

The dispatcher runs one ``assign`` process per worker, so an in-process memo
cannot span a roster pass. When the trusted roster step exports a cache path
in its private temp directory, the first worker publishes raw rows and later
workers reuse them for at most :data:`TTL_SECONDS`. Callers always recompute
their own filtering (current commit and stage, deadlines, windows, exemptions)
from the raw rows; expiry is rechecked against the caller's clock, so a
cached row never outlives the condition that made it relevant. Nothing here
caches a decision: leases, claims, budgets, WIP, eligibility and park
release paths never load through this module. Without the env var every
call reads the store live, exactly as before.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

TTL_SECONDS = 60

# Per-process count of actual store fetches (cache misses) by source, for
# roster-pass telemetry (#273): the roster step exports
# FACTORY_ROSTER_TELEMETRY_FILE and each assign process appends its counts
# there at exit; the record-pass step aggregates them into one store event.
_FETCH_COUNTS: dict[str, int] = {}
_FLUSH_REGISTERED = False


def _source_name(env_var: str) -> str:
    """Telemetry source label for a cache env var (FACTORY_ROSTER_LOOP_CACHE -> loop)."""
    return env_var.removeprefix("FACTORY_ROSTER_").removesuffix("_CACHE").lower()


def fetch_counts() -> dict[str, int]:
    """Actual store fetches performed by this process, by source."""
    return dict(_FETCH_COUNTS)


def reset_fetch_counts() -> None:
    """Clear this process's fetch counters (tests)."""
    _FETCH_COUNTS.clear()


def flush_fetch_counts(path: str | Path | None = None) -> None:
    """Append this process's fetch counts as one JSON line; never raises."""
    target = path or os.environ.get("FACTORY_ROSTER_TELEMETRY_FILE")
    if not target or not _FETCH_COUNTS:
        return
    try:
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"counts": fetch_counts()}) + "\n")
    except OSError, TypeError, ValueError:
        pass


def _count_fetch(env_var: str) -> None:
    global _FLUSH_REGISTERED
    try:
        source = _source_name(env_var)
        _FETCH_COUNTS[source] = _FETCH_COUNTS.get(source, 0) + 1
        if not _FLUSH_REGISTERED:
            _FLUSH_REGISTERED = True
            atexit.register(flush_fetch_counts)
    except Exception:  # noqa: BLE001 - telemetry must never fail a read
        pass


def load(
    env_var: str,
    repo: str,
    now: float,
    fetch: Callable[[], Any],
    *,
    valid: Callable[[Any], bool],
    tag: Any = None,
) -> Any:
    """The cached payload when fresh and well-formed, else ``fetch()``.

    ``tag`` scopes the payload to one query shape (for example a window in
    seconds): a file written for another tag is a miss. A failed fetch
    propagates and publishes nothing; a malformed or expired file falls
    back to a live fetch and is replaced by its result when well-formed.
    """
    filename = os.environ.get(env_var)
    cache = Path(filename) if filename else None
    if cache is not None:
        saved = _read(cache, repo, now, tag, valid)
        if saved is not None:
            return saved
    _count_fetch(env_var)
    payload = fetch()
    if cache is not None and valid(payload):
        _publish(cache, {"at": now, "repo": repo, "tag": tag, "payload": payload})
    return payload


def _read(
    cache: Path,
    repo: str,
    now: float,
    tag: Any,
    valid: Callable[[Any], bool],
) -> Any:
    try:
        saved = json.loads(cache.read_text())
        at = saved["at"]
        payload = saved["payload"]
        if (
            saved["repo"] == repo
            and saved.get("tag") == tag
            and type(at) in (int, float)
            and 0 <= now - at < TTL_SECONDS
            and valid(payload)
        ):
            return payload
    except OSError, ValueError, KeyError, TypeError:
        pass
    return None


def _publish(cache: Path, envelope: dict[str, Any]) -> None:
    # No artifacts, database writes or inter-job sharing. Failures fall back
    # to normal live reads; never cache a failed read as an empty result.
    staging = cache.with_name(f"{cache.name}.tmp{os.getpid()}")
    try:
        staging.write_text(json.dumps(envelope))
        staging.replace(cache)
    except OSError, ValueError, TypeError:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass


def aggregate_telemetry_file(path: str | Path) -> dict[str, int]:
    """Sum per-process fetch-count lines appended by roster workers."""
    totals: dict[str, int] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return totals
    for line in lines:
        try:
            counts = json.loads(line).get("counts") or {}
        except ValueError, AttributeError:
            continue
        if isinstance(counts, dict):
            for source, count in counts.items():
                if isinstance(count, int) and count > 0:
                    totals[str(source)] = totals.get(str(source), 0) + count
    return totals


def record_pass(
    repo: str,
    duration_seconds: float,
    telemetry_file: str | Path | None = None,
    *,
    now: float | None = None,
) -> bool:
    """Record one roster pass (duration + per-source fetch counts); never raises.

    Counts come from this process plus the telemetry file roster workers
    appended to at exit (``FACTORY_ROSTER_TELEMETRY_FILE`` by default). The
    store write goes through the self-heal ledger like every other factory
    event; any failure returns False and the pass is unaffected.
    """
    try:
        counts = fetch_counts()
        target = telemetry_file or os.environ.get("FACTORY_ROSTER_TELEMETRY_FILE")
        if target:
            for source, count in aggregate_telemetry_file(target).items():
                counts[source] = counts.get(source, 0) + count
        import factory_self_heal as heal

        stamp = int(now if now is not None else time.time())
        entry = heal.event(
            kind="roster_pass",
            pr=0,
            head="",
            ref=f"{stamp}-{os.getpid()}",
            text=f"roster pass {duration_seconds:.0f}s",
            duration_seconds=int(duration_seconds),
            reads=dict(sorted(counts.items())),
        )
        return heal.LedgerStore(repo).record([entry]) >= 1
    except Exception as exc:  # noqa: BLE001 - telemetry must never fail a pass
        print(f"roster pass telemetry not recorded: {exc}", file=sys.stderr)
        return False


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Roster cache telemetry")
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser("record-pass", help="aggregate worker counts and record the pass")
    record.add_argument("--repo", required=True)
    record.add_argument("--duration-seconds", type=float, required=True)
    record.add_argument("--telemetry-file", default=None)
    args = parser.parse_args(argv)
    if args.command == "record-pass":
        recorded = record_pass(args.repo, args.duration_seconds, args.telemetry_file)
        if not recorded:
            print("roster pass telemetry not recorded (store unavailable?)", file=sys.stderr)
        return 0  # fail-soft by design: telemetry never fails the roster pass
    return 2


if __name__ == "__main__":
    import factory_crash

    raise SystemExit(factory_crash.run(_main))
