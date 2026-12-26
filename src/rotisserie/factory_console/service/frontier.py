"""Read-only ranked execution frontier for agents outside the factory fleet.

All eligibility and ordering come from the installed controller's work policy.
A candidate is never a lease, and missing store evidence cannot be treated as
a free claim. The write boundary belongs to the trusted controller, not here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, Obj, string
from rotisserie.factory_console.service import providers, queue, store_claims
from rotisserie.factory_console.service import ready as ready_service
from rotisserie.factory_console.service.queue_gates import pr_gate_texts

SCHEMA_VERSION = 1
FRESH_FOR = timedelta(seconds=60)
_active_leases = store_claims.active_leases


@dataclass(frozen=True)
class Offer:
    rank: int
    target: str
    url: str
    title: str
    action: str
    instruction: str
    reason: str
    status: str  # candidate | held
    hold_reasons: tuple[str, ...]
    lane: int
    priority: int
    prerequisites: tuple[str, ...]
    blocked_by: tuple[str, ...]
    head_sha: str | None
    owner: str | None
    lease: dict[str, object] | None
    capacity: dict[str, int]
    parallel_group: str
    parallel_confidence: str
    provenance: dict[str, object]
    stage: str = ""
    ready: bool = False
    urgent_reserve_targets: tuple[int, ...] = ()


@dataclass(frozen=True)
class Frontier:
    schema_version: int
    repository: str
    generated_at: str
    expires_at: str
    authoritative_claim_available: bool
    authority_note: str
    offers: tuple[Offer, ...]
    holds: tuple[dict[str, object], ...]
    cycles: tuple[tuple[int, ...], ...] = ()
    store_checked: bool = False
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "requires_claim": True,
            "claim_authority": "trusted Rotisserie controller / store fenced lease",
            "disclaimer": (
                "Candidates are read-only. A GitHub label or this response does not "
                "reserve work. Requery and acquire a trusted fenced claim before acting."
            ),
        }


RETRY_HISTORY_UNAVAILABLE = (
    "The factory's retry history could not be read; the controller starts no new issue "
    "work without it"
)


def _retry_history(github: GitHub, core: Any, now: datetime) -> list[Any] | None:
    """The controller's no-diff retry records, read the way the controller reads them.

    Uses the same trusted comment window and parser as the dispatcher, so an
    issue or PR the controller has retired for repeated empty attempts is not
    offered here either. ``None`` means unknown, which holds issue intake.
    """
    epoch = int(now.timestamp())
    since_epoch = epoch - int(core.FACTORY_NO_DIFF_RETRY_RESET_SECONDS)
    since = datetime.fromtimestamp(since_epoch - since_epoch % 60, tz=UTC)
    path = f"repos/{github.repo}/issues/comments?since={since:%Y-%m-%dT%H:%M:%SZ}&per_page=100"
    try:
        pages = json.loads(github.gh("api", "--paginate", "--slurp", path))
    except GitHubError, ValueError:
        return None
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    comments = [comment for page in pages for comment in page if isinstance(comment, dict)]
    try:
        durable = runtime.module("factory_failed_handoff_receipts").read(github.repo, since_epoch)
    except RuntimeError:
        return None
    records: list[Any] = core.parse_no_diff_attempts_from_comments(
        comments, now_epoch=epoch, durable_failures=durable
    )
    return records


def _number(row: Obj) -> int:
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ValueError("A factory work row has no valid issue/PR number")
    return number


def _labels(core: Any, row: Obj) -> set[str]:
    return set(core.labels_of(row))


def from_snapshot(
    repository: str,
    *,
    now: datetime,
    issues: list[Obj],
    prs: list[Obj],
    candidates: list[Any],
    issue_verdicts: dict[int, queue.Verdict],
    leases: dict[int, dict[str, object]],
    lease_problem: str,
    review_limit: int,
    wip_limit: int,
    review_backlog: int,
    pr_wip: int,
    issue_hold: str = "",
    pool_held: Mapping[str, str] | None = None,
    cycles: tuple[tuple[int, ...], ...] = (),
    store_checked: bool = False,
    notes: tuple[str, ...] = (),
) -> Frontier:
    """Pure projection of the same already-ranked controller candidates.

    This function never upgrades a label-derived owner into a verified lease.
    Unknown lease state blocks every claim, while leaving candidates inspectable.
    """
    core = runtime.module("factory_work_policy")
    issues_by_number = {_number(row): row for row in issues}
    prs_by_number = {_number(row): row for row in prs}
    # An expired lease holds nothing; one with no recorded state stays a hold.
    leases = {n: lease for n, lease in leases.items() if lease.get("active") is not False}
    active_targets = set(leases)
    offers: list[Offer] = []
    for position, candidate in enumerate(candidates, 1):
        kind = str(candidate.kind)
        number = int(candidate.number)
        row = (issues_by_number if kind == "issue" else prs_by_number).get(number)
        if row is None:
            continue
        labels = _labels(core, row)
        owner = core.owner_of(labels)
        action = (
            "implement"
            if kind == "issue"
            else core.completion_action_for(candidate.stage, bool(candidate.conflicted))
        )
        blockers: list[str] = []
        held_by_pool = (pool_held or {}).get(f"{kind}:{number}")
        if held_by_pool:
            blockers.append(held_by_pool)
        if action is None:
            blockers.append("No executable controller action for the current PR stage")
            action = "inspect"
        # Lease-first display: when the store answered (no lease_problem) an
        # owner label alone never blocks -- the store lease check below
        # decides. Labels are consulted only when the store was not
        # consulted, and then the unknown-lease hold already applies.
        if lease_problem and owner not in (None, "", "factory:unowned"):
            blockers.append(f"GitHub still identifies an owner: {owner}")
        unknown = [lease_problem] if lease_problem else []
        touched = [number]
        if kind == "pr" and candidate.linked_issue is not None:
            touched.append(int(candidate.linked_issue))
        claimed = [n for n in touched if n in active_targets]
        if claimed:
            blockers.append(store_claims.held_text(claimed))
        dependencies: set[int] = set()
        if kind == "issue" and issue_hold:
            unknown.append(issue_hold)
        if kind == "issue":
            verdict = issue_verdicts.get(number)
            if verdict is None:
                blockers.append("No complete issue eligibility verdict")
            elif verdict.status != "ready":
                blockers.extend(reason.text for reason in verdict.reasons)
            dependencies = core.parse_declared_dependencies(string(row, "body"), repository)
        if kind == "pr" and not string(row, "headRefOid"):
            blockers.append("Missing exact pull-request head SHA")
        if (
            kind == "pr"
            and len(
                [
                    label
                    for label in labels
                    if label
                    in (
                        "factory:review",
                        "factory:ci",
                        "factory:changes-requested",
                        "factory:ready",
                        "factory:blocked",
                        "factory:building",
                    )
                ]
            )
            != 1
        ):
            blockers.append("PR stage is ambiguous; reconcile lifecycle labels")
        if action == "review" and candidate.head_contributors:
            # A known contributor may still be a valid reviewer on another PR;
            # the trusted reviewer selector checks that specific identity.
            independence = "must verify selected reviewer against recorded authors"
        elif action == "review":
            independence = "unknown author provenance must use current review policy"
        else:
            independence = "not a review action"
        url = f"https://github.com/{repository}/{'issues' if kind == 'issue' else 'pull'}/{number}"
        goal = {
            "implement": "Implement the issue's acceptance criteria and produce a PR",
            "review": (
                "Source-only independent review of the assigned head: the controller "
                "verified all required CI passed before assigning it. Do not run or "
                "rerun tests or CI, poll check state, edit code, rebase, or merge; "
                "report valid source findings"
            ),
            "ci-repair": "Repair this PR's own failing checks without broadening scope",
            "review-findings": "Resolve verified review findings on this PR",
            "merge-conflict": "Resolve its merge conflicts and rerun exact-head checks",
        }.get(action, "Inspect the current stage; controller authorization is required")
        reason = f"controller lane {candidate.lane}, priority {candidate.priority}"
        lease = next((leases[n] for n in touched if n in leases), None)
        offers.append(
            Offer(
                rank=position,
                target=f"{kind}:{number}",
                url=url,
                title=string(row, "title"),
                action=action,
                instruction=goal,
                reason=reason,
                status="held" if blockers or unknown else "candidate",
                hold_reasons=tuple(dict.fromkeys([*blockers, *unknown])),
                lane=int(candidate.lane),
                priority=int(candidate.priority),
                prerequisites=tuple(f"issue:{n}" for n in sorted(dependencies)),
                blocked_by=tuple(
                    f"issue:{n}" for n in sorted(n for n in dependencies if n in issues_by_number)
                ),
                head_sha=string(row, "headRefOid") or None if kind == "pr" else None,
                owner=owner,
                lease=lease,
                capacity={
                    "review_backlog": review_backlog,
                    "review_limit": review_limit,
                    "pr_wip": pr_wip,
                    "wip_limit": wip_limit,
                },
                parallel_group=f"isolated:{kind}:{number}",
                parallel_confidence=(
                    "unknown: independent targets do not prove disjoint files, "
                    "dependencies, or provider capacity"
                ),
                provenance={
                    "producer": candidate.producer_worker or None,
                    "head_contributors": sorted(candidate.head_contributors),
                    "review_independence": independence,
                },
                stage=str(candidate.stage or ("new" if kind == "issue" else "")),
                ready=not blockers,
                urgent_reserve_targets=getattr(candidate, "urgent_reserve_targets", ()),
            )
        )
    represented = {offer.target for offer in offers}
    holds: list[dict[str, object]] = []
    for row in issues:
        number = _number(row)
        if f"issue:{number}" in represented:
            continue
        verdict = issue_verdicts.get(number)
        reasons = [reason.text for reason in verdict.reasons] if verdict else []
        pooled = (pool_held or {}).get(f"issue:{number}")
        if pooled and pooled not in reasons:
            reasons.insert(0, pooled)
        holds.append(
            {
                **({"lease": leases[number]} if number in leases else {}),
                "target": f"issue:{number}",
                "url": f"https://github.com/{repository}/issues/{number}",
                "status": verdict.status if verdict and not pooled else "held",
                "reasons": reasons or ["Not admitted by the controller's current policy"],
            }
        )
    for row in prs:
        number = _number(row)
        if f"pr:{number}" not in represented:
            pooled = (pool_held or {}).get(f"pr:{number}")
            holds.append(
                {
                    **({"lease": leases[number]} if number in leases else {}),
                    "target": f"pr:{number}",
                    "url": f"https://github.com/{repository}/pull/{number}",
                    "status": "waiting",
                    "reasons": [
                        pooled or "No executable action selected for this PR at this stage"
                    ],
                }
            )
    instant = now.astimezone(UTC)
    return Frontier(
        SCHEMA_VERSION,
        repository,
        instant.isoformat(),
        (instant + FRESH_FOR).isoformat(),
        not bool(lease_problem),
        lease_problem or "store leases inspected, but no work has been reserved",
        tuple(offers),
        tuple(holds),
        cycles,
        store_checked,
        notes,
    )


def _ranked_pool(
    github: GitHub,
    board: queue.Board,
    variables: Mapping[str, str],
    now: datetime,
    refused: dict[str, tuple[object, ...]] | None = None,
) -> tuple[Any, list[Any] | None, ready_service.StoreInputs]:
    """The dispatcher's pool over one board; ``ready`` and ``why`` both read it."""
    core = runtime.module("factory_work_policy")
    attempts = _retry_history(github, core, now)
    # Imported before the store overlay joins the path, so the pool is this console's.
    ready_pool = runtime.module("factory_ready").pool
    with ready_service.store_inputs(github.repo, board.issues, board.prs) as store:
        found = ready_pool(
            board.issues,
            store.prs,
            attempt_records=attempts,
            external_wip=board.external_wip,
            intake=board.admitted(),
            links=store.links,
            holds=store.holds,
            rank=core.build_candidates,
            repository=github.repo,
            pr_wip_limit=board.pr_wip_limit,
            review_backlog_limit=board.review_backlog_limit,
            wip_limits=board.wip_limits,
            incidents=core.declared_incidents(dict(variables)),
            refused=refused,
        )
    return found, attempts, store


def _with_hold(verdict: queue.Verdict, hold: str | None) -> queue.Verdict:
    """Add a pool hold (retry limit, store link) to an otherwise startable issue."""
    if not hold or verdict.status == "not-eligible":
        return verdict
    reason = queue.Reason("pool-hold", hold)
    return queue.Verdict("waiting", (*verdict.reasons, reason))


def why_queue(github: GitHub, *, now: datetime, variables: Mapping[str, str]) -> queue.QueueSummary:
    """Every open issue's verdict, holding what ``ready`` holds.

    Read the same rolling failure history once for the entire queue, not per issue.
    """
    summary = queue.summarize_queue(github, now=int(now.timestamp()), variables=variables)
    found, _, _ = _ranked_pool(github, summary.board, variables, now)
    entries = tuple(
        replace(entry, verdict=_with_hold(entry.verdict, found.held.get(f"issue:{entry.issue}")))
        for entry in summary.entries
    )
    return replace(summary, entries=entries)


def why_issue(
    github: GitHub, number: int, *, now: datetime, variables: Mapping[str, str], board: queue.Board
) -> queue.IssueAnswer:
    """One issue's verdict, holding what ``ready`` holds."""
    answer = queue.answer_issue(
        github, number, now=int(now.timestamp()), variables=variables, board=board
    )
    found, _, store = _ranked_pool(github, board, variables, now)
    graph = runtime.module("factory_deps").graph(board.issues, store.links, repository=github.repo)
    hold = found.held.get(f"issue:{number}")
    if hold == graph.reason(number):
        hold = None  # ``why`` prints dependency links itself
    return replace(answer, verdict=_with_hold(answer.verdict, hold))


def capture(github: GitHub, *, now: datetime) -> Frontier:
    """Read existing GitHub/controller eligibility, ranking and store lease state."""
    variables = providers.repository_variables(github)
    # Shared store target keys record external ownership. One read serves the
    # open-work count, the per-issue verdicts and the offers.
    leases, problem = _active_leases(github.repo)
    summary = queue.summarize_queue(
        github,
        now=int(now.timestamp()),
        variables=variables,
        claims=store_claims.Claims(leases, problem),
    )
    board = summary.board
    # This is precisely the installed factory policy's deterministic candidate
    # order. In-flight Jev overrides remain controller-owned, never simulated.
    if len(board.issues) >= 1000 or len(board.prs) >= 500:
        # gh list --limit is a cap, not proof that the server has no more rows.
        # A partial graph may conceal a higher-priority item or active PR.
        problem = (
            "GitHub open issue/PR listing reached its pagination cap; "
            "a complete work view cannot be established" + (f"; {problem}" if problem else "")
        )
    refused: dict[str, tuple[object, ...]] = {}
    found, attempts, store = _ranked_pool(github, board, variables, now, refused)
    by_issue = {entry.issue: entry.verdict for entry in summary.entries}
    rows_for_counts: list[Mapping[str, object]] = list(board.prs)
    return from_snapshot(
        github.repo,
        now=now,
        issues=board.issues,
        prs=board.prs,
        candidates=list(found.ranked),
        issue_verdicts=by_issue,
        leases=leases,
        lease_problem=problem,
        issue_hold="" if attempts is not None else RETRY_HISTORY_UNAVAILABLE,
        review_limit=board.review_backlog_limit,
        wip_limit=board.pr_wip_limit,
        review_backlog=len(runtime.completion_backlog(rows_for_counts)),
        pr_wip=runtime.pr_wip_count(rows_for_counts),
        pool_held={**pr_gate_texts(refused), **found.held},
        cycles=tuple(found.cycles),
        store_checked=store.checked,
        notes=(store.note,) if store.note else (),
    )
