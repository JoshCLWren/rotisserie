#!/usr/bin/env python3
"""Close open pull requests whose branch has no diff against its base.

Runs on the dispatcher's normal reconciliation cadence, so a pull request that
becomes empty after the base catches up or after later commits leave no net
change is closed too. It never closes a pull request with any changed file and
never touches issues. Closing preserves the branch and its commits.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any


class GitHubError(RuntimeError):
    """A GitHub read or write failed."""


def gh(args: list[str], *, payload: object | None = None) -> str:
    command = ["gh", *args]
    result = subprocess.run(
        command,
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        message = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"gh {' '.join(args[:2])} failed"
        )
        raise GitHubError(message)
    return result.stdout


def gh_json(args: list[str], *, payload: object | None = None) -> Any:
    output = gh(args, payload=payload)
    return json.loads(output) if output.strip() else None


def list_open_pulls(repo: str) -> list[Mapping[str, Any]]:
    """Read the complete open pull request inventory, following REST paging."""
    pages = gh_json([
        "api", "--paginate", "--slurp",
        f"repos/{repo}/pulls?state=open&per_page=100",
    ])
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise GitHubError("open pull request listing was not a page list")
    rows: list[Mapping[str, Any]] = []
    for page in pages:
        if any(not isinstance(row, Mapping) for row in page):
            raise GitHubError("open pull request listing contained a malformed row")
        rows.extend(page)
    return rows


def _is_open(pull: Mapping[str, Any]) -> bool:
    return str(pull.get("state") or "open").lower() == "open"


def _changes(pull: Mapping[str, Any]) -> object:
    if "changed_files" in pull:
        return pull["changed_files"]
    return pull.get("changedFiles")


def read_pull(repo: str, number: int) -> Mapping[str, Any]:
    detail = gh_json(["api", f"repos/{repo}/pulls/{number}"])
    if not isinstance(detail, Mapping):
        raise GitHubError(f"pull request #{number} response was not an object")
    return detail


def read_files(repo: str, number: int) -> list[Mapping[str, Any]]:
    files = gh_json(["api", f"repos/{repo}/pulls/{number}/files?per_page=100"])
    if not isinstance(files, list) or any(not isinstance(row, Mapping) for row in files):
        raise GitHubError(f"pull request #{number} files response was not an object list")
    return list(files)


def _base_name(detail: Mapping[str, Any]) -> str:
    base = detail.get("base")
    if isinstance(base, Mapping) and base.get("ref"):
        return str(base["ref"])
    return str(detail.get("baseRefName") or "base")


def empty_diff(repo: str, number: int) -> dict[str, Any]:
    """Revalidate one candidate from fresh state before any close."""
    detail = read_pull(repo, number)
    if str(detail.get("state") or "").lower() != "open":
        return {"status": "already-closed"}
    changed = _changes(detail)
    if changed is not None and (type(changed) is not int or changed != 0):
        return {"status": "has-diff"}
    files = read_files(repo, number)
    if files:
        return {"status": "has-diff"}
    return {"status": "empty", "base": _base_name(detail)}


def close_comment(base: str) -> str:
    return (
        f"Closing: this pull request has no diff against its base (`{base}`) — "
        "there is no diff to review or merge. It is removed from review and merge "
        "queues and active factory matching. Its branch, worktree and commits are "
        "preserved."
    )


def _already_closed(error: Exception) -> bool:
    message = str(error).lower()
    return "already closed" in message or "is closed" in message


def close_pull(repo: str, number: int, base: str) -> str:
    """Close one proven-empty PR with a clear comment; tolerate a prior close."""
    try:
        gh([
            "pr", "close", str(number), "--repo", repo,
            "--comment", close_comment(base),
        ])
    except GitHubError as exc:
        if _already_closed(exc):
            return "already-closed"
        try:
            detail = read_pull(repo, number)
        except GitHubError:
            raise exc from None
        if str(detail.get("state") or "").lower() == "closed":
            return "already-closed"
        raise
    return "closed"


def reconcile(repo: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Close every open PR proven to have zero changed files against its base."""
    closed: list[int] = []
    already_closed: list[int] = []
    would_close: list[int] = []
    errors: list[dict[str, Any]] = []
    for pull in list_open_pulls(repo):
        number = pull.get("number")
        if type(number) is not int:
            continue
        if not _is_open(pull):
            already_closed.append(number)
            continue
        listed = _changes(pull)
        if listed is not None and (type(listed) is not int or listed != 0):
            continue
        try:
            decision = empty_diff(repo, number)
        except GitHubError as exc:
            errors.append({"pr": number, "error": str(exc)})
            continue
        if decision["status"] == "already-closed":
            already_closed.append(number)
            continue
        if decision["status"] != "empty":
            continue
        if dry_run:
            would_close.append(number)
            continue
        try:
            status = close_pull(repo, number, str(decision["base"]))
        except GitHubError as exc:
            errors.append({"pr": number, "error": str(exc)})
            continue
        if status == "already-closed":
            already_closed.append(number)
        else:
            closed.append(number)
    result: dict[str, Any] = {
        "closed": closed,
        "already_closed": sorted(set(already_closed)),
        "errors": errors,
    }
    if dry_run:
        result["would_close"] = would_close
    return result


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("reconcile",))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("reconcile requires --repo or GITHUB_REPOSITORY")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = reconcile(args.repo, dry_run=args.dry_run)
    except GitHubError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
