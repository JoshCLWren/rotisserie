"""Answers what agents asked for: picks jobs, claims them, and ends them when the work arrives.

Everything is read from the factory store. Nothing here calls GitHub.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import factory_board_items as items
import factory_deps
import factory_turso_core as core
import factory_turso_cursors as cursors
from factory_turso_external import external_lease_action, reserve_external
from factory_work_policy import (
    FACTORY_NO_DIFF_RETRY_LIMIT,
    FACTORY_PR_WIP_LIMIT,
    linked_issue_from_pr,
)
from factory_work_policy_base import BLOCKED_LABELS, FACTORY_NO_DIFF_RETRY_RESET_SECONDS
from factory_work_policy_priority import priority_rank

ASK_SECONDS = 300  # an ask made while the last job is still ending waits this long
OUT_OF_TIME = "The time ran out."
FINISHED = {
    "implement": "The pull request is open.",
    "review": "The verdict is posted.",
    "ci-repair": "The checks pass now.",
    "merge-conflict": "The conflict is gone.",
    "review-findings": "A review approved it.",
}
PART_OF = re.compile(r"\b(?:part of|refs) #(\d+)", re.IGNORECASE)
HELD_LABELS = BLOCKED_LABELS | {
    "blocked",
    "epic",
    "prd",
    "tracking",
    "umbrella",
    "manual-only",
    "factory:parked",
}
# An agent that finds an issue already delivered says so with this reason. One proof is enough
# to stop offering the issue; the board lists it until somebody checks and closes it.
ALREADY_DONE = "already done"
MODEL_LINE = "End every commit message with a line `Model: <your exact model id>`."
STEPS = {
    "implement": (
        "Read issue #{n} and the repository's AGENTS.md.",
        "If current main already does everything it asks, say you are stuck with a reason that"
        " starts with `already done` and names the commit or pull request. Then ask for the next"
        " job.",
        "Start a new branch from current main. Do only what the issue asks, with a test for it.",
        "Run the checks AGENTS.md names for the files you changed, and fix what fails.",
        MODEL_LINE,
        "Open one pull request with the labels `factory`, `factory:unowned` and `factory:review`, whose body says"
        " `Closes #{n}`. The merge job ignores a pull request without them. Do not merge it.",
        "Done means: the pull request is open and your checks pass.",
    ),
    "review": (
        "Read the whole change in pull request #{n} at commit {head}, with the code around it.",
        "Judge correctness, security and the linked issue's acceptance list. The tests already"
        " passed; do not run them again and do not edit code.",
        "Post one new PR conversation comment with `Reviewed {head}` and any blockers. End with a line"
        " `Model: <your exact model id>` and a last line `Verdict: approve` or"
        " `Verdict: changes-requested`.",
        "Done means: the review is posted on GitHub.",
    ),
    "review-findings": (
        "Read every unresolved review comment on pull request #{n}.",
        "Fix each real problem on the branch `{branch}`. Answer each one you do not fix."
        " If there is nothing to fix, say you are stuck with that reason.",
        MODEL_LINE,
        "Done means: the fixes are pushed to that branch.",
    ),
    "ci-repair": (
        "These checks fail or were cancelled on pull request #{n}: {failing}. A cancelled check"
        " only needs to run again.",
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
            "head": self.head,
            "branch": self.branch,
            "failing": ", ".join(self.failing),
        }
        return [step.format(**values) for step in STEPS[self.action]]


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
    if item["verdict"] == "approve" or "running" in states or not states:
        return None
    return "review"


def _linked(row: Mapping[str, Any], labels: set[str]) -> int | None:
    found = linked_issue_from_pr(
        {
            "number": int(row["number"]),
            "headRefName": row["branch"],
            "body": row["body"],
            "title": row["title"],
            "labels": [{"name": name} for name in labels],
        }
    )
    return None if found is None else int(found)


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
        holds = labels[number] & HELD_LABELS
        held = bool(holds)
        if row["kind"] == "issue":
            issues.append((row, held))
            continue
        head = str(row["head"])
        linked = _linked(row, labels[number])
        if linked is not None:
            delivered.add(linked)
        # A change that says "Part of #5" keeps issue 5 to itself while it is open.
        delivered.update(int(found) for found in PART_OF.findall(str(row["body"])))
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
    # Every open change takes runners, held by a worker or not. Claimed issues are
    # changes about to open. At the limit only a broken-main repair starts.
    claimed = _held(repo)
    building = sum(int(r["number"]) in claimed - delivered for r, _ in issues)
    if sum(r["kind"] == "pr" for r in rows) + building >= FACTORY_PR_WIP_LIMIT:
        ready = [row for row in ready if "main-breakage" in labels[int(row["number"])]]
    return found + [Job(int(r["number"]), "issue", "implement", str(r["title"])) for r in ready]


def _held(repo: str) -> set[int]:
    rows = core.store().read(
        f"SELECT number FROM factory_lease WHERE repo = :repo AND kind = 'target' AND {core.HOLDS}",
        {"repo": repo},
    )
    return {int(row["number"]) for row in rows}


def said_done(repo: str) -> dict[int, str]:
    """Open issues an agent found already delivered, with its proof."""
    rows = core.store().read(
        "SELECT o.number, o.note FROM factory_board_outcome o JOIN factory_board_item i"
        " ON i.repo = o.repo AND i.number = o.number WHERE o.repo = :repo"
        " AND i.kind = 'issue' AND o.action = 'implement' AND o.result = 'gave-up'"
        " AND lower(o.note) LIKE :reason ORDER BY o.at",
        {"repo": repo, "reason": f"{ALREADY_DONE}%"},
    )
    return {int(row["number"]): str(row["note"]) for row in rows}


def _recent(outcome: Mapping[str, Any], now: int) -> bool:
    return now - int(outcome.get("at") or 0) < FACTORY_NO_DIFF_RETRY_RESET_SECONDS


def blocked_reason(
    repo: str, job: Job, outcomes: list[dict[str, Any]], *, now: int | None = None
) -> str:
    """Why no agent can take this job now, or empty when at least one agent might."""
    now = int(time.time()) if now is None else now
    same = [
        o
        for o in outcomes
        if o["number"] == job.number and o["action"] == job.action and o["head"] == job.head
    ]
    recent_same = [o for o in same if _recent(o, now)]
    gave_up = sum(o["result"] == "gave-up" for o in recent_same)
    if gave_up >= FACTORY_NO_DIFF_RETRY_LIMIT:
        return f"gave up {gave_up} times in 24h (limit {FACTORY_NO_DIFF_RETRY_LIMIT}); resets after 24h"
    if job.kind == "issue" and job.action == "implement":
        try:
            from factory_split_identity import guard

            sql, params = guard(job.number)
            if sql != "1":
                rows = core.store().read(
                    f"SELECT 1 AS held WHERE NOT ({sql})", {"repo": repo, **params}
                )
                if rows:
                    return "split parent: waiting for acceptance/children (complete split or reopen clears)"
        except Exception:
            pass
    return ""


def _allowed(
    repo: str, agent: str, job: Job, outcomes: list[dict[str, Any]], *, own: bool = False, now: int | None = None
) -> bool:
    """Not a job this agent already tried or one that keeps failing. Reviewing its own work is
    refused unless `own`, which the caller sets when nothing else is left for this agent."""
    now = int(time.time()) if now is None else now
    same = [
        o
        for o in outcomes
        if o["number"] == job.number and o["action"] == job.action and o["head"] == job.head
    ]
    recent_same = [o for o in same if _recent(o, now)]
    if any(o["agent"] == agent for o in recent_same):
        return False
    if sum(o["result"] == "gave-up" for o in recent_same) >= FACTORY_NO_DIFF_RETRY_LIMIT:
        return False
    wrote = any(
        o["agent"] == agent and o["number"] in job.targets and o["action"] != "review"
        and o["result"] == "done"  # an attempt that gave up wrote nothing
        for o in outcomes
    )
    return own or not (job.action == "review" and wrote)


_CLAIMS = """
SELECT claim_id, detail ->> 'client' AS agent, detail ->> 'actor' AS worker,
  CAST(substr(detail ->> 'target', instr(detail ->> 'target', ':') + 1) AS INTEGER) AS number,
  detail ->> 'action' AS action, coalesce(detail ->> 'head', '') AS head,
  expires_at, expires_at > unixepoch() AS live
FROM factory_lease l
WHERE repo = :repo AND kind = 'external' AND EXISTS (SELECT 1 FROM factory_board_ask a
  WHERE a.repo = l.repo AND a.agent = l.detail ->> 'client' AND a.worker = l.detail ->> 'actor')
ORDER BY acquired_at
"""


def claims(repo: str) -> list[dict[str, Any]]:
    """Every claim the board gave out that has not ended."""
    return [dict(row) for row in core.store().read(_CLAIMS, {"repo": repo})]


def current(repo: str, agent: str, worker: str) -> dict[str, Any] | None:
    for claim in claims(repo):
        if claim["agent"] == agent and claim["worker"] == worker:
            return claim
    return None


def _finished(repo: str, claim: Mapping[str, Any]) -> str:
    """What shows that this job's work arrived, or nothing while it has not."""
    rows = core.store().read(
        "SELECT number, kind, head, verdict, verdict_head, conflict, branch, body, title"
        " FROM factory_board_item WHERE repo = :repo AND (number = :number OR kind = 'pr')",
        {"repo": repo, "number": claim["number"]},
    )
    item = next((row for row in rows if int(row["number"]) == int(claim["number"])), None)
    if item is None:
        return "The item closed."
    action = str(claim["action"])
    if action == "implement":
        labels: dict[int, set[str]] = {}
        for row in core.store().read(
            "SELECT number, name FROM factory_board_label WHERE repo = :repo", {"repo": repo}
        ):
            labels.setdefault(int(row["number"]), set()).add(str(row["name"]))
        opened = any(
            row["kind"] == "pr"
            and _linked(row, labels.get(int(row["number"]), set())) == int(claim["number"])
            for row in rows
        )
        return FINISHED[action] if opened else ""
    if item["head"] != claim["head"]:
        return "New commits are pushed."
    if action == "ci-repair":
        states = {
            str(row["state"])
            for row in core.store().read(
                "SELECT DISTINCT state FROM factory_board_check"
                " WHERE repo = :repo AND head = :head",
                {"repo": repo, "head": item["head"]},
            )
        }
        return FINISHED[action] if states and not states & {"failed", "running"} else ""
    if action == "merge-conflict" and not item["conflict"]:
        return FINISHED[action]
    if action == "review-findings" and item["verdict"] == "approve":
        return FINISHED[action]
    if action == "review" and item["verdict"] and item["verdict_head"] == item["head"]:
        return FINISHED[action]
    return ""


def _end(repo: str, claim: Mapping[str, Any], result: str, note: str) -> bool:
    """Record what happened, then release. False while the claim is still held.

    Work that arrives before a release goes through turns `gave-up` into `done`.
    """
    claim_id, agent, worker = (str(claim[key]) for key in ("claim_id", "agent", "worker"))
    note = " ".join(note.split())
    core.store().batch(
        [
            (
                "INSERT INTO factory_board_outcome"
                " (claim_id, repo, agent, worker, number, action, head, result, note, at)"
                " VALUES (:claim, :repo, :agent, :worker, :number, :action, :head, :result, :note,"
                " unixepoch()) ON CONFLICT (claim_id) DO UPDATE SET result = excluded.result,"
                " note = excluded.note WHERE excluded.result = 'done'",
                {
                    "claim": claim_id,
                    "repo": repo,
                    "agent": agent,
                    "worker": worker,
                    "number": claim["number"],
                    "action": claim["action"],
                    "head": claim["head"],
                    "result": result,
                    "note": note,
                },
            )
        ]
    )
    external_lease_action(repo, worker, agent, claim_id, operation="release", evidence=note)
    # A refused release may mean the claim is already gone. Only the store knows.
    held = core.store().read(
        "SELECT 1 AS held FROM factory_lease WHERE claim_id = :claim LIMIT 1", {"claim": claim_id}
    )
    return not held


def _claim_next(repo: str, agent: str, worker: str) -> bool:
    """Claim the first free job for this worker. False when there is none."""
    if cursors.paused(repo):
        return False
    held = _held(repo)
    outcomes = [
        dict(row) | {"number": int(row["number"])}
        for row in core.store().read(
            "SELECT agent, number, action, head, result, at FROM factory_board_outcome"
            " WHERE repo = :repo",
            {"repo": repo},
        )
    ]
    now = int(time.time())
    done = said_done(repo)
    listed = jobs(repo)
    # Independent review is a preference: own work comes only after everything else.
    offers = [j for j in listed if _allowed(repo, agent, j, outcomes, now=now)]
    offers += [j for j in listed if j not in offers and _allowed(repo, agent, j, outcomes, own=True, now=now)]
    for job in offers:
        if job.number in done or held & set(job.targets):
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
            return True
    return False


def _answer(repo: str, ask: Mapping[str, Any]) -> str:
    """Do what one ask wants. Returns `answered`, `none` when there is no job, or
    `wait` while the last job has not ended."""
    agent, worker = str(ask["agent"]), str(ask["worker"])
    mine = current(repo, agent, worker)
    if ask["action"] == "stuck":
        reason = str(ask["note"]) or "No reason given."
        return "answered" if not mine or _end(repo, mine, "gave-up", reason) else "wait"
    if mine and not mine["live"]:
        if not _end(repo, mine, "gave-up", OUT_OF_TIME):
            return "wait"
        mine = None
    if not mine:
        return "answered" if _claim_next(repo, agent, worker) else "none"
    if int(mine["expires_at"]) < int(ask["at"]) + 3600:
        # Asking again while the job is still open keeps it for another hour.
        external_lease_action(repo, worker, agent, str(mine["claim_id"]), operation="renew")
    return "answered" if int(ask["at"]) < int(time.time()) - ASK_SECONDS else "wait"


def settle(repo: str) -> None:
    """Take in every new delivery, end the jobs whose work arrived, then answer the asks."""
    with items.LOCK:
        items.refresh(repo)
        releasing = set()
        for claim in claims(repo):
            if (note := _finished(repo, claim)) and not _end(repo, claim, "done", note):
                releasing.add((str(claim["agent"]), str(claim["worker"])))
        db = core.store()
        for ask in db.read(
            # A worker that said it is stuck no longer wants what it asked before that.
            "SELECT delivery, position, agent, worker, action, note, at FROM factory_board_ask a"
            " WHERE repo = :repo AND answered = 0 AND NOT (action = 'next' AND EXISTS ("
            "SELECT 1 FROM factory_board_ask b WHERE b.repo = a.repo AND b.agent = a.agent"
            " AND b.worker = a.worker AND b.action = 'stuck'"
            " AND (b.delivery, b.position) > (a.delivery, a.position)))"
            " ORDER BY delivery, position",
            {"repo": repo},
        ):
            if (str(ask["agent"]), str(ask["worker"])) in releasing:
                continue  # its last job is over but not released yet: answer on the next pass
            if (answer := _answer(repo, ask)) != "wait":
                # An answer also settles what this worker asked before it.
                db.batch(
                    [
                        (
                            "UPDATE factory_board_ask SET answered = 1, found_none = :none"
                            " WHERE repo = :repo"
                            " AND agent = :agent AND worker = :worker"
                            " AND (delivery, position) <= (:delivery, :position)",
                            {
                                "repo": repo,
                                "agent": ask["agent"],
                                "worker": ask["worker"],
                                "none": int(answer == "none"),
                                "delivery": ask["delivery"],
                                "position": ask["position"],
                            },
                        )
                    ]
                )
        for claim in claims(repo):
            if not claim["live"]:
                _end(repo, claim, "gave-up", OUT_OF_TIME)
        items.prune(repo)


def last_end(repo: str, agent: str, worker: str) -> dict[str, Any] | None:
    """How this worker's newest finished job ended."""
    rows = core.store().read(
        "SELECT number, note, at FROM factory_board_outcome WHERE repo = :repo"
        " AND agent = :agent AND worker = :worker ORDER BY at DESC, rowid DESC LIMIT 1",
        {"repo": repo, "agent": agent, "worker": worker},
    )
    return dict(rows[0]) if rows else None


def holding(repo: str, agent: str, worker: str) -> tuple[Job, dict[str, Any]] | None:
    """The job this worker has now."""
    mine = current(repo, agent, worker)
    if mine is None:
        return None
    number = int(mine["number"])
    for job in jobs(repo):
        if job.number == number and job.action == mine["action"]:
            return job, mine
    rows = core.store().read(
        "SELECT kind, title, branch FROM factory_board_item WHERE repo = :repo AND number = :n",
        {"repo": repo, "n": number},
    )
    if not rows:
        return None
    kind, title, branch = (str(rows[0][key]) for key in ("kind", "title", "branch"))
    return Job(number, kind, str(mine["action"]), title, str(mine["head"]), branch), mine
