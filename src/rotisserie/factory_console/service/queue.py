"""Queue eligibility: why the factory is or is not picking up an issue.

Front-end neutral: functions here read GitHub and return typed results with
structured reasons. The CLI (``baste why``) only renders them.

Every answer comes from the dispatcher's own rules: the shared eligibility
module, the controller's backpressure gates, and Rotisserie's intake decision,
run over the same GitHub rows the controller reads. Nothing is re-implemented
here except the wording.
"""

from __future__ import annotations

import base64
import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field

from rotisserie.factory_console import rest_listing, runtime
from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    Obj,
    items,
    obj,
    string,
)
from rotisserie.factory_console.service import board_blockers, parked, store_claims
from rotisserie.factory_console.service.queue_gates import Reason as Reason
from rotisserie.factory_console.service.queue_gates import gate_lines

# The exact fields the controller's own discovery reads (factory-work-controller.py).
ISSUE_FIELDS = "number,title,body,labels,createdAt,updatedAt"
PR_FIELDS = (
    "number,title,body,labels,headRefName,headRefOid,createdAt,updatedAt,"
    "isDraft,mergeable,mergeStateStatus,isCrossRepository,baseRefName"
)
CONTROL_PATH = ".github/factory-rotisserie-control.json"
SHA = re.compile(r"^[0-9a-f]{40}$")

INTAKE_WORDS = {
    "backpressure": "the factory is finishing open pull requests before starting new issues",
    "capacity": "no worker capacity is free for new issues",
    "dependency_incomplete": "an issue it depends on is still open",
    "human_boundary": "it needs a person (manual-only, blocked, epic/PRD, done or excluded)",
    "implementation_exists": "a pull request already implements it",
    "active_lease": "a worker already holds it",
    "not_open": "it is not open",
    "parent_work": "it is parent work, not a task",
    "product_exclusion": "it is excluded from automatic work",
    "blocked": "it is labeled blocked",
    "terminal": "it is already finished",
    "retry_budget_exhausted": "its retry budget is spent",
    "selector_metadata_missing": "it lacks the labels the selector needs",
}


@dataclass
class Board:
    """One read of open work, as the controller would see it at this moment."""

    issues: list[Obj]
    prs: list[Obj]
    pr_wip_limit: int
    review_backlog_limit: int
    # None: legacy lane, no intake restriction. Otherwise number -> (eligible, reasons).
    intake: dict[int, tuple[bool, tuple[str, ...]]] | None
    intake_problem: str = ""
    incidents: dict[int, int] = field(default_factory=dict)
    claims: store_claims.Claims = field(default_factory=store_claims.Claims)
    wip_limits: dict[str, int] = field(default_factory=dict)
    repository: str | None = None

    @property
    def external_wip(self) -> int:
        return store_claims.live_external_wip(self.claims.leases)

    def admitted(self) -> set[int] | None:
        if self.intake is None:
            return None
        return {number for number, (eligible, _) in self.intake.items() if eligible}


def _rows(raw: str) -> list[Obj]:
    try:
        value: JSON = json.loads(raw)
    except ValueError:
        raise GitHubError("GitHub returned something that is not JSON.") from None
    return items(value)


def read_board(
    github: GitHub,
    variables: dict[str, str],
    now: int,
    looping: frozenset[int] = frozenset(),
    claims: store_claims.Claims | None = None,
) -> Board:
    listing = ("list", "--repo", github.repo, "--state", "open", "--json")
    issues = _rows(github.gh("issue", *listing, ISSUE_FIELDS, "--limit", "1000"))
    issues = runtime.module("factory_split_identity").annotate(github.repo, issues)
    prs = _rows(github.gh("pr", *listing, PR_FIELDS, "--limit", "500"))
    wip_limit = runtime.setting_integer("FACTORY_PR_WIP_LIMIT", variables)
    backlog_limit = runtime.setting_integer("FACTORY_REVIEW_BACKLOG_LIMIT", variables)
    declared = runtime.module("factory_work_policy").declared_incidents(variables)
    hot = frozenset(runtime.module("factory_incident").active(issues, declared))
    prs = parked.stamp(github, prs, backlog_limit, now, looping, hot)
    board = Board(issues, prs, wip_limit, backlog_limit, intake={}, repository=github.repo)
    board.incidents = declared
    board.claims = claims or store_claims.Claims(*store_claims.active_leases(github.repo))
    board.wip_limits = {
        action: runtime.setting_integer(f"FACTORY_WIP_{action.upper()}", variables)
        for action in ("implement", "review", "findings", "repair")
    }
    if github.rest_only and any(rest_listing.merge_state_unavailable(row) for row in prs):
        board.intake_problem = (
            "GitHub REST could not verify merge state for every open pull request"
        )
    else:
        _read_intake(github, board, now)
    return board


def _read_intake(github: GitHub, board: Board, now: int) -> None:
    """Run Rotisserie's intake decision; on any failure admit nothing, like the controller."""
    try:
        revision = string(obj(github.repo_api("commits/HEAD")), "sha").lower()
        if not SHA.fullmatch(revision):
            raise ValueError("could not read the default branch's commit")
        raw = obj(github.repo_api(f"contents/{CONTROL_PATH}?ref={revision}"))
        control: object = json.loads(base64.b64decode(string(raw, "content")).decode())
        board.intake = runtime.intake_verdicts(
            control,
            list(board.issues),
            list(board.prs),
            repository=github.repo,
            revision=revision,
            now=now,
            pr_wip_limit=board.pr_wip_limit,
            review_backlog_limit=board.review_backlog_limit,
        )
    except GitHubNotFoundError:
        board.intake = {}
        board.intake_problem = f"{CONTROL_PATH} is missing, so the factory admits no new issues"
    except runtime.INTAKE_ERRORS as exc:
        board.intake = {}
        board.intake_problem = f"the intake decision could not be made ({exc})"


def open_blocker(github: GitHub, number: int) -> tuple[bool, str]:
    """GitHub's own dependency links. Unreadable counts as blocked, like the controller."""
    try:
        rows = items(github.repo_api(f"issues/{number}/dependencies/blocked_by?per_page=100"))
    except GitHubError:
        return True, "GitHub's dependency list could not be read, which counts as blocked"
    open_numbers = [
        str(row.get("number")) for row in rows if string(row, "state").lower() == "open"
    ]
    if not open_numbers:
        return False, ""
    return True, "GitHub lists open blocking issues: " + ", ".join(f"#{n}" for n in open_numbers)


def issue_row(github: GitHub, board: Board, number: int) -> Obj:
    """The issue as the controller sees it; closed issues are fetched directly."""
    for row in board.issues:
        if row.get("number") == number:
            return row
    raw = obj(github.repo_api(f"issues/{number}"))
    if "pull_request" in raw:
        raise ValueError(
            f"#{number} is a pull request. 'why' explains issues; "
            f"see 'baste status' for pull requests."
        )
    return {
        "number": number,
        "title": string(raw, "title"),
        "body": string(raw, "body"),
        "labels": raw.get("labels") or [],
        "state": string(raw, "state").upper() or "OPEN",
        "createdAt": string(raw, "created_at"),
        "updatedAt": string(raw, "updated_at"),
    }


def rank(board: Board) -> object:
    """One ranking pass over the board, for callers that explain many issues.

    Passed in, never stored on the board, so a changed board cannot get a stale answer.
    """
    return runtime.module("factory_work_policy").board_ranking(
        [dict(row) for row in board.issues],
        [dict(row) for row in board.prs],
        pr_wip_limit=board.pr_wip_limit,
        review_backlog_limit=board.review_backlog_limit,
        wip_limits=board.wip_limits,
        external_wip=board.external_wip,
        incidents=board.incidents,
        repository=board.repository,
    )


def explain(
    board: Board, row: Obj, *, blocker: bool | None, ranking: object = None
) -> runtime.Explanation:
    number = row.get("number")
    assert isinstance(number, int)
    issues = (
        board.issues
        if any(r.get("number") == number for r in board.issues)
        else [
            *board.issues,
            row,
        ]
    )
    return runtime.explain_issue(
        number,
        row,
        issues=list(issues),
        prs=list(board.prs),
        intake=board.admitted(),
        open_blocker=blocker,
        pr_wip_limit=board.pr_wip_limit,
        review_backlog_limit=board.review_backlog_limit,
        incidents=board.incidents,
        external_wip=board.external_wip,
        wip_limits=board.wip_limits,
        ranking=ranking,
        repository=board.repository,
    )


# Verdicts in operator words ------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """One issue's answer: can it start, and if not, what stops it."""

    status: str  # ready | waiting | not-eligible
    reasons: tuple[Reason, ...]

    @property
    def category(self) -> str:
        """The first reason's code, for grouping; ``ready`` when nothing stops it."""
        return self.reasons[0].code if self.reasons else "ready"


def verdict(
    explanation: runtime.Explanation,
    board: Board,
    *,
    blocker_detail: str = "",
) -> Verdict:
    lines: list[Reason] = []
    for reason in explanation.reasons:
        lines.extend(_reason_lines(reason, explanation, board, blocker_detail))
    if explanation.intake == "not-authorized":
        # Intake restates most static reasons; add only what it knows beyond them.
        known = {item.code for item in lines}
        known |= {str(gate.get("gate")) for gate in explanation.refused}
        lines.extend(_intake_lines(explanation.issue, board, known))
    lines.extend(gate_lines(explanation, pacing=False))
    if explanation.issue in store_claims.holding(board.claims.leases) and all(
        item.code != "held" for item in lines
    ):
        lines.append(Reason("claimed", store_claims.held_text([explanation.issue])))
    if lines and any(item.code != "backpressure" for item in lines):
        return Verdict("not-eligible", tuple(lines))
    # Only pacing stands in the way: name the limit and its numbers.
    held = gate_lines(explanation, pacing=True) or lines
    if held:
        return Verdict("waiting", tuple(held))
    return Verdict("ready", ())


def _reason_lines(
    reason: str, explanation: runtime.Explanation, board: Board, blocker_detail: str
) -> list[Reason]:
    if reason.startswith("eligible: "):
        return []
    if reason.endswith(", not open"):
        return [Reason("closed", "It is closed.")]
    if reason.endswith("non-executable product exclusion"):
        if explanation.intake == "not-authorized":
            return []  # an intake refusal; explained by _intake_lines
        return [Reason("excluded", "It is on the factory's do-not-execute list.")]
    if reason.startswith("labeled epic/prd"):
        return [Reason("parent", "It is an epic or PRD (parent work), not a task.")]
    if reason.startswith("structured manual-only"):
        return [
            Reason(
                "manual-only",
                "Its description marks it manual-only. The factory never overrides that, "
                "even with --force.",
            )
        ]
    if reason.startswith("body declares a product-acceptance parent"):
        return [
            Reason("parent", "It is a product-acceptance parent; its child issues are the work.")
        ]
    if reason.startswith("blocked labels present: "):
        labels = reason.removeprefix("blocked labels present: ")
        return [Reason("blocked", f"It is labeled {labels}.")]
    if reason.startswith("terminal label present: "):
        labels = reason.removeprefix("terminal label present: ")
        return [Reason("finished", f"It is already marked finished ({labels}).")]
    if reason.startswith("active factory lease held by "):
        owner = reason.removeprefix("active factory lease held by ")
        worker = owner.removeprefix("factory:")
        if worker == "local":
            who = "A local worker"
        else:
            provider = runtime.provider_for_worker(worker)
            who = f"Worker {worker}" + (f" ({provider.name})" if provider else "")
        return [Reason("held", f"{who} is already on it.")]
    if reason.startswith("unresolved dependencies: "):
        waiting = reason.removeprefix("unresolved dependencies: ")
        numbers = tuple(int(n) for n in re.findall(r"#(\d+)", waiting))
        return [Reason("dependency", f"It depends on {waiting}, still open.", issues=numbers)]
    if reason == "an open canonical PR already owns this issue":
        prs = ", ".join(f"#{n}" for n in explanation.owning_prs) or "an open pull request"
        return [
            Reason(
                "has-pr",
                f"Pull request {prs} already implements it; work continues there.",
                prs=explanation.owning_prs,
            )
        ]
    if reason == "a live open dependency blocker is reported by GitHub":
        text = (blocker_detail or "GitHub lists an open blocking issue") + "."
        numbers = tuple(int(n) for n in re.findall(r"#(\d+)", blocker_detail))
        return [Reason("dependency", text, issues=numbers)]
    if reason.startswith("issue requires the dedicated branch "):
        branch = reason.removeprefix("issue requires the dedicated branch ")
        return [
            Reason(
                "dedicated-branch",
                f"Its deliverable must land through the dedicated {branch} branch; the "
                "ordinary implementation lane is held.",
            )
        ]
    return [Reason("other", reason)]


# Intake block codes already covered when the static rules gave one of these reasons.
INTAKE_RESTATES = {
    "human_boundary": {"manual-only", "blocked", "finished", "parent", "excluded"},
    "dependency_incomplete": {"dependency"},
    "implementation_exists": {"has-pr"},
    "active_lease": {"held"},
    "not_open": {"closed"},
    "parent_work": {"parent"},
    "blocked": {"blocked"},
    "terminal": {"finished"},
    "adopter_policy": {"partial-pr", "needs-split"},
}


def _intake_lines(number: int, board: Board, known: set[str]) -> list[Reason]:
    if board.intake_problem:
        return [
            Reason("intake", f"Rotisserie intake admits nothing right now: {board.intake_problem}.")
        ]
    _, codes = (board.intake or {}).get(number, (False, ()))
    fresh = [code for code in codes if not INTAKE_RESTATES.get(code, set()) & known]
    if codes and not fresh:
        return []
    if not codes:
        return [] if known else [Reason("intake", "Rotisserie's intake decision did not admit it.")]
    category = "backpressure" if fresh == ["backpressure"] else "intake"
    words = "; ".join(INTAKE_WORDS.get(code, code.replace("_", " ")) for code in fresh)
    return [Reason(category, f"Rotisserie intake is holding it: {words}.")]


def sweep(github: GitHub, board: Board) -> list[tuple[Obj, Verdict]]:
    """Every open issue's verdict; live dependency links are read for the eligible ones."""
    ranking = rank(board)
    first = [(row, explain(board, row, blocker=None, ranking=ranking)) for row in board.issues]
    candidates = [(row, item) for row, item in first if item.eligible]

    blockers = board_blockers.read(github, [_number(row) for row, _ in candidates], open_blocker)
    checked = []
    for row, _ in candidates:
        blocked, detail = blockers[_number(row)]
        item = explain(board, row, blocker=blocked, ranking=ranking)
        checked.append((row, verdict(item, board, blocker_detail=detail)))
    rest = [(row, verdict(item, board)) for row, item in first if not item.eligible]
    return checked + rest


# Entry points for front ends (CLI, TUI, web, MCP) ---------------------------------


@dataclass(frozen=True)
class IssueAnswer:
    """The full answer for one issue."""

    issue: int
    title: str
    verdict: Verdict
    explanation: runtime.Explanation
    intake_problem: str

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["status"] = self.verdict.status
        data["category"] = self.verdict.category
        return data


@dataclass(frozen=True)
class QueueEntry:
    issue: int
    title: str
    verdict: Verdict


@dataclass(frozen=True)
class QueueSummary:
    """Every open issue's verdict, plus the board it was computed from."""

    entries: tuple[QueueEntry, ...]
    board: Board

    @property
    def ready(self) -> tuple[QueueEntry, ...]:
        return tuple(
            sorted(
                (entry for entry in self.entries if entry.verdict.status == "ready"),
                key=lambda entry: entry.issue,
            )
        )

    @property
    def not_starting(self) -> Counter[str]:
        return Counter(
            entry.verdict.category for entry in self.entries if entry.verdict.status != "ready"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "open_issues": len(self.entries),
            "ready": [entry.issue for entry in self.ready],
            "not_starting": dict(self.not_starting),
            "issues": [asdict(entry) for entry in self.entries],
            "intake_problem": self.board.intake_problem or None,
        }


def _number(row: Obj) -> int:
    value = row.get("number")
    assert isinstance(value, int)
    return value


def answer_issue(
    github: GitHub,
    number: int,
    *,
    now: int,
    variables: Mapping[str, str],
    board: Board | None = None,
) -> IssueAnswer:
    board = board or read_board(github, dict(variables), now)
    row = issue_row(github, board, number)
    blocked, detail = open_blocker(github, number)
    explanation = explain(board, row, blocker=blocked)
    return IssueAnswer(
        number,
        string(row, "title"),
        verdict(explanation, board, blocker_detail=detail),
        explanation,
        board.intake_problem,
    )


def summarize_queue(
    github: GitHub,
    *,
    now: int,
    variables: Mapping[str, str],
    claims: store_claims.Claims | None = None,
) -> QueueSummary:
    board = read_board(github, dict(variables), now, claims=claims)
    entries = tuple(
        QueueEntry(_number(row), string(row, "title"), item) for row, item in sweep(github, board)
    )
    return QueueSummary(entries, board)
