"""Picks the next job for an agent and claims it, from the factory store alone."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import factory_board_items as items
import factory_deps
import factory_turso_core as core
import factory_turso_cursors as cursors
from factory_turso_external import external_lease_action, reserve_external
from factory_work_policy import FACTORY_NO_DIFF_RETRY_LIMIT, linked_issue_from_pr
from factory_work_policy_base import BLOCKED_LABELS
from factory_work_policy_priority import priority_rank

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
HELD_LABELS = BLOCKED_LABELS | {
    "blocked",
    "epic",
    "prd",
    "tracking",
    "umbrella",
    "manual-only",
    "factory:parked",
}
MODEL_LINE = "End every commit message with a line `Model: <your exact model id>`."
STEPS = {
    "implement": (
        "Read issue #{n} and the repository's AGENTS.md.",
        "Start a new branch from current main. Do only what the issue asks, with a test for it.",
        "Run the checks AGENTS.md names for the files you changed, and fix what fails.",
        MODEL_LINE,
        "Open one pull request whose body says `Closes #{n}`. Do not merge it.",
        "Done means: the pull request is open and your checks pass.",
    ),
    "review": (
        "If you or another session of your model wrote any commit in pull request #{n}, report"
        " `gave-up` with the note `my own work` and ask for the next job.",
        "Read the whole change in pull request #{n} at commit {head}, with the code around it.",
        "Judge correctness, security and the linked issue's acceptance list. The tests already"
        " passed; do not run them again and do not edit code.",
        "Submit one GitHub review with a comment on each blocking problem. End it with a line"
        " `Model: <your exact model id>` and a last line `Verdict: approve` or"
        " `Verdict: changes-requested`.",
        "Done means: the review is posted. Give the same verdict when you report.",
    ),
    "review-findings": (
        "Read every unresolved review comment on pull request #{n}.",
        "Fix each real problem on the branch `{branch}`. Answer each one you do not fix.",
        MODEL_LINE,
        "Done means: the fixes are pushed to that branch.",
    ),
    "ci-repair": (
        "These checks fail on pull request #{n}: {failing}.",
        "Read their logs, reproduce the failure, and fix the cause on the branch `{branch}`."
        " Never skip or weaken a test.",
        MODEL_LINE,
        "Done means: the fix is pushed to that branch.",
    ),
    "merge-conflict": (
        "Merge current main into the branch `{branch}` of pull request #{n}.",
        "Resolve every conflict and keep what both sides meant. Regenerate generated files.",
        MODEL_LINE,
        "Done means: the merge is pushed to that branch.",
    ),
}
TITLES = {
    "implement": "Build this issue",
    "review": "Review this pull request",
    "review-findings": "Fix the review comments",
    "ci-repair": "Fix the failing checks",
    "merge-conflict": "Resolve the merge conflict",
}


@dataclass(frozen=True)
class Job:
    number: int
    kind: str
    action: str
    title: str
    head: str = ""
    branch: str = ""
    failing: tuple[str, ...] = ()
    linked: int | None = None

    @property
    def targets(self) -> list[int]:
        return sorted({self.number, self.linked or self.number})

    def steps(self) -> list[str]:
        values = {
            "n": self.number,
            "head": self.head[:10],
            "branch": self.branch,
            "failing": ", ".join(self.failing),
        }
        return [step.format(**values) for step in STEPS[self.action]]


def new_key(repo: str, agent: str) -> str:
    """A fresh key for one agent. Only its digest is stored; a new key replaces the old one."""
    if not NAME.fullmatch(agent):
        raise ValueError("an agent name is lower case letters, digits and hyphens")
    key = secrets.token_urlsafe(32)
    core.store().batch(
        [
            (
                "INSERT INTO factory_board_key (repo, agent, digest, created_at)"
                " VALUES (:repo, :agent, :digest, unixepoch()) ON CONFLICT (repo, agent)"
                " DO UPDATE SET digest = excluded.digest, created_at = excluded.created_at",
                {"repo": repo, "agent": agent, "digest": _digest(key)},
            )
        ]
    )
    return key


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def agent_for(repo: str, key: str) -> str | None:
    rows = core.store().read(
        "SELECT agent FROM factory_board_key WHERE repo = :repo AND digest = :digest",
        {"repo": repo, "digest": _digest(key)},
    )
    return str(rows[0]["agent"]) if rows else None


def pr_action(item: Mapping[str, Any], checks: Mapping[str, str]) -> str | None:
    """What a pull request needs now, or None when it needs nobody."""
    if item["draft"]:
        return None
    if item["conflict"]:
        return "merge-conflict"
    states = set(checks.values())
    if "failed" in states:
        return "ci-repair"
    if item["verdict"] == "changes-requested" and item["verdict_head"] == item["head"]:
        return "review-findings"
    if item["verdict"] == "approve" or "running" in states or "passed" not in states:
        return None
    return "review"


def jobs(repo: str) -> list[Job]:
    """Every job the open items need: pull requests oldest first, then issues by priority."""
    db = core.store()
    where = {"repo": repo}
    rows = db.read("SELECT * FROM factory_board_item WHERE repo = :repo", where)
    labels: dict[int, set[str]] = {int(row["number"]): set() for row in rows}
    for row in db.read("SELECT number, name FROM factory_board_label WHERE repo = :repo", where):
        labels[int(row["number"])].add(str(row["name"]))
    checks: dict[str, dict[str, str]] = {}
    for row in db.read(
        "SELECT c.head, c.name, c.state FROM factory_board_check c"
        " JOIN factory_board_item i ON i.repo = c.repo AND i.head = c.head"
        " WHERE c.repo = :repo AND i.kind = 'pr'",
        where,
    ):
        checks.setdefault(str(row["head"]), {})[str(row["name"])] = str(row["state"])
    found: list[Job] = []
    delivered: set[int] = set()
    issues = []
    for row in sorted(rows, key=lambda r: (str(r["created_at"]), int(r["number"]))):
        number = int(row["number"])
        held = bool(labels[number] & HELD_LABELS)
        if row["kind"] == "issue":
            issues.append((row, held))
            continue
        head = str(row["head"])
        linked = linked_issue_from_pr(
            {
                "number": number,
                "headRefName": row["branch"],
                "body": row["body"],
                "title": row["title"],
                "labels": [{"name": name} for name in labels[number]],
            }
        )
        if linked is not None:
            delivered.add(int(linked))
        results = checks.get(head, {})
        action = pr_action(row, results)
        if action and not held:
            failing = tuple(sorted(name for name, state in results.items() if state == "failed"))
            title, branch = str(row["title"]), str(row["branch"])
            found.append(Job(number, "pr", action, title, head, branch, failing, linked))
    graph = factory_deps.graph(
        [{"number": int(r["number"]), "state": "OPEN", "body": r["body"]} for r, _ in issues],
        factory_deps.stored(repo),
        repository=repo,
    )
    ready = [
        row
        for row, held in issues
        if not held
        and "factory" in labels[int(row["number"])]
        and int(row["number"]) not in delivered
        and not graph.held(int(row["number"]))
    ]
    ready.sort(key=lambda r: -priority_rank(labels[int(r["number"])]))
    return found + [Job(int(r["number"]), "issue", "implement", str(r["title"])) for r in ready]


def _held(repo: str) -> set[int]:
    rows = core.store().read(
        f"SELECT number FROM factory_lease WHERE repo = :repo AND kind = 'target' AND {core.HOLDS}",
        {"repo": repo},
    )
    return {int(row["number"]) for row in rows}


def _allowed(repo: str, agent: str, job: Job, outcomes: list[dict[str, Any]]) -> bool:
    """Not a job this agent already tried, its own work to review, or one that keeps failing."""
    same = [
        o
        for o in outcomes
        if o["number"] == job.number and o["action"] == job.action and o["head"] == job.head
    ]
    if any(o["agent"] == agent for o in same):
        return False
    if sum(o["result"] == "gave-up" for o in same) >= FACTORY_NO_DIFF_RETRY_LIMIT:
        return False
    wrote = any(
        o["agent"] == agent and o["number"] in job.targets and o["action"] != "review"
        for o in outcomes
    )
    return not (job.action == "review" and wrote)


def current(repo: str, agent: str, worker: str) -> dict[str, Any] | None:
    """The claim this worker still owns. It may have run out: nobody else has it yet."""
    rows = core.store().read(
        "SELECT claim_id, detail ->> 'target' AS target, detail ->> 'action' AS action,"
        " coalesce(detail ->> 'head', '') AS head, expires_at,"
        " expires_at > unixepoch() AS live, EXISTS (SELECT 1 FROM factory_board_outcome o"
        " WHERE o.claim_id = factory_lease.claim_id) AS reported FROM factory_lease"
        " WHERE repo = :repo AND kind = 'external'"
        " AND detail ->> 'client' = :agent AND detail ->> 'actor' = :worker"
        " ORDER BY live DESC, expires_at DESC LIMIT 1",
        {"repo": repo, "agent": agent, "worker": worker},
    )
    return rows[0] if rows else None


def next_job(repo: str, agent: str, worker: str) -> tuple[Job, dict[str, Any]] | None:
    """The worker's open claim, or the first free job, claimed. None when nothing is free."""
    items.refresh(repo)
    listed = jobs(repo)
    mine = current(repo, agent, worker)
    if mine and (mine["reported"] or not mine["live"]):
        # A report that stopped before its release, or a claim that ran out: let it go.
        note = "already reported" if mine["reported"] else "ran out; the worker asked again"
        claim_id = str(mine["claim_id"])
        external_lease_action(repo, worker, agent, claim_id, operation="release", evidence=note)
        mine = None
    if mine:
        kind, number = str(mine["target"]).split(":")
        for job in listed:
            if job.number == int(number) and job.action == mine["action"]:
                return job, mine
        row = core.store().read(
            "SELECT title, branch FROM factory_board_item WHERE repo = :repo AND number = :number",
            {"repo": repo, "number": int(number)},
        )
        title, branch = (str(row[0]["title"]), str(row[0]["branch"])) if row else ("", "")
        return Job(int(number), kind, str(mine["action"]), title, str(mine["head"]), branch), mine
    if cursors.paused(repo):
        return None
    held = _held(repo)
    outcomes = [
        dict(row) | {"number": int(row["number"])}
        for row in core.store().read(
            "SELECT agent, number, action, head, result FROM factory_board_outcome"
            " WHERE repo = :repo",
            {"repo": repo},
        )
    ]
    for job in listed:
        if held & set(job.targets) or not _allowed(repo, agent, job, outcomes):
            continue
        claim = reserve_external(
            repo,
            worker,
            agent,
            job.targets,
            target=f"{job.kind}:{job.number}",
            action=job.action,
            head=job.head or None,
            observed_wip=0,
            wip_limit=1,
            wip_exempt=True,
            offer_at=datetime.now(UTC).isoformat(),
        )
        if claim["status"] == "reserved":
            return job, claim
    return None


def finish(
    repo: str, agent: str, worker: str, claim_id: str, *, result: str, note: str, verdict: str = ""
) -> dict[str, Any]:
    """End a claim with what happened. A review must say its verdict."""
    mine = current(repo, agent, worker)
    if not mine or mine["claim_id"] != claim_id:
        return {"status": "conflict", "reason": "that claim is not yours or has ended"}
    note = " ".join(note.split())[:1500]
    if not note:
        return {"status": "invalid", "reason": "say in `note` what you did, or why you stopped"}
    review = mine["action"] == "review" and result == "done"
    if review and verdict not in ("approve", "changes-requested"):
        reason = "a review needs a verdict: approve or changes-requested"
        return {"status": "invalid", "reason": reason}
    number = int(str(mine["target"]).split(":")[1])
    statements: list[items.Statement] = [
        (
            "INSERT OR IGNORE INTO factory_board_outcome"
            " (claim_id, repo, agent, number, action, head, result, note, at)"
            " SELECT :claim, :repo, :agent, :number, :action, :head, :result, :note, unixepoch()"
            " WHERE EXISTS (SELECT 1 FROM factory_lease WHERE claim_id = :claim)",
            {
                "claim": claim_id,
                "repo": repo,
                "agent": agent,
                "number": number,
                "action": mine["action"],
                "head": mine["head"],
                "result": result,
                "note": note,
            },
        )
    ]
    if review:
        statements.append(items.verdict_statement(repo, number, verdict, str(mine["head"])))
    # Record first, release second: if this stops in between, the report is kept and the
    # same request, or the worker's next one, releases the claim.
    core.store().batch(statements)
    external_lease_action(repo, worker, agent, claim_id, operation="release", evidence=note)
    items.prune(repo)
    return {"status": result}


def renew(repo: str, agent: str, worker: str, claim_id: str) -> dict[str, Any]:
    return external_lease_action(repo, worker, agent, claim_id, operation="renew")
