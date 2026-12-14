"""Store-first track-record reads: store outcomes decide, snapshot never overrides.

Lease-first consulted semantics (``factory_lease_first``): this module
is consulted only when this process can actually read the factory
store now -- a ``FACTORY_STATE_SQLITE`` env or a Turso token file that
still exists. A lingering ``FACTORY_TURSO_URL`` after the token file
was removed (run-job advisory picks) counts as unconsulted, and the
caller falls back to the published snapshot there. Once consulted, a
failed read raises ``TrackRecordUnavailable``: pick-path callers fail
closed with no snapshot fallback, and the cooldown heat reader grants
no relief. Records are read from the store on every call: decisions
never reuse an earlier in-process read, so a store change between two
decisions in one process is honoured by the next one and no cache can
grow without bound. This module also owns the source selection
(``records_with_source``) and the snapshot fallback's age, so the pick
module never decides which source a record came from.
"""

from __future__ import annotations

import functools
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from factory_model_track_record import Record

    Parse = Callable[[object, str, datetime], dict[tuple[str, str], Record]]

FILE_ENV = "FACTORY_TRACK_RECORD_FILE"
KIND_ENV = "FACTORY_ACTION_KIND"


class TrackRecordUnavailable(ValueError):
    """The store was consulted for track records but could not be read.

    A ``ValueError`` so pick-path CLI mains fail closed like other
    selection failures; the cooldown heat reader catches it explicitly
    and grants no relief.
    """


def store_usable() -> bool:
    """Whether this process can actually read the factory store now."""
    if os.environ.get("FACTORY_STATE_SQLITE"):
        return True
    token_file = os.environ.get("FACTORY_TURSO_TOKEN_FILE", "")
    return bool(token_file) and Path(token_file).exists()


def store_records(repo: str, kind: str, parse: Parse) -> dict[tuple[str, str], Record]:
    """Per-model records aggregated from store events for ``repo``.

    Read from the store on every call -- this is a decision path, so a
    cached read could grant eligibility or cooldown relief the current
    store denies. ``parse`` is ``factory_model_track_record.parse``,
    passed in so this module never imports the pick module at module
    load.
    """
    try:
        from factory_turso_exports import export_reliability

        stats = export_reliability(repo)
    except Exception as exc:
        raise TrackRecordUnavailable(
            f"factory store track record could not be read: {type(exc).__name__}"
        ) from exc
    return parse(stats, kind, datetime.now(UTC))


@functools.lru_cache(maxsize=4)
def load_snapshot(path: str, mtime: int, kind: str, parse: Parse) -> dict[tuple[str, str], Record]:
    """Parsed published snapshot at ``path``; only the unconsulted fallback reads this."""
    try:
        stats = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return parse(stats, kind, datetime.now(UTC))


def records_with_source(
    kind: str | None, repo: str | None, parse: Parse
) -> tuple[dict[tuple[str, str], Record], str]:
    """``(records, source)``; source is ``store``, ``snapshot`` or ``none``.

    Store-first when this process can read the store and a repo is named;
    the published snapshot is only the unconsulted fallback.
    """
    wanted = os.environ.get(KIND_ENV, "") if kind is None else kind
    named = (
        repo
        or os.environ.get("FACTORY_TRACK_RECORD_REPO", "")
        or os.environ.get("GITHUB_REPOSITORY", "")
    )
    if named and store_usable():
        return store_records(named, wanted, parse), "store"
    path = os.environ.get(FILE_ENV, "")
    if not path:
        return {}, "none"
    try:
        mtime = Path(path).stat().st_mtime_ns
    except OSError:
        return {}, "none"
    return load_snapshot(path, mtime, wanted, parse), "snapshot"


def snapshot_age_seconds(now: datetime | None = None) -> int:
    """Age of the published snapshot this process falls back to, via ``age_seconds``."""
    from factory_snapshot_age import age_of_file

    return age_of_file(os.environ.get(FILE_ENV, ""), now)
