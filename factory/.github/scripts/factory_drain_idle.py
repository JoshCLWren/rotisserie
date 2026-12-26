"""Skip repeated idle-drain maintenance, never authorize a merge.

One live, fully paginated PR inventory invalidates a memo of the last completed
pass. Ready/approved pieces, migration waiters and native auto-merge always
require the full drain. Everything else is rechecked at least every 15 minutes,
including approval promotion and CI recovery. No factory store access is needed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from factory_merge_guard import is_factory_pr

MAINTENANCE_SECONDS = 15 * 60
ALWAYS_FULL = frozenset({"factory:ready", "factory:approved", "factory:migration-wait"})


def inventory(repo: str) -> list[dict]:
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{repo}/pulls?state=open&per_page=100"],
        check=True, capture_output=True, text=True, timeout=120,
    )
    pages = json.loads(result.stdout)
    if not isinstance(pages, list) or not pages or any(not isinstance(p, list) for p in pages):
        raise ValueError("incomplete open-PR inventory")
    rows = []
    for page in pages:
        for row in page:
            if not isinstance(row, dict):
                raise ValueError("invalid open-PR inventory row")
            if (
                type(row.get("number")) is not int
                or not isinstance(row.get("updated_at"), str)
                or not row["updated_at"]
                or not isinstance(row.get("head"), dict)
                or not row["head"].get("sha")
                or not row["head"].get("ref")
                or "auto_merge" not in row
                or not isinstance(row.get("labels"), list)
                or any(not isinstance(label, dict) or not label.get("name")
                       for label in row["labels"])
            ):
                raise ValueError("missing open-PR inventory fields")
            labels = [label["name"] for label in row["labels"]]
            if is_factory_pr(labels, row["head"]["ref"]):
                # Nested repository metadata changes on unrelated pushes; it
                # must not turn every idle tick into another full sweep.
                rows.append({
                    "number": row["number"], "updated_at": row["updated_at"],
                    "head": {key: row["head"][key] for key in ("sha", "ref")},
                    "base_sha": (row.get("base") or {}).get("sha"),
                    "labels": sorted(row["labels"], key=lambda label: label["name"]),
                    "auto_merge": row["auto_merge"],
                    "body": row.get("body"), "draft": row.get("draft"),
                })
    return sorted(rows, key=lambda row: row["number"])


def probe(repo: str, runtime: str, rows: list[dict], memo: Path, now: float) -> dict:
    """An idle decision can only skip work; live merge authority remains elsewhere."""
    payload = {"repo": repo, "runtime": runtime, "pulls": rows}
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    current = {"fingerprint": fingerprint, "completed_at": now}
    for row in rows:
        labels = {label["name"] for label in row["labels"]}
        if labels & ALWAYS_FULL or row["auto_merge"] is not None:
            return {**current, "run_full": True, "reason": "merge or disarm work present"}
    try:
        previous = json.loads(memo.read_text())
        completed = previous["completed_at"]
        if (
            previous["fingerprint"] == fingerprint
            and type(completed) in (int, float)
            and 0 <= now - completed < MAINTENANCE_SECONDS
        ):
            return {**current, "run_full": False, "reason": "unchanged idle queue"}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {**current, "run_full": True, "reason": "queue changed or maintenance due"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("probe", "complete"))
    args = parser.parse_args()
    memo = Path(os.environ["FACTORY_GH_READ_CACHE_DIR"]) / "drain-idle-v1.json"
    pending = Path(os.environ["RUNNER_TEMP"]) / "drain-idle-pending.json"
    if args.operation == "complete":
        # Only the workflow's successful full-pass step calls this. Saving the
        # pre-pass inventory means mutations during a pass invalidate the memo.
        memo.parent.mkdir(parents=True, exist_ok=True)
        memo.write_text(pending.read_text())
        return 0
    decision = probe(
        os.environ["GITHUB_REPOSITORY"], os.environ["FACTORY_DRAIN_RUNTIME_SHA"],
        inventory(os.environ["GITHUB_REPOSITORY"]), memo, time.time(),
    )
    pending.write_text(json.dumps(decision))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"run_full={str(decision['run_full']).lower()}", file=output)
    print(f"Merge drain: {decision['reason']}")
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
