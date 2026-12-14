#!/usr/bin/env python3
"""Disarm GitHub auto-merge on factory PRs: the factory owns every landing.

The factory never arms auto-merge. Every merge is an immediate, guarded merge
under the serialized claim on main's exact SHA, and the ready-merge drain
validates a combined tree before it lands anything. GitHub auto-merge instead
fires on GitHub's own check state, ignores factory labels, and can land a PR
that was ready when the request was armed but is now blocked,
migration-wait, changes-requested, parked, or simply based on an older main.
That is how an unreviewed landed tree reached an adopter's main. Any attached
auto-merge request on a factory PR is therefore not a factory route and is
disabled before the drain reads candidates or merges anything; the factory
re-merges immediately when its own gates pass.

``HOLD_LABELS`` is the one list of labels that mean "do not land this now".
The review controller imports it so a direct worker merge refuses the same
states the drain refuses.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Sequence

HOLD_LABELS = frozenset(
    {
        "factory:blocked",
        "factory:migration-wait",
        "factory:changes-requested",
        "factory:parked",
        "needs-human",
        "do-not-merge",
        "security-review",
        "ralph-status:blocked",
    }
)

DISABLE_AUTO_MERGE = (
    "mutation($pullRequestId: ID!) {"
    " disablePullRequestAutoMerge(input: {pullRequestId: $pullRequestId})"
    " { clientMutationId } }"
)


def hold_labels(labels: Iterable[str]) -> list[str]:
    """The hold labels present, sorted for a stable reason string."""
    return sorted(set(labels) & HOLD_LABELS)


def is_factory_pr(labels: Iterable[str], head_ref: str = "") -> bool:
    """Whether this PR belongs to the factory (label or canonical branch)."""
    names = set(labels)
    return (
        "factory" in names
        or any(name.startswith("factory:") for name in names)
        or head_ref.startswith("factory/")
    )


def auto_merge_disarm_reason(
    labels: Iterable[str], auto_merge: object, head_ref: str = ""
) -> str | None:
    """Why an attached auto-merge request must be disabled, or ``None``.

    ``auto_merge`` is the PR's auto-merge object from REST/GraphQL (falsy when
    no request is attached). A factory PR never keeps one: the drain performs
    its own immediate merge, so an unattended request can only bypass it.
    """
    if not auto_merge:
        return None
    names = set(labels)
    if not is_factory_pr(names, head_ref):
        return None
    held = hold_labels(names)
    if held:
        return "hold labels present: " + ", ".join(held)
    if "factory:ready" not in names:
        return "factory:ready is not present"
    return "the factory lands immediately under its own gates; unattended auto-merge is not a route"


def _gh(args: Sequence[str]) -> str:
    proc = subprocess.run(["gh", *args], text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return proc.stdout


def compare_contains_base(status: object) -> bool:
    """Whether GitHub's compare status proves the base is inside the head.

    The status is head-relative: ``ahead`` means the head has commits the base
    does not (so the base is contained), ``identical`` is the same commit, and
    ``behind``/``diverged`` mean the head lacks the base. Exact-head CI is only
    landed-tree evidence in the first two cases.
    """
    if status not in {"ahead", "behind", "diverged", "identical"}:
        raise ValueError(f"unexpected compare status: {status!r}")
    return status in {"ahead", "identical"}


def head_contains_main(repo: str, main: str, head: str, gh=_gh) -> bool:
    """Whether the PR head already contains current main."""
    out = gh(["api", f"repos/{repo}/compare/{main}...{head}"])
    payload = json.loads(out) if out.strip() else None
    if not isinstance(payload, dict):
        raise ValueError("compare response must be an object")
    return compare_contains_base(payload.get("status"))


def open_pulls(repo: str, gh=_gh) -> list[dict[str, object]]:
    """Open PRs with the fields the disarm decision reads, bounded per page."""
    out = gh(
        [
            "api",
            "--paginate",
            f"repos/{repo}/pulls?state=open&per_page=100",
            "--jq",
            ".[] | {number, node_id, head_ref: .head.ref, "
            "labels: [.labels[].name], auto_merge: (.auto_merge != null)}",
        ]
    )
    rows: list[dict[str, object]] = []
    for line in out.splitlines():
        line = line.strip()
        if line:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("pull request row must be an object")
            rows.append(value)
    return rows


def disarm(repo: str, gh=_gh) -> dict[str, object]:
    """Disable every attached auto-merge request on open factory PRs."""
    disarmed: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    for row in open_pulls(repo, gh=gh):
        labels = row.get("labels")
        reason = auto_merge_disarm_reason(
            [str(label) for label in labels] if isinstance(labels, list) else [],
            row.get("auto_merge"),
            str(row.get("head_ref") or ""),
        )
        if reason is None:
            continue
        number = int(str(row.get("number")))
        node_id = str(row.get("node_id") or "")
        if not node_id:
            errors.append({"pr": number, "error": "pull request has no node id"})
            continue
        try:
            gh(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={DISABLE_AUTO_MERGE}",
                    "-f",
                    f"pullRequestId={node_id}",
                ]
            )
        except RuntimeError as exc:
            errors.append({"pr": number, "error": str(exc)})
            continue
        disarmed.append({"pr": number, "reason": reason})
    return {"disarmed": disarmed, "errors": errors}


def hold_state(repo: str, pr: int, gh=_gh) -> dict[str, object]:
    """The live hold labels of one PR, read at merge time.

    A candidate list and a merge-preview probe can be many minutes old, so a
    hold applied meanwhile is visible only by re-reading the labels right
    before the merge. Callers must treat a failed read as "do not merge".
    """
    out = gh(["api", f"repos/{repo}/pulls/{pr}", "--jq", "[.labels[].name]"])
    payload = json.loads(out) if out.strip() else None
    if not isinstance(payload, list):
        raise ValueError("pull request labels must be a list")
    return {"held": hold_labels(str(label) for label in payload)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("disarm")
    command.add_argument("--repo", required=True)
    contains = sub.add_parser("base-contains")
    contains.add_argument("--repo", required=True)
    contains.add_argument("--main", required=True)
    contains.add_argument("--head", required=True)
    holds = sub.add_parser("holds")
    holds.add_argument("--repo", required=True)
    holds.add_argument("--pr", required=True, type=int)
    args = parser.parse_args(argv)
    if args.command == "disarm":
        result = disarm(args.repo)
        errors = result.get("errors") or []
        code = 1 if errors else 0
    elif args.command == "base-contains":
        try:
            result = {"contains": head_contains_main(args.repo, args.main, args.head)}
            code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"contains": False, "error": str(exc)}
            code = 1
    elif args.command == "holds":
        try:
            result = hold_state(args.repo, args.pr)
            code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"held": [], "error": str(exc)}
            code = 1
    else:  # pragma: no cover - argparse rejects unknown commands
        parser.error(f"unsupported command: {args.command}")
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
