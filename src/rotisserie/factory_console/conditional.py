"""Validators and header parsing for conditional GitHub REST reads.

``gh api --include`` prints the status line and headers before the body;
this module splits that output and reads the two headers a revalidation
needs: ``ETag`` and ``Cache-Control``. It also reads the credential
material whose hash separates entries by login, so an ETag is only ever
replayed to the credential that stored it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


class NotModified(Exception):
    """A conditional fetch was answered ``304 Not Modified``."""

    def __init__(self, *, max_age: int | None = None) -> None:
        super().__init__("304 Not Modified")
        self.max_age = max_age


@dataclass(frozen=True)
class Fetched:
    """One fetched response body plus the validators worth keeping."""

    body: str
    etag: str | None = None
    max_age: int | None = None
    no_store: bool = False


def parse_included(output: str) -> tuple[int | None, dict[str, str], str]:
    """Split ``gh api --include`` output into status, headers and body.

    Output without an ``HTTP/`` status line (a plain body, as test doubles
    return) parses as ``(None, {}, output)`` so callers need no second path.
    """
    if not output.startswith("HTTP/"):
        return None, {}, output
    split = next(
        (i for i in (output.find("\r\n\r\n"), output.find("\n\n")) if i >= 0),
        -1,
    )
    if split < 0:
        head, body = output, ""
    else:
        head, body = output[:split], output[split + (4 if output[split] == "\r" else 2) :]
    lines = head.splitlines()
    match = re.match(r"HTTP/\S+\s+(\d{3})\b", lines[0]) if lines else None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if separator:
            headers[name.strip().lower()] = value.strip()
    return (int(match.group(1)) if match else None), headers, body


_UNCONDITIONAL = frozenset(
    {
        "graphql",
        "--paginate",
        "--slurp",
        "--jq",
        "-q",
        "--template",
        "--input",
        "--allow-escape-sequences",
        "--include",
        "-i",
        "--cache",
    }
)


def conditional_candidate(args: Sequence[str], kind: str) -> bool:
    """True for a plain REST ``GET`` that can carry ``If-None-Match``.

    ``kind`` is the read-cache classification of the same arguments.
    GraphQL, paginated/slurped and escape-sequence (log) reads keep their
    existing paths: their output is not one single-header-block response.
    """
    return (
        tuple(args[:1]) == ("api",)
        and kind == "cache"
        and not any(arg in _UNCONDITIONAL for arg in args)
    )


def cache_control(value: str) -> tuple[bool, int | None]:
    """``(no_store, max_age)`` from a Cache-Control header value."""
    no_store = False
    max_age: int | None = None
    for part in value.split(","):
        name, separator, raw = part.partition("=")
        name = name.strip().lower()
        if name == "no-store":
            no_store = True
        elif name == "max-age" and separator:
            try:
                max_age = max(0, int(raw.strip().strip('"')))
            except ValueError:
                pass
    return no_store, max_age


def hosts_secret(env: Mapping[str, str]) -> str:
    """The credential text in the ``gh`` hosts file for ``env``, or ``""``."""
    home = Path(env.get("HOME") or Path.home())
    xdg = env.get("XDG_CONFIG_HOME")
    candidates = [
        env.get("GH_CONFIG_DIR"),
        str(Path(xdg) / "gh") if xdg else "",
        str(home / ".config" / "gh"),
        str(home / "Library" / "Application Support" / "gh"),
    ]
    for folder in candidates:
        if not folder:
            continue
        try:
            return (Path(folder) / "hosts.yml").read_text(encoding="utf-8").strip()
        except OSError:
            continue
    return ""


COUNTERS_FILE = "conditional-counters.json"

# Retained hourly history: the current UTC hour plus the 23 before it, so
# the counters file holds at most this many small bucket objects however
# long the cumulative counters run.
BUCKET_HOURS = 24
_HOUR_FORMAT = "%Y-%m-%dT%H:00:00Z"


@dataclass(frozen=True)
class HourBucket:
    """Conditional requests/hits recorded inside one UTC hour."""

    hour: str  # hour floor, e.g. "2026-12-15T07:00:00Z"
    requests: int
    hits: int

    def to_dict(self) -> dict[str, int | str]:
        return asdict(self)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _hour_key(moment: datetime) -> str:
    return _utc(moment).replace(minute=0, second=0, microsecond=0).strftime(_HOUR_FORMAT)


def _parse_hour(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _HOUR_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _read_payload(directory: Path) -> dict[str, object]:
    try:
        raw = json.loads((directory / COUNTERS_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _buckets_from(payload: dict[str, object]) -> list[HourBucket]:
    """Defensively parsed buckets: malformed entries are skipped, never fatal."""
    raw = payload.get("buckets")
    if not isinstance(raw, list):
        return []
    by_hour: dict[str, HourBucket] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        moment = _parse_hour(entry.get("hour"))
        if moment is None:
            continue
        hour = moment.strftime(_HOUR_FORMAT)
        by_hour[hour] = HourBucket(hour, _count(entry.get("requests")), _count(entry.get("hits")))
    return [by_hour[hour] for hour in sorted(by_hour)]


def _prune_buckets(buckets: list[HourBucket], moment: datetime) -> list[HourBucket]:
    """Keep the retained window ending at ``moment``'s hour, newest last."""
    start = _utc(moment).replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=BUCKET_HOURS - 1
    )
    kept = [
        bucket
        for bucket in buckets
        if (parsed := _parse_hour(bucket.hour)) is not None and parsed >= start
    ]
    return kept[-BUCKET_HOURS:]


def read_counters(directory: Path) -> dict[str, int]:
    """Persisted conditional requests/hits in ``directory``; absent/corrupt is zero.

    Reporting must never fail a command: a missing file, unparseable JSON, a
    non-object payload, or a non-integer/negative field all read as zero for
    the affected counter.
    """
    raw = _read_payload(directory)
    return {"requests": _count(raw.get("requests")), "hits": _count(raw.get("hits"))}


def read_hourly_buckets(directory: Path, moment: datetime) -> list[HourBucket]:
    """Recorded hourly buckets inside the retained window ending at ``moment``.

    A cumulative-only file written before buckets existed reads as no
    history (``[]``), never as fabricated buckets.
    """
    return _prune_buckets(_buckets_from(_read_payload(directory)), moment)


def hourly_figures(buckets: Sequence[HourBucket], moment: datetime) -> dict[str, object]:
    """Current-hour and trailing-window figures honestly derived from buckets.

    With no buckets inside the retained window every figure is ``None``
    (absent history); a present history with no bucket for the current hour
    honestly reads zero for that hour.
    """
    window = _prune_buckets(list(buckets), moment)
    if not window:
        return {"current_hour": None, "trailing_24h": None, "hourly_since": None}
    current = next((bucket for bucket in window if bucket.hour == _hour_key(moment)), None)
    return {
        "current_hour": {
            "requests": current.requests if current else 0,
            "hits": current.hits if current else 0,
        },
        "trailing_24h": {
            "requests": sum(bucket.requests for bucket in window),
            "hits": sum(bucket.hits for bucket in window),
        },
        "hourly_since": window[0].hour,
    }


def record_counters(
    directory: Path,
    *,
    requests: int = 0,
    hits: int = 0,
    lock: Callable[[], AbstractContextManager[None]],
    atomic: Callable[[Path, bytes], None],
    now: datetime | None = None,
) -> None:
    """Add to the persisted counters under the caller's lock + atomic replace.

    The read-modify-write runs inside ``lock()`` (the read cache's existing
    flock discipline), so concurrent processes and doctor's per-clone
    threads serialize on it and cannot lose an increment. The cumulative
    ``requests``/``hits`` keys keep their original shape; ``buckets`` adds
    the per-hour ring (at most ``BUCKET_HOURS`` entries) beside them, and
    files written before buckets existed simply gain the key on their next
    increment. Counting failures are swallowed: accounting must never fail
    a read.
    """
    moment = _utc(now) if now is not None else datetime.now(UTC)
    try:
        with lock():
            payload = _read_payload(directory)
            counts: dict[str, object] = {
                "requests": _count(payload.get("requests")) + requests,
                "hits": _count(payload.get("hits")) + hits,
            }
            buckets = _prune_buckets(_buckets_from(payload), moment)
            if requests or hits:
                hour = _hour_key(moment)
                buckets = [
                    HourBucket(
                        bucket.hour,
                        bucket.requests + (requests if bucket.hour == hour else 0),
                        bucket.hits + (hits if bucket.hour == hour else 0),
                    )
                    if bucket.hour == hour
                    else bucket
                    for bucket in buckets
                ]
                if hour not in {bucket.hour for bucket in buckets}:
                    buckets.append(HourBucket(hour, requests, hits))
                buckets = _prune_buckets(buckets, moment)
            counts["buckets"] = [bucket.to_dict() for bucket in buckets]
            atomic(directory / COUNTERS_FILE, json.dumps(counts).encode("utf-8"))
    except OSError:
        pass
