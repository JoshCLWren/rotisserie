"""One plain sentence from an item's labels, behind ``baste disposition``.

The sentence has fixed-order fragments: who holds it, what step the labels
say it is on, label-signalled blockers, and the next step those labels imply.
Every claim is phrased as what the labels say. Conflicts with main and red
checks cannot be known from labels and are never invented here; the one
exception is ``factory:merge-conflict``, which is itself a label.

For a PR, the caller may also pass GitHub's formal review decision. When the
``factory:approved`` label is present but no formal APPROVED review exists on
the current commit, the sentence says so plainly: the label alone never
merges a PR. Read-only; nothing here writes.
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
    "factory:building": "a worker is building it",
    "factory:review": "it awaits review of its current commit",
    "factory:changes-requested": "review findings wait to be repaired",
    "factory:ci": "review passed and the required checks are being run",
    "factory:ready": "every required check has passed and it is ready to merge",
}
_STAGE_NEXT = {
    "factory:building": "next, the worker holding it finishes the work and pushes it",
    "factory:review": "next, a reviewer who did not write it reviews the current commit",
    "factory:changes-requested": "next, a worker repairs the review findings",
    "factory:ci": "next, the required checks must pass, and a failure gets a repair worker",
    "factory:ready": "next, the serialized merge runner merges it",
}

_NOUNS = {"pr": "pull request", "issue": "issue", "item": "item"}


def _agent(names: set[str]) -> str:
    found = sorted(
        name.removeprefix("agent:") for name in names if name.startswith("agent:") and len(name) > 6
    )
    return found[0] if found else ""


def _owner(names: set[str]) -> str:
    """'claimed by …', 'unclaimed', or what the labels can honestly say."""
    agent = _agent(names)
    if agent:
        return f"it is claimed by outside agent {agent}"
    workers = sorted(name for name in names if _WORKER.fullmatch(name))
    if workers:
        return f"it is claimed by factory worker {workers[0].split(':', 1)[1]}"
    if "factory:local" in names:
        return "it is claimed by the local factory session"
    if "factory:claimed" in names:
        return "a claim is held (the status comment names who)"
    if "factory:unowned" in names:
        return (
            "it is unclaimed and offered for an outside claim"
            if "factory:available" in names
            else "it is unclaimed"
        )
    if "factory:available" in names:
        return "it is offered for an outside claim"
    return "no label says who holds it"


def _stage(names: set[str]) -> str:
    for label in _STAGE_ORDER:
        if label in names:
            return _STAGE_TEXT[label]
    return "no stage label says what step it is on"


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
        found.append(
            "it is parked (deliberately paused until a new commit, an owner override, or a claim)"
        )
    blocked = sorted(names & set(_BLOCKING))
    if blocked:
        verb = "is" if len(blocked) == 1 else "are"
        found.append(f"it is blocked while {', '.join(blocked)} {verb} on")
    if names & set(_SPLIT):
        found.append("its labels say it is too large for one task and waits to be split")
    if "factory:cooling" in names:
        found.append("it is cooling down, so no worker goes to it until the pause ends")
    if "factory:merge-conflict" in names:
        found.append("a label says it conflicts with main")
    if "factory:gate-rejected" in names:
        found.append("the acceptance check rejected the review evidence at its current commit")
    if "factory:migration-wait" in names:
        found.append("another PR in the same migration family must finish first")
    if "factory:claim-rejected" in names:
        found.append("the last claim request was refused")
    if "factory:duplicate" in names:
        found.append("another open PR delivers the same issue")
    return found


def _next(names: set[str]) -> str:
    agent = _agent(names)
    if agent:
        return f"next, outside agent {agent} does the work and the factory sends it no worker"
    if "factory:migration-wait" in names:
        return "next, it waits for that PR to finish"
    if names & set(_BLOCKING):
        return "next, nothing happens until a person clears the blocker"
    workers = sorted(name for name in names if _WORKER.fullmatch(name))
    if workers or "factory:local" in names:
        return "next, the holder finishes this step"
    if "factory:claimed" in names:
        return "next, the claimant holds the next step"
    if "factory:parked" in names and not _held(names):
        return "next, it stays paused until a new commit, an owner override, or a claim"
    if names & set(_SPLIT):
        return "next, the factory splits it into smaller tasks"
    if "factory:cooling" in names:
        return "next, it waits out the pause"
    if "factory:merge-conflict" in names:
        return "next, a worker resolves the conflict with main"
    stage = next((label for label in _STAGE_ORDER if label in names), None)
    if stage is not None:
        return _STAGE_NEXT[stage]
    return "next, the labels alone do not say what happens next"


def _approved(names: set[str], review_decision: str | None) -> str:
    if "factory:approved" not in names:
        return ""
    if review_decision == "APPROVED":
        return "the approved label matches a formal APPROVED review on the current commit"
    if review_decision is not None:
        return (
            "warning: the labels say approved, but no formal review approval exists "
            "on the current commit — the label alone never merges it"
        )
    return "the approved label is only a marker and by itself never authorizes a merge"


def sentence(
    labels: Iterable[str],
    *,
    kind: str = "item",
    review_decision: str | None = None,
    closed: bool = False,
    merged: bool = False,
) -> str:
    """The one-sentence disposition of these labels. Pure; performs no fetch.

    ``review_decision`` is GitHub's formal decision ("APPROVED", …) when the
    caller fetched it, "" when GitHub reported none, or None when unknown.
    """
    noun = _NOUNS.get(kind, "item")
    if closed:
        word = "merged" if merged else "closed"
        return f"The labels say this {noun} is {word}, so the factory sends no worker to it."
    names = {str(label).strip() for label in labels if str(label).strip()}
    head = ", ".join([_owner(names), _stage(names), *_blockers(names)])
    tail = [_next(names)]
    approved = _approved(names, review_decision)
    if approved:
        tail.append(approved)
    return f"The labels say {head}; " + "; ".join(tail) + "."


def _names(item: Mapping[str, object]) -> list[str]:
    raw = item.get("labels")
    rows = raw if isinstance(raw, list) else []
    return sorted(
        str(row.get("name") if isinstance(row, Mapping) else row)
        for row in rows
        if (row.get("name") if isinstance(row, Mapping) else row)
    )


def read_sentence(github: GitHub, kind: str, number: int) -> dict[str, object]:
    """Fetch one PR's or issue's labels (and a PR's review decision) and sentence them.

    Labels on GitHub are the factory database's projection, so the ``gh`` read
    is the label source; a PR also carries its formal review decision, which
    is what makes the approved-label mismatch check possible.
    """
    if kind == "pr":
        raw = github.gh(
            "pr",
            "view",
            str(number),
            "--repo",
            github.repo,
            "--json",
            "labels,reviewDecision,state,title",
        )
        try:
            view = obj(json.loads(raw))
        except ValueError:
            raise ValueError(f"GitHub returned something unreadable for PR #{number}") from None
        labels = _names(view)
        decision = string(view, "reviewDecision")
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
        "review_decision": decision,
        "closed": closed,
        "sentence": sentence(
            labels, kind=kind, review_decision=decision, closed=closed, merged=merged
        ),
    }


def parse_labels(text: str) -> list[str]:
    """'a, b ,c' -> ['a', 'b', 'c']; empty pieces are dropped."""
    return [piece.strip() for piece in text.split(",") if piece.strip()]
