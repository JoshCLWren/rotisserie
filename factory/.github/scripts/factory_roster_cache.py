"""Pass-scoped sharing of raw advisory store rows inside one roster step.

The dispatcher runs one ``assign`` process per worker, so an in-process memo
cannot span a roster pass. When the trusted roster step exports a cache path
in its private temp directory, the first worker publishes raw rows and later
workers reuse them for at most :data:`TTL_SECONDS`. Callers always recompute
their own filtering (exact head and stage, deadlines, windows, exemptions)
from the raw rows; expiry is rechecked against the caller's clock, so a
cached row never outlives the condition that made it relevant. Nothing here
caches a decision: leases, claims, budgets, WIP, eligibility and park
release paths never load through this module. Without the env var every
call reads the store live, exactly as before.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

TTL_SECONDS = 60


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
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _publish(cache: Path, envelope: dict[str, Any]) -> None:
    # No artifacts, database writes or inter-job sharing. Failures fall back
    # to normal live reads; never cache a failed read as an empty result.
    staging = cache.with_name(f"{cache.name}.tmp{os.getpid()}")
    try:
        staging.write_text(json.dumps(envelope))
        staging.replace(cache)
    except (OSError, ValueError, TypeError):
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
