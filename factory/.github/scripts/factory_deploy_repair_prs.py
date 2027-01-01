"""Close competing repair PRs once production recovery is positively verified."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

BRANCH_ISSUE = re.compile(r"^factory/\d+-(\d+)-")
CLOSING_ISSUE = re.compile(
    r"(?i)\b(?:fix(?:e[sd]|ing)?|close[sd]?|closing|resolve[sd]?|resolving)\s+#(\d+)\b"
)
DONE_LABEL = "ralph-status:done"


def label_names(item: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, Mapping) else label
        if isinstance(name, str) and name:
            names.add(name)
    return names


def closed_labels(item: Mapping[str, Any]) -> list[str]:
    kept = {
        name
        for name in label_names(item)
        if not name.startswith(("factory:", "ralph-status:"))
    }
    return sorted(kept | {DONE_LABEL})


def _head_ref(pr: Mapping[str, Any]) -> str:
    head = pr.get("head")
    if isinstance(head, Mapping) and head.get("ref"):
        return str(head["ref"])
    return str(pr.get("headRefName") or "")


def linked_issue(pr: Mapping[str, Any]) -> int | None:
    match = BRANCH_ISSUE.match(_head_ref(pr))
    if match:
        return int(match.group(1))
    for text in (str(pr.get("body") or ""), str(pr.get("title") or "")):
        match = CLOSING_ISSUE.search(text)
        if match:
            return int(match.group(1))
    return None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def failure_window(
    incidents: Sequence[Mapping[str, Any]], run: Mapping[str, Any]
) -> tuple[datetime, datetime] | None:
    opened = [
        moment
        for incident in incidents
        if (moment := _time(incident.get("createdAt") or incident.get("created_at")))
    ]
    recovered = _time(run.get("updated_at") or run.get("updatedAt"))
    if not opened or recovered is None:
        return None
    return min(opened), recovered


def competing_pulls(
    pulls: Sequence[Mapping[str, Any]],
    incidents: Sequence[Mapping[str, Any]],
    run: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    incidents_by_number = {
        int(incident["number"])
        for incident in incidents
        if type(incident.get("number")) is int
    }
    window = failure_window(incidents, run)
    selected: list[Mapping[str, Any]] = []
    for pull in pulls:
        if not isinstance(pull, Mapping) or str(pull.get("state") or "open").lower() != "open":
            continue
        if type(pull.get("number")) is not int:
            continue
        if linked_issue(pull) in incidents_by_number:
            selected.append(pull)
            continue
        if "deploy-fix" not in label_names(pull):
            continue
        created = _time(pull.get("created_at") or pull.get("createdAt"))
        if window is None or created is None or window[0] <= created <= window[1]:
            selected.append(pull)
    return selected


def _close_pull(
    repository: str,
    pull: Mapping[str, Any],
    run: Mapping[str, Any],
    gh_json: Callable[[list[str]], object],
) -> int:
    number = int(pull["number"])
    comment = (
        f"Production recovery verified by {run.get('html_url')}: actual deployment "
        "and both production smoke checks passed. This competing repair PR is "
        "superseded and closed; its branch and commits are preserved."
    )
    gh_json([
        "api", "--method", "POST",
        f"repos/{repository}/issues/{number}/comments",
        "-f", f"body={comment}",
    ])
    try:
        gh_json([
            "api", "--method", "PATCH",
            f"repos/{repository}/pulls/{number}",
            "-f", "state=closed",
        ])
    except Exception as exc:  # noqa: BLE001 - tolerate a concurrent closure
        message = str(exc).lower()
        if "already closed" not in message and "is closed" not in message:
            raise
    labels = closed_labels(pull)
    gh_json([
        "api", "--method", "PUT",
        f"repos/{repository}/issues/{number}/labels",
        *[argument for label in labels for argument in ("-f", f"labels[]={label}")],
    ])
    return number


def close_competing_prs(
    repository: str,
    run: Mapping[str, Any],
    incidents: Sequence[Mapping[str, Any]],
    gh_json: Callable[[list[str]], object],
) -> list[int]:
    """Close open repair PRs linked to the incident or opened in the failure window."""
    payload = gh_json([
        "api", f"repos/{repository}/pulls?state=open&per_page=100"
    ])
    if not isinstance(payload, list) or any(not isinstance(row, Mapping) for row in payload):
        return []
    closed: list[int] = []
    for pull in competing_pulls(payload, incidents, run):
        closed.append(_close_pull(repository, pull, run, gh_json))
    return closed
