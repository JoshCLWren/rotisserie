"""Check both drain credential budgets without spending a merge or inventory request."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path


class BudgetUnavailable(ValueError):
    """No trustworthy budget evidence was available."""


def inspect_resources(role: str, response: dict) -> tuple[list[str], bool]:
    """A REST balance for one installation says nothing about another or GraphQL."""
    rows = response.get("resources")
    if not isinstance(rows, dict):
        raise BudgetUnavailable(f"{role}: missing GitHub rate-limit resources")
    lines = []
    available = True
    for kind in ("core", "graphql"):
        row = rows.get(kind)
        if not isinstance(row, dict):
            raise BudgetUnavailable(f"{role}: missing {kind} budget")
        remaining, reset = row.get("remaining"), row.get("reset")
        if type(remaining) is not int or remaining < 0 or type(reset) is not int or reset <= 0:
            raise BudgetUnavailable(f"{role}: invalid {kind} budget")
        until = datetime.fromtimestamp(reset, UTC).isoformat()
        lines.append(f"{role}.{kind}: {remaining} remaining; reset {until}")
        available = available and remaining > 0
    return lines, available


def check(env: Mapping[str, str], run=subprocess.run) -> tuple[list[str], bool]:
    roles = [("workflow", "GH_TOKEN")]
    if env.get("READ_TOKEN"):
        roles.append(("reader", "READ_TOKEN"))
    lines = []
    available = True
    for role, variable in roles:
        token = env.get(variable)
        if not token:
            raise BudgetUnavailable(f"{role}: credential unavailable")
        try:
            # Do not go through the metering shim: rate_limit normally queries
            # the workflow bucket even for bulk reads charged to the reader.
            result = run(
                [env["FACTORY_REAL_GH"], "api", "rate_limit"],
                env={**env, "GH_TOKEN": token},
                capture_output=True, text=True, timeout=15, check=True,
            )
            data = json.loads(result.stdout)
            if not isinstance(data, dict):
                raise ValueError
            report, ok = inspect_resources(role, data)
        except (OSError, ValueError, OverflowError, KeyError, subprocess.SubprocessError) as exc:
            raise BudgetUnavailable(f"{role}: could not verify REST and GraphQL budgets") from exc
        lines.extend(report)
        available = available and ok
    return lines, available


def main() -> int:
    try:
        lines, ok = check(os.environ)
    except BudgetUnavailable as exc:
        lines, ok = [str(exc)], False
    if not ok:
        lines.append("Merge drain deferred before inventory or merge; retry on the existing timer.")
    message = "\n".join(lines)
    print(message)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as out:
            print("### Merge drain API budgets\n\n" + message + "\n", file=out)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
