"""Check the GitHub budgets of credentials this drain will actually use."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path


class BudgetUnavailable(ValueError):
    """No trustworthy budget evidence was available."""


def inspect_resources(role: str, response: dict, kinds: tuple[str, ...]) -> tuple[list[str], bool]:
    """A REST balance for one installation says nothing about another or GraphQL."""
    rows = response.get("resources")
    if not isinstance(rows, dict):
        raise BudgetUnavailable(f"{role}: missing GitHub rate-limit resources")
    lines = []
    available = True
    for kind in kinds:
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
    workflow = env.get("GH_TOKEN")
    if not workflow:
        raise BudgetUnavailable("workflow: credential unavailable")

    core_and_graphql = ("core", "graphql")
    roles = [("workflow", workflow, core_and_graphql)]
    if reader := env.get("FACTORY_READ_TOKEN"):
        # gh pr checks is passed through the shim and uses the reader's
        # GraphQL quota even though explicit gh api graphql does not.
        roles.append(("reader", reader, core_and_graphql))
    if operator := env.get("PR_REBASE_TOKEN"):
        # Recovery approvals/dispatches and workflow-file merge fallback use
        # REST, including the recovery step's pr list through the REST shim.
        roles.append(("recovery/merge", operator, ("core",)))

    lines = []
    available = True
    budgets = {}
    for role, token, kinds in roles:
        try:
            if token not in budgets:
                # Probe the intended credential directly, never through the shim.
                result = run(
                    [env["FACTORY_REAL_GH"], "api", "rate_limit"],
                    env={**env, "GH_TOKEN": token},
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=True,
                )
                data = json.loads(result.stdout)
                if not isinstance(data, dict):
                    raise ValueError
                budgets[token] = data
            report, ok = inspect_resources(role, budgets[token], kinds)
        except BudgetUnavailable:
            raise
        except (OSError, ValueError, OverflowError, KeyError, subprocess.SubprocessError):
            # Do not print raw subprocess errors or credentials.
            raise BudgetUnavailable(f"{role}: could not verify {', '.join(kinds)} budgets") from None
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
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
