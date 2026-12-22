"""GitHub label claims: add ``factory:claimed`` or ``agent:NAME`` to request work (issue #191).

A label is a request, never ownership. The trusted event handler checks the
labeler's write access, the live frontier and the store fenced lease through
the same external claim code the workflow bridge uses, then answers on the
item with labels and one status comment edited in place. Removing the label
is the claimant's "finished" signal; evidence decides between hand-off and
release. Every write uses the Actions token, which starts no workflows, so the
handler never re-triggers itself.

``agent:NAME`` claims under its own client, so agents that share one GitHub login
get separate claims and exactly one of them wins.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import ModuleType
from typing import Any
from urllib.parse import quote

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    obj,
    string,
)
from rotisserie.factory_console.service import external, labels
from rotisserie.factory_console.service.claim_status import (
    STATUS_MARKER,
    accepted,
    status_comment,
)

DISPATCH = "fixed-model-factory-dispatch.yml"


def _lp() -> ModuleType:
    return runtime.module("factory_label_policy")


def _target(payload: Mapping[str, Any]) -> tuple[str, int]:
    if isinstance(payload.get("pull_request"), dict):
        return "pr", int(payload["pull_request"]["number"])
    issue = obj(payload.get("issue"))
    number = int(str(issue.get("number")))
    return ("pr" if "pull_request" in issue else "issue"), number


def _sender(payload: Mapping[str, Any]) -> tuple[str, bool]:
    sender = obj(payload.get("sender"))
    login = string(sender, "login")
    return login, string(sender, "type") == "Bot" or login.endswith("[bot]")


def _add(github: GitHub, number: int, *names: str) -> None:
    if names:
        fields = [arg for name in names for arg in ("-f", f"labels[]={name}")]
        github.gh("api", f"repos/{github.repo}/issues/{number}/labels", "--method", "POST", *fields)


def _remove(github: GitHub, number: int, *names: str) -> None:
    for name in names:
        try:
            github.gh(
                "api",
                f"repos/{github.repo}/issues/{number}/labels/{quote(name, safe='')}",
                "--method",
                "DELETE",
            )
        except GitHubNotFoundError:
            pass  # already gone: the change we wanted


def _holder(github: GitHub, number: int) -> dict[str, object] | None:
    return external.holder(github, number)


def _wake(github: GitHub, kind: str, number: int) -> None:
    """Label writes by the Actions token start no workflow, so ask the dispatcher."""
    try:
        github.workflow_run(DISPATCH, {"target": f"{kind}:{number}", "action": "advance"})
    except GitHubError:
        pass


def request(
    github: GitHub, kind: str, number: int, environment: dict[str, str], label: str = ""
) -> dict[str, object]:
    """Answer one claim request: exactly one store lease wins, the label never decides."""
    lp = _lp()
    label = label or lp.CLAIMED
    client = lp.claim_client(label)
    target = f"{kind}:{number}"
    row = obj(github.repo_api(f"issues/{number}"))
    if string(row, "state") != "open":
        # Closed or merged work needs no answer on the item; the doctor never
        # reads closed items, so a rejection label there would never clear.
        _remove(github, number, label)
        status_comment(
            github,
            number,
            [
                f"Not claimed: {target} is closed.",
                f"Reopen {target}, then add `{label}` again.",
            ],
        )
        return {"event": "claim", "target": target, "status": "ignored", "reason": "closed"}
    if client is None:
        _remove(github, number, label)
        status_comment(
            github,
            number,
            [
                f"Not claimed: `{label}` is not a usable agent name.",
                "Use up to 58 letters, digits, `.`, `_` or `-` after `agent:`.",
            ],
        )
        return {"event": "claim", "target": target, "status": "ignored", "reason": "agent name"}
    actor = environment.get("GITHUB_ACTOR", "")
    if lp.is_agent_label(label):
        # A late run must not claim for a label that is already gone: nothing on the
        # item would show the claim.
        if label not in _names(row):
            return {"event": "claim", "target": target, "status": "ignored", "reason": "withdrawn"}
        own = _linked_claim(github, number, actor) if kind == "pr" else None
        # A claim that already covers this PR keeps its label: removing it would end the claim.
        if own and own.get("client") == client and number not in _covered(own):
            _remove(github, number, label)
            status_comment(
                github,
                number,
                [
                    f"No second claim needed: {_who(actor, label)} already holds "
                    f"{own.get('target')}, which this pull request closes.",
                    f"Remove `{label}` from {own.get('target')} when the work is done.",
                ],
            )
            return {"event": "claim", "target": target, "status": "already-held", **own}
    try:
        outcome = external.reserve_target(
            github, client=client, environment=environment, target=target
        )
    except (RuntimeError, ValueError) as exc:
        outcome = {"status": "conflict", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - never echo claim store details
        outcome = {"status": "held", "reason": f"claim store unavailable ({type(exc).__name__})"}
    if outcome.get("status") == "reserved":
        _remove(github, number, lp.AVAILABLE, lp.REJECTED)
        # A claim establishes ownership only; factory:override stays explicit.
        agent = label.removeprefix(lp.AGENT_PREFIX) if lp.is_agent_label(label) else ""
        status_comment(github, number, accepted(_who(actor, label), label, agent, outcome))
        return {"event": "claim", "target": target, **outcome}
    unknown = ""
    try:
        current = _holder(github, number)
    except Exception as exc:  # noqa: BLE001 - unknown store is held, never inferred free
        current = None
        unknown = type(exc).__name__
    if unknown:
        status_comment(
            github,
            number,
            [
                f"Claim state unknown for @{actor}: the factory store could not be read "
                f"({unknown}).",
                f"`{label}` is left in place; ownership is not inferred free.",
                f"Next: @{actor} or the operator retries when the store is readable.",
            ],
        )
        return {
            "event": "claim",
            "target": target,
            "status": "held",
            "reason": "claim store unknown",
            "store": "unknown",
            "next_owner": actor,
        }
    if current and current.get("actor") == actor and current.get("client") == client:
        agent = label.removeprefix(lp.AGENT_PREFIX) if lp.is_agent_label(label) else ""
        # Asking again proves the claimant is alive. Only a renewed claim is still theirs.
        renewed = renew(github, number, environment)
        if renewed.get("status") == "renewed":
            expiry = renewed.get("expires_at") or current.get("expires_at")
            current = {**current, "expires_at": expiry, "renewal": "renewed"}
            lines = accepted(_who(actor, label), label, agent, current)
        else:
            lines = [
                f"Not renewed for {_who(actor, label)}: {renewed.get('reason') or 'claim ended'}.",
                f"Do no work yet. Comment `/release {agent or 'NAME'}`, then claim it again.",
            ]
        status_comment(github, number, lines)
        return {"event": "claim", "target": target, "status": "already-held", **current}
    lines = [
        f"Not claimed for {_who(actor, label)}: {outcome.get('reason', 'unknown')}.",
        f"Next: {outcome.get('next') or f'add `{label}` again to retry.'}",
    ]
    held_as = lp.claim_label(str(current.get("client") or "")) if current else None
    if current and held_as:
        holder = _who(str(current.get("actor")), held_as)
        lines.insert(0, f"Held by {holder}, claim `{current.get('claim_id')}`.")
    if held_as != label:
        # Otherwise another claim that shows this same label won; its label stays.
        _remove(github, number, label)
    if label == lp.CLAIMED:
        # An agent that lost has the comment; the winner's item needs no rejection label.
        _add(github, number, lp.REJECTED)
    status_comment(github, number, lines)
    return {"event": "claim", "target": target, **outcome}


def _names(row: Mapping[str, Any]) -> set[str]:
    return {str(item.get("name")) for item in row.get("labels") or [] if isinstance(item, dict)}


def _who(actor: str, label: str) -> str:
    return f"@{actor}" if label == _lp().CLAIMED else f"`{label}` (@{actor})"


def _covered(claim: Mapping[str, object]) -> list[int]:
    targets = claim.get("targets")
    return [int(n) for n in targets if isinstance(n, int)] if isinstance(targets, list) else []


def _held_by(github: GitHub, number: int, actor: str) -> dict[str, object] | None:
    try:
        found = _holder(github, number)
    except Exception:  # noqa: BLE001 - unknown store: not proof of a claim
        return None
    if (
        found
        and found.get("actor") == actor
        and _lp().claim_label(str(found.get("client") or "")) is not None
    ):
        return found
    return None


def _evidence(github: GitHub, claim: Mapping[str, object]) -> str:
    """The URL that proves the claimed work exists, or "" for a plain release."""
    action = str(claim.get("action"))
    kind, number_text = str(claim.get("target")).split(":")
    if action == "implement":
        core = runtime.module("factory_work_policy")
        rows = json.loads(
            github.gh(
                "pr",
                "list",
                "--repo",
                github.repo,
                "--state",
                "open",
                "--author",
                str(claim.get("actor")),
                "--json",
                "number,isDraft,body,title,headRefName",
            )
        )
        for row in rows if isinstance(rows, list) else []:
            if (
                isinstance(row, dict)
                and not row.get("isDraft")
                and core.issue_explicitly_closed_by_pr(row) == int(number_text)
            ):
                return f"https://github.com/{github.repo}/pull/{row['number']}"
        return ""
    pr = obj(github.repo_api(f"pulls/{number_text}"))
    if action == "review":
        return f"https://github.com/{github.repo}/pull/{number_text}"
    head = string(obj(pr.get("head")), "sha")
    # Only a head proven newer than the claimed head is hand-off evidence. A
    # claim with no recorded head cannot prove one, so finishing releases it
    # instead of looping hand-off -> refused -> label restored.
    if head and claim.get("head") and head != claim.get("head"):
        return f"https://github.com/{github.repo}/pull/{number_text}"
    return ""


def finish(
    github: GitHub, kind: str, number: int, environment: dict[str, str], label: str = ""
) -> dict[str, object]:
    """The claimant removed its claim label: hand off on evidence, else release."""
    lp = _lp()
    label = label or lp.CLAIMED
    actor = environment.get("GITHUB_ACTOR", "")
    if lp.is_agent_label(label) and label in _names(obj(github.repo_api(f"issues/{number}"))):
        return {"event": "finish", "status": "kept", "reason": f"{label} was added again"}
    try:
        claim = _holder(github, number)
    except Exception as exc:  # noqa: BLE001 - unknown state holds, it never releases
        status_comment(
            github,
            number,
            [
                f"Claim state unknown for @{actor}: the factory store could not be read "
                f"({type(exc).__name__}).",
                "Nothing was released; ownership is not inferred free.",
                f"Next: @{actor} or the operator retries when the store is readable.",
            ],
        )
        return {
            "event": "finish",
            "status": "held",
            "reason": "claim store unknown",
            "store": "unknown",
            "next_owner": "operator/claimant",
        }
    if not claim:
        return {"event": "finish", "status": "no-label-claim"}
    if claim.get("client") != lp.claim_client(label):
        return {"event": "finish", "status": "no-label-claim"}
    if claim.get("actor") != actor:
        # Labels cannot end someone else's lease: put the projection back.
        _add(github, number, label)
        status_comment(
            github,
            number,
            [
                f"@{actor} removed `{label}`, but @{claim.get('actor')} holds the claim.",
                "Only the claimant or the operator (`baste revoke`) can end it.",
            ],
        )
        return {"event": "finish", "status": "restored", "holder": claim.get("actor")}
    evidence = _evidence(github, claim)
    operation = "handoff" if evidence else "release"
    result = _end(github, claim, operation, environment, evidence)
    refused = ""
    if result.get("status") != "released" and evidence and lp.is_agent_label(label):
        # An outside agent that removed its label has left. Its unfinished evidence
        # must not hold the item, so the claim ends without a hand-off.
        refused = str(result.get("reason", "unknown"))
        operation, evidence = "release", ""
        result = _end(github, claim, operation, environment)
    if result.get("status") != "released":
        _add(github, number, label)
        status_comment(
            github,
            number,
            [
                f"@{actor}'s claim is still held: {result.get('reason', 'unknown')}.",
                f"Fix that, then remove `{label}` again.",
            ],
        )
        return {"event": "finish", "operation": operation, **result}
    # The lease covered the PR and its issue; the doctor projected the label on both.
    # An agent label is already off this item; if it is back, that is a new request.
    covered = {number, *_covered(claim)} - ({number} if lp.is_agent_label(label) else set())
    for item in sorted(covered):
        _remove(github, item, label)
    lines = [f"{_who(actor, label)} finished `{claim.get('action')}`."]
    if operation == "handoff":
        lines.append(f"Handed off {evidence}. The factory takes the next step.")
        _wake(github, "pr", int(evidence.rstrip("/").split("/")[-1]))
    else:
        lines.append(
            f"The claim was released without a hand-off: {refused}."
            if refused
            else "No evidence was found, so the claim was released unchanged."
        )
        _wake(github, kind, number)
    receipt = result.get("receipt")
    if isinstance(receipt, dict):
        lines.append(
            f"Publication: {receipt.get('state', 'unknown')} "
            f"(not a merge approval; verified={receipt.get('verified') is True})."
        )
        for blocker in receipt.get("blockers") or []:
            lines.append(f"Blocker: {blocker}")
        if receipt.get("next_owner"):
            lines.append(f"Next owner: {receipt['next_owner']}")
    status_comment(github, number, lines)
    return {"event": "finish", "operation": operation, "evidence": evidence, **result}


def _end(
    github: GitHub,
    claim: Mapping[str, object],
    operation: str,
    environment: dict[str, str],
    evidence: str = "",
) -> dict[str, object]:
    try:
        return external.claim_action(
            github,
            client=str(claim["client"]),
            claim_id=str(claim["claim_id"]),
            operation=operation,
            environment=environment,
            evidence=evidence,
        )
    except (RuntimeError, ValueError) as exc:
        return {"status": "held", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the ledger rolled back; the claim stays held
        return {"status": "held", "reason": f"hand-off failed ({type(exc).__name__})"}


def renew(github: GitHub, number: int, environment: dict[str, str]) -> dict[str, object]:
    actor = environment.get("GITHUB_ACTOR", "")
    claim = _held_by(github, number, actor)
    if not claim:
        return {"event": "renew", "status": "not-claimant"}
    try:
        result = external.claim_action(
            github,
            client=str(claim["client"]),
            claim_id=str(claim["claim_id"]),
            operation="renew",
            environment=environment,
        )
    except (RuntimeError, ValueError) as exc:
        result = {"status": "held", "reason": str(exc)}
    return {"event": "renew", **result}


def _linked_issue(pr: Mapping[str, Any]) -> int | None:
    linked = runtime.module("factory_work_policy").issue_explicitly_closed_by_pr(
        {
            "number": pr.get("number"),
            "body": pr.get("body") or "",
            "title": pr.get("title") or "",
            "headRefName": string(obj(pr.get("head")), "ref"),
        }
    )
    return None if linked is None else int(linked)


def _linked_claim(github: GitHub, number: int, actor: str) -> dict[str, object] | None:
    """This login's claim on the issue that its own pull request closes."""
    pr = obj(github.repo_api(f"pulls/{number}"))
    if string(obj(pr.get("user")), "login") != actor:
        return None
    linked = _linked_issue(pr)
    return None if linked is None else _held_by(github, linked, actor)


def _linked_issue_claim(github: GitHub, pr: Mapping[str, Any], actor: str) -> int | None:
    linked = _linked_issue(pr)
    if linked is None:
        return None
    claim = _held_by(github, linked, actor)
    # An ``agent:NAME`` claim ends only when the agent removes its label: it may still
    # be working on the pull request it just opened.
    if not claim or claim.get("client") != _lp().LABEL_CLIENT:
        return None
    return linked if claim.get("action") == "implement" else None


def handle(
    github: GitHub, event: str, payload: Mapping[str, Any], environment: dict[str, str]
) -> dict[str, object]:
    """Route one GitHub event. Unrelated events return ``ignored`` and write nothing."""
    lp = _lp()
    actor, bot = _sender(payload)
    if bot or not actor:
        return {"status": "ignored", "reason": "bot or unknown sender"}
    if environment.get("GITHUB_ACTOR") != actor:
        return {"status": "ignored", "reason": "event sender is not the workflow actor"}
    action = str(payload.get("action") or "")
    label = string(obj(payload.get("label")), "name")
    kind, number = _target(payload)
    if event in ("issues", "pull_request_target") and (
        label == lp.CLAIMED or lp.is_agent_label(label)
    ):
        if action == "labeled":
            return request(github, kind, number, environment, label)
        if action == "unlabeled":
            return finish(github, kind, number, environment, label)
    if event == "pull_request_target" and action in ("opened", "ready_for_review", "edited"):
        pr = obj(payload.get("pull_request"))
        if pr.get("draft") is True:
            return {"status": "ignored", "reason": "draft pull request"}
        issue = _linked_issue_claim(github, pr, actor)
        if issue is not None:
            return finish(github, "issue", issue, environment)
        return {"status": "ignored", "reason": "no implement claim by this author"}
    if event == "pull_request_target" and action == "synchronize":
        return renew(github, number, environment)
    if event == "issue_comment" and action == "created":
        from rotisserie.factory_console.service import commentclaims

        found = commentclaims.parse(string(obj(payload.get("comment")), "body"))
        if found:
            comment = obj(payload.get("comment"))
            return commentclaims.answer_once(github, kind, number, environment, comment, found)
        if string(obj(payload.get("comment")), "body").startswith(STATUS_MARKER):
            return {"status": "ignored", "reason": "status comment"}
        return renew(github, number, environment)
    return {"status": "ignored", "reason": f"{event}.{action} is not a claim event"}


def doctor_after(github: GitHub, number: int) -> dict[str, object]:
    """Repair the one item the event touched, so its projection settles at once.

    State labels wait for the full doctor: their reads cost a PR list and a search.
    """
    row = obj(github.repo_api(f"issues/{number}"))
    return labels.repair(github, items=[row], state={}).to_dict()
