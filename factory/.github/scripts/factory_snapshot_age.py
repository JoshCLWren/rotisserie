#!/usr/bin/env python3
"""Print the age in seconds of a published snapshot's generated_at stamp.

A missing or unreadable stamp prints a very large age, so callers treat it
as stale and publish a fresh snapshot.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

UNKNOWN_AGE = 10**9


def age_seconds(generated_at: str, now: datetime | None = None) -> int:
    try:
        stamp = datetime.fromisoformat(generated_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return UNKNOWN_AGE
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return max(0, int(((now or datetime.now(UTC)) - stamp).total_seconds()))


def age_of_file(path: str, now: datetime | None = None) -> int:
    """Age in seconds of a published snapshot JSON file's generated_at stamp.

    ``counts_generated_at`` wins when present (the status job copies
    ``generated_at`` there); a missing or unreadable file is unknown age.
    """
    stamp = ""
    if path:
        import json
        from pathlib import Path

        try:
            stats = json.loads(Path(path).read_text(encoding="utf-8"))
        except OSError, ValueError:
            stats = {}
        if isinstance(stats, dict):
            stamp = str(stats.get("counts_generated_at") or stats.get("generated_at") or "")
    return age_seconds(stamp, now)


def main(argv: list[str]) -> int:
    print(age_seconds(argv[1] if len(argv) > 1 else ""))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main(sys.argv))
