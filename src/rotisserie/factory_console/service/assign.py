"""Hand one issue or pull request to an outside agent, and list who holds what.

``assign`` adds the agent's own ``agent:NAME`` label, which asks for a claim in the
factory database, so factory workers stay off the item. Then it posts the agent's
task. ``finish`` removes the label again, which ends the claim.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from urllib.parse import quote

from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    items,
    label_names,
    obj,
    string,
    timestamp,
)
from rotisserie.factory_console.service import assign_task, claimops, handoff_receipt
from rotisserie.factory_console.tracker import Clock

PREFIX = "agent:"
AGENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,38}$")
COLOR = "5319e7"
DESCRIPTION = "Held by an outside agent (baste assign); baste finish releases it"
MARKER = "<!-- rotisserie-agent-task:v1 agent={agent} task={digest} -->"
HELD = frozenset({"reserved", "already-held", "requested"})
# The only answers that prove an earlier agent's claim is over, or never existed.
ENDED = frozenset({"released", "no-label-claim", "not-claimed"})


@dataclass(frozen=True)
class Assignment:
    target: str
    title: str
    agent: str
    since: str
    url: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def check_agent(name: str) -> str:
    agent = name.removeprefix(PREFIX).strip().lower()
    if not AGENT.fullmatch(agent):
        raise ValueError(
            "--agent must be a short name of letters, digits, '.', '_' or '-' (e.g. claude)"
        )
    return agent


def _labels(github: GitHub, number: int) -> set[str]:
    return label_names(obj(github.repo_api(f"issues/{number}")))


def _ensure_label(github: GitHub, name: str) -> bool:
    try:
        github.repo_api(f"labels/{quote(name, safe='')}")
        return False
    except GitHubNotFoundError:
        github.repo_api(
            "labels",
            method="POST",
            fields={"name": name, "color": COLOR, "description": DESCRIPTION},
        )
        return True


def agent_labels(github: GitHub, number: int) -> list[str]:
    return sorted(name for name in _labels(github, number) if name.startswith(PREFIX))


def claim_shown(github: GitHub, number: int) -> str:
    """The label whose removal ends the item's claim: ``factory:claimed`` or the agent's own."""
    present = _labels(github, number)
    agents = sorted(name for name in present if name.startswith(PREFIX))
    return claimops.CLAIMED if claimops.CLAIMED in present or not agents else agents[0]


def remove_agent_labels(github: GitHub, number: int) -> list[str]:
    removed = []
    for name in agent_labels(github, number):
        try:
            github.repo_api(f"issues/{number}/labels/{quote(name, safe='')}", method="DELETE")
        except GitHubNotFoundError:
            continue
        removed.append(name)
    return removed


COMMENTS = "comments(last:100){nodes{body url}}"
RECENT = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issueOrPullRequest(number:$number){... on Issue{" + COMMENTS + "}"
    "... on PullRequest{" + COMMENTS + "}}}}"
)


def _posted(github: GitHub, number: int, marker: str) -> str:
    """The newest comments, since factory PRs carry hundreds of bot comments."""
    owner, name = github.repo.split("/", 1)
    raw = github.gh(
        "api", "graphql", "-f", f"query={RECENT}",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
    )  # fmt: skip
    try:
        found = json.loads(raw)
    except ValueError:
        return ""
    node = obj(obj(obj(obj(found).get("data")).get("repository")).get("issueOrPullRequest"))
    for row in items(obj(node.get("comments")), "nodes"):
        if marker in string(row, "body"):
            return string(row, "url")
    return ""


def assign(
    github: GitHub,
    clock: Clock,
    target: str,
    agent: str,
    *,
    task: str = "",
    kind: str = "",
    wait: bool = True,
    timeout: float = claimops.ANSWER_TIMEOUT,
) -> dict[str, object]:
    """Claim under the agent's label, then brief. No task is posted on a refused claim."""
    _, number = claimops.parse_target(target)
    agent = check_agent(agent)
    chosen = (kind or "custom") if task.strip() else (kind or assign_task.kind_for(github, target))
    label = PREFIX + agent
    others = [name for name in agent_labels(github, number) if name != label]
    if others and not wait:
        # Without the answer nobody knows that the earlier claim ended.
        reason = f"{', '.join(others)} is on it; assign without --no-wait to replace that agent"
        return {"target": target, "agent": agent, "status": "refused", "reason": reason}
    created = _ensure_label(github, label)
    replaced = []
    for old in others:
        # The earlier agent's claim must end first: one item has one claim.
        ended = claimops.finish(github, clock, target, label=old, wait=wait, timeout=timeout)
        if ended.get("status") not in ENDED:
            claimops.add_label(github, number, old)  # its claim may still stand: keep showing it
            why = ended.get("reason") or ended.get("status") or "the factory gave no answer"
            reason = f"{old} may still hold it: {why}"
            return {"target": target, "agent": agent, "status": "refused", "reason": reason}
        replaced.append(old)
    answer = claimops.claim(github, clock, target, label=label, wait=wait, timeout=timeout)
    status = str(answer.get("status") or "unknown")
    data: dict[str, object] = {
        "target": target,
        "agent": agent,
        "label": label,
        "label_created": created,
        "replaced": replaced,
        "claim": answer,
        "status": status,
    }
    if status not in HELD:
        reason = str(answer.get("reason") or status)
        if label in _labels(github, number):
            # A late answer can still grant it, so say how to end it.
            reason += f"; {label} is still on it, so end it with 'baste finish {target}'"
        return {**data, "status": "refused", "reason": reason}
    held = str(answer.get("target") or target)
    if held != target:
        # The agent's claim on the linked issue covers this pull request, and only
        # finishing that claim ends it, so a task here would name the wrong item.
        reason = f"{agent} already holds {held}, which covers {target}; use {held} instead"
        return {**data, "status": "refused", "reason": reason}
    if task.strip():
        data["kind"] = chosen
    else:
        data["kind"], task = assign_task.build(github, target, chosen)
    # Only the controller's answer grants the claim; a label alone is a request.
    granted = status != "requested"
    receipt: list[str] = []
    if granted:
        receipt = _accept(github, target, agent, data)
        if data.get("status") == "refused":
            return data
    digest = hashlib.sha256(task.strip().encode()).hexdigest()[:12]
    marker = MARKER.format(agent=agent, digest=digest)
    existing = _posted(github, number, marker)
    if existing:
        data["comment_url"], data["comment"] = existing, "already posted"
    else:
        body = assign_task.comment(
            target, agent, task, marker, granted=granted, kind=str(data.get("kind") or "")
        )
        if receipt:
            body += "\n\n" + "\n".join(receipt)
        posted = obj(
            github.repo_api(f"issues/{number}/comments", method="POST", fields={"body": body})
        )
        data["comment_url"], data["comment"] = string(posted, "html_url"), "posted"
    data["task"] = task
    data["status"] = "assigned" if granted else "requested"
    return data


def _accept(github: GitHub, target: str, agent: str, data: dict[str, object]) -> list[str]:
    """Record the accept in ``data`` and return its receipt lines; a rejection refuses."""
    _, number = claimops.parse_target(target)
    # Reread the owner state before recording the manual accept: the labels and
    # the open pull request's head are what this receipt claims, not the request.
    fresh = obj(github.repo_api(f"issues/{number}"))
    head = ""
    if target.startswith("pr:"):
        head = string(obj(obj(github.repo_api(f"pulls/{number}")).get("head")), "sha")
    store_error = ""
    try:
        from rotisserie.factory_console.service import external

        external.holder(github, number)
    except Exception as exc:  # noqa: BLE001 - unknown store is recorded, never inferred free
        store_error = type(exc).__name__
    accept = handoff_receipt.accept_manual(
        target=target,
        worker=agent,
        labels=label_names(fresh),
        head=head,
        store_error=store_error,
    )
    data["accept"] = accept.as_dict()
    if accept.state == handoff_receipt.REJECTED:
        # The claim was granted, so say how to end it; no task goes out on a disputed item.
        reason = "; ".join(accept.blockers) + f"; end the claim with 'baste finish {target}'"
        data.update(status="refused", reason=reason)
    return handoff_receipt.receipt_lines(accept)


EVENTS = (
    "timelineItems(last:50,itemTypes:[LABELED_EVENT])"
    "{nodes{... on LabeledEvent{createdAt label{name}}}}"
)
HOLDS = (
    "query($owner:String!,$name:String!){repository(owner:$owner,name:$name)"
    '{labels(first:20,query:"agent:"){nodes{name'
    " issues(states:OPEN,first:50){nodes{number title url " + EVENTS + "}}"
    " pullRequests(states:OPEN,first:50){nodes{number title url " + EVENTS + "}}}}}}"
)


def _since(node: dict[str, JSON], label: str) -> str:
    stamp = ""
    for event in items(obj(node.get("timelineItems")), "nodes"):
        if string(obj(event.get("label")), "name") == label:
            stamp = string(event, "createdAt")
    return stamp


def assigned(github: GitHub) -> list[Assignment]:
    """Open items holding an ``agent:*`` label, oldest assignment first, in one query."""
    owner, name = github.repo.split("/", 1)
    raw = github.gh(
        "api", "graphql", "-f", f"query={HOLDS}", "-f", f"owner={owner}", "-f", f"name={name}"
    )
    try:
        found = json.loads(raw)
    except ValueError:
        raise GitHubError("GitHub returned something that is not JSON.") from None
    repository = obj(obj(obj(found).get("data")).get("repository"))
    rows: list[Assignment] = []
    for label in items(obj(repository.get("labels")), "nodes"):
        label_name = string(label, "name")
        if not label_name.startswith(PREFIX):
            continue
        for kind, key in (("issue", "issues"), ("pr", "pullRequests")):
            for node in items(obj(label.get(key)), "nodes"):
                rows.append(
                    Assignment(
                        target=f"{kind}:{node.get('number')}",
                        title=string(node, "title"),
                        agent=label_name.removeprefix(PREFIX),
                        since=_since(node, label_name),
                        url=string(node, "url"),
                    )
                )
    return sorted(rows, key=lambda row: (row.since or "~", row.target))


def held_for(since: str, now: datetime) -> str:
    moment = timestamp({"at": since}, "at")
    if moment is None:
        return "unknown"
    minutes = max(0, int((now - moment).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h {minutes % 60:02d}m"
    return f"{minutes // 1440}d {minutes % 1440 // 60}h"
