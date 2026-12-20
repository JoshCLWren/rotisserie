"""Short plain sentences from an item's labels, behind ``baste disposition``.

The output follows a fixed order. It names the holder first. It then
names the step from the labels. It then names label blockers. It ends
with the next step. Every claim says what the labels show. Conflicts
with main come from a label only. Red checks never appear here. Labels
alone cannot show red checks.

For a PR, the caller may also pass GitHub's formal review decision.
The ``factory:approved`` label alone never merges a PR. The output
warns when the label exists without a formal APPROVED review on the
current commit. The service only reads data. It writes nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping

from rotisserie.factory_console.github import GitHub, obj, string

_WORKER = re.compile(r"^factory:[1-9][0-9]*$")
_BLOCKING = ("factory:blocked", "wontfix", "invalid", "duplicate")
_SPLIT = ("factory:needs-split", "epic", "prd", "umbrella", "tracking")
_BYPASS = ("factory:override", "factory:claimed", "factory:incident-work")

_STAGE_ORDER = (
    "factory:ready",
    "factory:ci",
    "factory:changes-requested",
    "factory:review",
    "factory:building",
)
_STAGE_TEXT = {
    "factory:building": ["A factory worker makes this item now."],
    "factory:review": ["A reviewer who did not write the code must review the current commit."],
    "factory:changes-requested": ["A reviewer requested changes to the current commit."],
    "factory:ci": [
        "A reviewer approved the current commit.",
        "The required checks now run on the current commit.",
    ],
    "factory:ready": ["All required checks passed on the current commit."],
}
_STAGE_NEXT = {
    "factory:building": ["Next, a worker finishes the work and pushes the new commit."],
    "factory:review": ["Next, a reviewer who did not write the code reviews the current commit."],
    "factory:changes-requested": ["Next, a worker repairs the review findings."],
    "factory:ci": [
        "Next, all required checks must pass.",
        "A worker repairs this item if a check fails.",
    ],
    "factory:ready": ["Next, the serialized merge runner merges this item."],
}

_NOUNS = {"pr": "pull request", "issue": "issue", "item": "item"}


def _agent(names: set[str]) -> str:
    found = sorted(
        name.removeprefix("agent:") for name in names if name.startswith("agent:") and len(name) > 6
    )
    return found[0] if found else ""


def _owner(names: set[str]) -> list[str]:
    """Sentences that name the holder, or say no label names a holder."""
    agent = _agent(names)
    if agent:
        return [f"The labels say outside agent {agent} claimed this item."]
    workers = sorted(name for name in names if _WORKER.fullmatch(name))
    if workers:
        number = workers[0].split(":", 1)[1]
        return [f"The labels say factory worker {number} claimed this item."]
    if "factory:local" in names:
        return ["The labels say the local factory session claimed this item."]
    if "factory:claimed" in names:
        return [
            "The labels say a worker claimed this item.",
            "The status comment names the worker.",
        ]
    if "factory:unowned" in names:
        sentences = ["The labels say no worker claimed this item."]
        if "factory:available" in names:
            sentences.append("Any worker can claim this item next.")
        return sentences
    if "factory:available" in names:
        return ["The labels say any worker can claim this item next."]
    return ["The labels say no label names a worker for this item."]


def _stage(names: set[str]) -> list[str]:
    for label in _STAGE_ORDER:
        if label in names:
            return list(_STAGE_TEXT[label])
    return []


def _held(names: set[str]) -> bool:
    """Whether an owner label or a bypass label is holding the next step."""
    return (
        bool(names & set(_BYPASS))
        or bool(_agent(names))
        or "factory:local" in names
        or any(_WORKER.fullmatch(name) for name in names)
    )


def _blockers(names: set[str]) -> list[str]:
    found: list[str] = []
    if "factory:parked" in names and not _held(names):
        found.append("This item is paused.")
    for label in sorted(names & set(_BLOCKING)):
        found.append(f"The label {label} blocks this item.")
    if names & set(_SPLIT):
        found.append("This item is too large for 1 task.")
    if "factory:cooling" in names:
        found.append("This item waits during a pause.")
    if "factory:merge-conflict" in names:
        found.append("A conflict with main blocks this item.")
    if "factory:gate-rejected" in names:
        found.append("The acceptance check rejected the review record for the current commit.")
    if "factory:migration-wait" in names:
        found.append("Another pull request in the same migration group must finish first.")
    if "factory:claim-rejected" in names:
        found.append("The factory refused the last claim request.")
    if "factory:duplicate" in names:
        found.append("Another open pull request delivers the same issue.")
    return found


def _next(names: set[str]) -> list[str]:
    agent = _agent(names)
    if agent:
        return [
            f"Next, outside agent {agent} does the work.",
            "The factory sends no worker to this item.",
        ]
    if "factory:migration-wait" in names:
        return ["Next, a worker finishes that pull request first."]
    if names & set(_BLOCKING):
        return ["Next, a person must remove the blocker before work starts."]
    workers = sorted(name for name in names if _WORKER.fullmatch(name))
    if workers or "factory:local" in names:
        return ["Next, the worker finishes this step."]
    if "factory:claimed" in names:
        return ["Next, the worker who claimed this item holds the next step."]
    if "factory:parked" in names and not _held(names):
        return [
            "Next, a person must add a new commit, approve an override, "
            "or claim this item before work starts."
        ]
    if names & set(_SPLIT):
        return ["Next, the factory splits this item into smaller tasks."]
    if "factory:cooling" in names:
        return ["Next, this item waits until the pause ends."]
    if "factory:merge-conflict" in names:
        return ["Next, a worker must remove the conflict with main."]
    stage = next((label for label in _STAGE_ORDER if label in names), None)
    if stage is not None:
        return list(_STAGE_NEXT[stage])
    return ["Next, the labels do not say what happens next."]


def _approved(names: set[str], review_decision: str | None) -> list[str]:
    if "factory:approved" not in names:
        return []
    if review_decision == "APPROVED":
        return [
            "The label factory:approved matches a formal APPROVED review on the current commit."
        ]
    if review_decision is not None:
        return [
            "Warning: this item has the label factory:approved.",
            "No formal review approval exists for the current commit.",
            "The label alone does not authorize a merge.",
        ]
    return [
        "The factory:approved label is only a marker.",
        "The label alone does not authorize a merge.",
    ]


def _approval_decision(github: GitHub, number: int, head: str) -> str:
    """'APPROVED' only when a formal APPROVED review matches *head*; else ''.

    A PR-wide review decision is not enough. The review's commit_id must equal
    the current head SHA, so a stale approval on a superseded head does not
    suppress the warning.
    """
    if not head:
        return ""
    raw_pages = json.loads(
        github.gh(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{github.repo}/pulls/{number}/reviews",
        )
    )
    rows: list[Mapping[str, object]] = []
    if isinstance(raw_pages, list):
        for page in raw_pages:
            if isinstance(page, list):
                rows.extend(row for row in page if isinstance(row, Mapping))
            elif isinstance(page, Mapping):
                rows.append(page)
    # Latest decisive review per author; only an APPROVED review on the
    # current head counts. A stale approval (different commit) does not.
    latest: dict[str, Mapping[str, object]] = {}
    for row in rows:
        state = string(row, "state")
        if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        user = row.get("user")
        author = string(obj(user), "login") if isinstance(user, Mapping) else ""
        latest[author or f"?{len(latest)}"] = row
    for row in latest.values():
        if string(row, "state") == "APPROVED" and string(row, "commit_id") == head:
            return "APPROVED"
    return ""


def sentence(
    labels: Iterable[str],
    *,
    kind: str = "item",
    review_decision: str | None = None,
    closed: bool = False,
    merged: bool = False,
) -> str:
    """Short plain sentences for these labels. Pure; performs no fetch.

    ``review_decision`` is GitHub's formal decision ("APPROVED", …) when the
    caller fetched it, "" when GitHub reported none, or None when unknown.
    """
    noun = _NOUNS.get(kind, "item")
    if closed:
        if merged:
            return f"The labels say this {noun} is merged."
        return f"The labels say this {noun} is closed. The factory sends no worker to this item."
    names = {str(label).strip() for label in labels if str(label).strip()}
    sentences = [
        *_owner(names),
        *_stage(names),
        *_blockers(names),
        *_next(names),
        *_approved(names, review_decision),
    ]
    return " ".join(sentences)


def _names(item: Mapping[str, object]) -> list[str]:
    raw = item.get("labels")
    rows = raw if isinstance(raw, list) else []
    return sorted(
        str(row.get("name") if isinstance(row, Mapping) else row)
        for row in rows
        if (row.get("name") if isinstance(row, Mapping) else row)
    )


def read_sentence(github: GitHub, kind: str, number: int) -> dict[str, object]:
    """Fetch one PR's or issue's labels and sentence them.

    Labels on GitHub are the factory database's projection, so the ``gh`` read
    is the label source. For a PR this also checks for a formal APPROVED
    review on the current head SHA (review commit_id == head). A stale
    approval on a superseded head does not count.
    """
    head = ""
    if kind == "pr":
        raw = github.gh(
            "pr",
            "view",
            str(number),
            "--repo",
            github.repo,
            "--json",
            "headRefOid,labels,reviewDecision,state,title",
        )
        try:
            view = obj(json.loads(raw))
        except ValueError:
            raise ValueError(f"GitHub returned something unreadable for PR #{number}") from None
        labels = _names(view)
        head = string(view, "headRefOid")
        decision = _approval_decision(github, int(number), head)
        state = string(view, "state").upper()
        closed = state in ("CLOSED", "MERGED")
        merged = state == "MERGED"
    else:
        item = github.repo_api(f"issues/{number}")
        if not isinstance(item, Mapping):
            raise ValueError(f"GitHub returned no item for #{number}")
        labels = _names(item)
        decision = None
        closed = str(item.get("state") or "").lower() == "closed"
        merged = False
    return {
        "target": f"{kind}:{number}",
        "labels": labels,
        "head": head,
        "review_decision": decision,
        "closed": closed,
        "sentence": sentence(
            labels, kind=kind, review_decision=decision, closed=closed, merged=merged
        ),
    }


def parse_labels(text: str) -> list[str]:
    """'a, b ,c' -> ['a', 'b', 'c']; empty pieces are dropped."""
    return [piece.strip() for piece in text.split(",") if piece.strip()]
