"""The factory board: ``baste ready`` plus live pull request facts, as plain data.

Claimability is never decided here. The work frontier that ``baste ready``
projects is the only authority: a row is executable when that list offers it,
the target is still open at the offered revision, the factory store was read,
no holder or ownership contradiction is known, and its file inventory is complete.
Everything else on a row is a GitHub fact that explains why, and what would
move the item forward. Nothing here claims, schedules or writes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import cast

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    label_names,
    obj,
    string,
)
from rotisserie.factory_console.service import board_guide, board_needs, pr_ready, queue_gates
from rotisserie.factory_console.service import ready as ready_service

SNAPSHOT_FORMAT = "%Y-%m-%d %H:%M:%SZ"
DEPLOY_WORKFLOW = "Deploy Production"
NUMBERED_OWNER = re.compile(r"^factory:[1-9][0-9]*$")

_PULL_FIELDS = (
    "number title url isDraft mergeable reviewDecision headRefOid headRefName body "
    "labels(first: 100) { nodes { name } } "
    "reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { isResolved } } "
    "changedFiles files(first: 100) { pageInfo { hasNextPage endCursor } nodes { path } }"
)
_ISSUE_FIELDS = "number title body labels(first: 100) { nodes { name } }"


def _open_nodes(github: GitHub, connection: str, fields: str) -> list[Obj]:
    """Every open issue or pull request, following the cursor to the end."""
    owner, name = github.repo.split("/", 1)
    query = (
        "query($owner: String!, $name: String!, $cursor: String) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"    {connection}(first: 50, states: OPEN, after: $cursor) {{\n"
        f"      pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }}\n"
        "    }\n  }\n}\n"
    )
    found: list[Obj] = []
    cursor = ""
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}"]
        args += ["-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        reply = obj(json.loads(github.gh(*args)))
        page = obj(obj(obj(reply.get("data")).get("repository")).get(connection))
        if not isinstance(page.get("nodes"), list):
            raise GitHubError(f"GitHub returned no open {connection} list")
        found += items(page.get("nodes"))
        info = obj(page.get("pageInfo"))
        if info.get("hasNextPage") is not True:
            return found
        following = string(info, "endCursor")
        if not following or following == cursor:
            raise GitHubError(f"GitHub did not advance the open {connection} list")
        cursor = following


def _strings(value: JSON) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _entries(value: object) -> list[Obj]:
    """Frontier rows: lists from the workflow artifact, tuples from a direct read."""
    return items(list(value)) if isinstance(value, (list, tuple)) else []


def _labels(row: Obj) -> set[str]:
    return label_names(obj({"labels": obj(row.get("labels")).get("nodes")}))


def deploy_state(github: GitHub) -> str:
    """The newest production deploy run, or why it is unknown."""
    try:
        raw = github.gh(
            *("run", "list", "--repo", github.repo, "--workflow", DEPLOY_WORKFLOW),
            *("--limit", "1", "--json", "status,conclusion,headSha,createdAt"),
        )
        runs = items(json.loads(raw))
    except (GitHubError, ValueError) as exc:
        return f"unknown ({type(exc).__name__})"
    if not runs:
        return "unknown (no deploy run found)"
    run = runs[0]
    outcome = string(run, "conclusion") or string(run, "status")
    return f"{outcome} on {string(run, 'headSha')[:8]} ({string(run, 'createdAt')})"


def _holds(lease: Mapping[str, object] | None) -> bool:
    """Whether a lease still holds its item.

    A live worker lease does, and an outside claim does even after expiry: it
    holds until it is released or revoked. An expired worker lease is a
    leftover row the store's cleanup ends, so it must not read as an owner.
    """
    if not lease:
        return False
    return lease.get("active") is True or str(lease.get("operation") or "").startswith("external:")


def ownership(
    labels: set[str], lease: Mapping[str, object] | None, *, store_ok: bool = True
) -> tuple[str, list[str]]:
    """(who holds an item, contradictions between its labels and the store lease).

    An unread store proves nothing, so a missing lease is then not a contradiction.
    """
    core = runtime.module("factory_work_policy")
    lease = lease if _holds(lease) else None
    agents = sorted(label for label in labels if label.startswith("agent:"))
    numbered = sorted(label for label in labels if NUMBERED_OWNER.fullmatch(label))
    claimed = "factory:claimed" in labels
    unowned = "factory:unowned" in labels
    conflicts: list[str] = []
    if len(agents) > 1:
        conflicts.append("several agent labels: " + ", ".join(agents))
    if len(numbered) > 1:
        conflicts.append("several factory owners: " + ", ".join(numbered))
    if agents and numbered:
        conflicts.append("both an agent label and a factory owner")
    if unowned and (agents or numbered or claimed):
        conflicts.append("labelled factory:unowned and owned")
    if unowned and lease:
        conflicts.append("labelled factory:unowned but the store holds a lease")
    holder = runtime.module("factory_label_policy").holder_from_lease(lease)
    if store_ok and agents and not any(map(holder.backs, agents)):
        conflicts.append("an agent label with no claim in the store")
    if store_ok and claimed and not agents and not lease and not core.external_claim_owner(labels):
        conflicts.append("factory:claimed with no agent label or lease")
    holders = [*agents, *numbered]
    if "factory:local" in labels:
        holders.append("factory:local")
    if not holders and claimed:
        holders.append("factory:claimed")
    if not holders and lease:
        holders.append(str(lease.get("worker") or "store lease"))
    return (holders[0] if holders else ""), conflicts


def _checks_text(pull: pr_ready.ReadyPull | None, head: str) -> tuple[str, str]:
    """(short state, detail) for checks proven at exactly ``head``."""
    if pull is None or pull.head != head.lower():
        return "unverified", "not read at this head"
    if pull.counts is None:
        rollup = pull.checks_rollup
        if rollup in pr_ready.FAILED_ROLLUP:
            state = "failing"
        else:
            state = {"SUCCESS": "green", "PENDING": "pending", "EXPECTED": "pending"}.get(
                rollup, "none"
            )
        return state, f"rollup {rollup.lower() or 'none'}"
    counts = pull.counts
    detail = f"{counts.passed} pass, {counts.failed} fail, {counts.pending} pending"
    if counts.failed or (pull.ci_summary and pull.ci_summary != "SUCCESS"):
        state = "pending" if counts.pending and not counts.failed else "failing"
    elif counts.pending:
        state = "pending"
    else:
        state = "green" if counts.passed else "none"
    return state, detail


def _snapshot_at(snapshot: Mapping[str, object]) -> str:
    """When the work list was read, not when the board finished being built.

    A slow build must not look newer than a board whose claims were read later.
    """
    try:
        taken = datetime.fromisoformat(str(snapshot.get("generated_at")))
    except ValueError:
        raise GitHubError("The work list carries no usable generation time") from None
    if taken.tzinfo is None:
        raise GitHubError("The work list's generation time has no time zone")
    return taken.astimezone(UTC).strftime(SNAPSHOT_FORMAT)


def _stale_offer(kind: str, offer: Obj, live: Obj | None) -> str:
    """Veto an older offer, without reclassifying it in the ready snapshot."""
    if live is None:
        return "target not in the live open list"
    if kind == "pr":
        earlier, current = string(offer, "head_sha"), string(live, "headRefOid")
        if not earlier or not current:
            return "pull request head unverified"
        if earlier.lower() != current.lower():
            return f"pull request head changed from {earlier[:8]} to {current[:8]}"
    return ""


def _next_action(row: Mapping[str, object], instruction: str, stale: str) -> str:
    """The one step that would convert this row toward done."""
    if row["ownership_conflicts"]:
        return "Run the label projection: baste labels --projection enforce"
    if row["owner"]:
        return f"Held by {row['owner']}; leave it to the holder"
    if stale:
        return "Refresh the ready list and board before claiming"
    if row.get("needs_inventory_complete") is False:
        return "Refresh the board to verify the complete pull file inventory before claiming"
    if row["executable"]:
        return f"{row['action']}: {instruction}" if instruction else str(row["action"])
    if row["baste_ready"]:
        return "Confirm with the store view (baste ready --via github) before claiming"
    if row.get("draft"):
        return "Mark ready for review"
    if row.get("mergeable") == "CONFLICTING":
        return "Merge the base branch into this branch"
    if row.get("ci") == "failing":
        return "Repair the failing checks"
    if row.get("review") == "CHANGES_REQUESTED":
        return "Address the requested changes"
    if row.get("unresolved_threads"):
        return "Resolve the open review threads"
    if row.get("ci") == "pending":
        return "Wait for the checks at this head"
    if row.get("readiness") == "ready":
        return f"Confirm approval at this head, then merge (baste why pr:{row['number']})"
    return f"See what blocks it: baste why {row['target']}"


def build(
    *,
    repository: str,
    snapshot: Mapping[str, object],
    pulls: Sequence[Obj],
    issues: Sequence[Obj],
    readiness: pr_ready.ReadyReport,
    deploy: str,
    policy: board_needs.Policy,
) -> Obj:
    """Pure, deterministic projection of one frontier and one set of GitHub facts."""
    offers = _entries(snapshot.get("offers"))
    projected = cast(Obj, ready_service.project(snapshot, limit=len(offers), repository=repository))
    ready = {str(row["target"]): row for row in items(projected["ready"])}
    held = {string(row, "target"): _strings(row.get("reasons")) for row in items(projected["held"])}
    by_target = {string(offer, "target"): offer for offer in offers}
    leases = {
        string(entry, "target"): obj(entry.get("lease"))
        for entry in [*offers, *_entries(snapshot.get("holds"))]
        if entry.get("lease")
    }
    store_ok = (
        snapshot.get("store_checked") is True
        and snapshot.get("authoritative_claim_available") is True
    )
    problem = "" if store_ok else "factory store not read, so no claim can be confirmed"
    issue_labels = {integer(row, "number"): _labels(row) for row in issues}
    issue_rows = {integer(row, "number"): row for row in issues}
    pull_rows = {f"pr:{integer(row, 'number')}": row for row in pulls}
    checked = {pull.number: pull for pull in readiness.pulls}

    def row_for(target: str, rank: int) -> Obj:
        kind, _, text = target.partition(":")
        number = int(text)
        offer = by_target.get(target, {})
        pull = pull_rows.get(target)
        listed = ready.get(target)
        lease = leases.get(target)
        linked: int | None = None
        labels = issue_labels.get(number, set())
        if pull is not None:
            labels = _labels(pull)
            linked = runtime.linked_issue({**pull, "labels": sorted(labels)})
        owner, conflicts = ownership(labels, lease, store_ok=store_ok)
        if linked is not None and linked in issue_labels:
            linked_owner, linked_conflicts = ownership(
                issue_labels[linked], leases.get(f"issue:{linked}"), store_ok=store_ok
            )
            conflicts += [f"issue #{linked}: {text}" for text in linked_conflicts]
            if owner and linked_owner and owner != linked_owner:
                conflicts.append(f"owner differs from issue #{linked} ({linked_owner})")
            owner = owner or linked_owner
        why_not: list[str] = []
        if listed is None:
            why_not += held.get(target) or ["not in the baste ready list"]
        elif owner:
            # The ready list is an earlier snapshot. A holder is enough to veto
            # the display's claimability even without contradictory owner labels.
            why_not.append(f"held by {owner}")
        live = pull if kind == "pr" else issue_rows.get(number)
        stale = _stale_offer(kind, offer, live) if listed is not None else ""
        if stale:
            why_not.append(stale)
        if problem:
            why_not.append(problem)
        why_not += conflicts
        requirements = (
            policy.pull(pull) if pull is not None else policy.issue(issue_rows.get(number, {}))
        )
        if not requirements.inventory_complete:
            why_not.append(requirements.note)
        row: dict[str, object] = {
            "rank": rank,
            "needs_inventory_complete": requirements.inventory_complete,
            "needs": list(requirements.tools),
            "needs_note": requirements.note,
            "needs_checks": list(requirements.checks),
            "priority": board_guide.priority(labels | issue_labels.get(linked or 0, set())),
            "target": target,
            "number": number,
            "title": string(pull or {}, "title") or string(offer, "title"),
            "url": string(offer, "url")
            or f"https://github.com/{repository}/{'pull' if kind == 'pr' else 'issues'}/{number}",
            "baste_ready": listed is not None,
            "executable": not why_not,
            "why_not": list(dict.fromkeys(why_not)),
            "action": string(offer, "action"),
            "stage": string(offer, "stage"),
            "owner": owner,
            "ownership_conflicts": conflicts,
            "lease": lease,
            "linked_issue": linked,
        }
        if pull is not None:
            head = string(pull, "headRefOid")
            verified = checked.get(number)
            if verified and verified.head != head.lower():
                verified = None
            ci, detail = _checks_text(verified, head)
            threads = obj(pull.get("reviewThreads"))
            row |= {
                "head_sha": head,
                "draft": pull.get("isDraft") is True,
                "mergeable": string(pull, "mergeable"),
                "review": string(pull, "reviewDecision") or "NONE",
                "ci": ci,
                "checks": detail,
                "readiness": verified.readiness if verified else "",
                "unresolved_threads": sum(
                    1 for node in items(threads.get("nodes")) if node.get("isResolved") is not True
                ),
                "more_threads": obj(threads.get("pageInfo")).get("hasNextPage") is True,
            }
        row["next_action"] = _next_action(row, string(offer, "instruction"), stale)
        return cast(Obj, row)

    # baste ready's own order first, then every other open pull request by number.
    rest = sorted(set(pull_rows) - set(ready), key=lambda target: int(target.partition(":")[2]))
    queue = [row_for(target, rank) for rank, target in enumerate([*ready, *rest], 1)]

    listed = {str(row["target"]) for row in queue}
    # Held only because the factory's own workers are busy: a claim by name still succeeds.
    spare = [
        int(target.partition(":")[2])
        for target, reasons in held.items()
        if queue_gates.waits_only_for_a_worker(target, reasons)
        and target not in listed
        and store_ok
        and int(target.partition(":")[2]) in issue_rows
        and ownership(issue_labels[int(target.partition(":")[2])], leases.get(target)) == ("", [])
    ]
    new_work = sorted(
        (
            {
                "target": f"issue:{number}",
                "number": number,
                "title": string(issue_rows[number], "title"),
                "url": f"https://github.com/{repository}/issues/{number}",
                "action": "implement",
                "needs": list(requirements.tools),
                "needs_checks": list(requirements.checks),
                "needs_note": requirements.note,
                "priority": board_guide.priority(issue_labels[number]),
            }
            for number in spare
            for requirements in (policy.issue(issue_rows[number]),)
        ),
        key=lambda row: (board_guide.urgency(str(row["priority"])), row["number"]),
    )
    listed |= {str(row["target"]) for row in new_work}
    grouped: dict[tuple[str, ...], list[int]] = {}
    for target, reasons in held.items():
        if target.startswith("issue:") and target not in listed:
            grouped.setdefault(tuple(reasons), []).append(int(target.partition(":")[2]))
    held_issues = [
        {"reasons": list(reasons), "numbers": sorted(numbers)}
        for reasons, numbers in sorted(grouped.items(), key=lambda item: min(item[1]))
    ]
    conflicts = {
        string(row, "target"): _strings(row.get("ownership_conflicts"))
        for row in queue
        if row["ownership_conflicts"]
    }
    for number, labels in issue_labels.items():
        target = f"issue:{number}"
        found = ownership(labels, leases.get(target), store_ok=store_ok)[1]
        if found and target not in listed:
            conflicts[target] = found
    board: dict[str, object] = {
        "snapshot_at": _snapshot_at(snapshot),
        "needs_tree_sha": policy.tree_sha,
        "repository": repository,
        "baste": {"ok": store_ok, "note": "" if store_ok else str(snapshot.get("authority_note"))},
        "deploy": deploy,
        "metrics": {
            "open_prs": len(pull_rows),
            "baste_ready": len(ready),
            "executable": sum(1 for row in queue if row["executable"]),
            "ownership_conflicts": len(conflicts),
            "ci_failing": sum(1 for row in queue if row.get("ci") == "failing"),
            "ci_pending": sum(1 for row in queue if row.get("ci") == "pending"),
            "held_issues": sum(len(numbers) for numbers in grouped.values()),
        },
        "checks_truncated": readiness.truncated,
        "queue": queue,
        "new_work": new_work,
        "held_issues": held_issues,
        "ownership_conflicts": [
            {"target": target, "conflicts": found} for target, found in sorted(conflicts.items())
        ],
    }
    return cast(Obj, board)


def _read_pull_inventory(github: GitHub) -> list[Obj]:
    """Keep nested file continuation with the listing it depends on."""
    return board_needs.complete_pull_files(
        github, _open_nodes(github, "pullRequests", _PULL_FIELDS)
    )


def read(github: GitHub, snapshot: Mapping[str, object]) -> Obj:
    """Gather the live pull request facts and build the board around ``snapshot``."""
    with ThreadPoolExecutor(max_workers=5) as pool:
        pulls = pool.submit(_read_pull_inventory, github)
        issues = pool.submit(_open_nodes, github, "issues", _ISSUE_FIELDS)
        readiness = pool.submit(pr_ready.read, github)
        deploy = pool.submit(deploy_state, github)
        policy = pool.submit(board_needs.read, github)
        return build(
            repository=github.repo,
            snapshot=snapshot,
            pulls=pulls.result(),
            policy=policy.result(),
            issues=issues.result(),
            readiness=readiness.result(),
            deploy=deploy.result(),
        )
