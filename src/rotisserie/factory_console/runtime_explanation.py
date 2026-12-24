"""Repository-scoped shared dispatch explanation adapter."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rotisserie.factory_console.runtime import Row


@dataclass(frozen=True)
class Explanation:
    """Why one issue is or is not queue-eligible, from the dispatcher's own rules."""

    issue: int
    eligible: bool
    reasons: tuple[str, ...]
    labels: tuple[str, ...]
    owning_prs: tuple[int, ...]
    pr_wip: int
    pr_wip_limit: int
    review_backlog: int
    review_backlog_limit: int
    bypasses_wip_limit: bool
    bypasses_saturated_review_backlog: bool
    intake: str  # legacy-unrestricted | authorized | not-authorized
    open_blocker: bool | None
    incident_pause: bool = False
    parked: int = 0
    parked_limit: int = 0
    refused: tuple[Row, ...] = ()  # the ranking gates that dropped it


def explain_issue(
    number: int,
    payload: Row,
    *,
    issues: list[Row],
    prs: list[Row],
    intake: set[int] | None,
    open_blocker: bool | None,
    pr_wip_limit: int,
    review_backlog_limit: int,
    incidents: Mapping[int, int] | None = None,
    external_wip: int = 0,
    wip_limits: Mapping[str, int] | None = None,
    ranking: object = None,
    repository: str | None = None,  # same board
) -> Explanation:
    from rotisserie.factory_console import runtime

    report = runtime.module("factory_work_policy").explain_issue_report(
        number,
        dict(payload),
        issues=[dict(row) for row in issues],
        prs=[dict(row) for row in prs],
        no_diff_attempts={},  # no-diff retries never gate intake (#90)
        intake=intake,
        open_blocker=open_blocker,
        pr_wip_limit=pr_wip_limit,
        review_backlog_limit=review_backlog_limit,
        incidents=incidents,
        external_wip=external_wip,
        wip_limits=wip_limits,
        ranking=ranking,
        repository=repository,
    )
    gates = report["dynamic_gates"]
    blocker = gates.get("open_dependency_blocker")
    return Explanation(
        issue=int(report["issue"]),
        eligible=bool(report["eligible"]),
        reasons=tuple(str(item) for item in report["reasons"]),
        labels=tuple(str(item) for item in report["labels"]),
        owning_prs=tuple(int(item) for item in report["open_canonical_prs"]),
        pr_wip=int(gates["factory_pr_wip"]) + external_wip,
        pr_wip_limit=int(gates["factory_pr_wip_limit"]),
        review_backlog=int(gates["review_backlog"]),
        review_backlog_limit=int(gates["review_backlog_limit"]),
        bypasses_wip_limit=bool(gates["bypasses_wip_limit"]),
        bypasses_saturated_review_backlog=bool(gates["bypasses_saturated_review_backlog"]),
        intake=str(gates["rotisserie_intake"]),
        open_blocker=None if blocker is None else bool(blocker),
        incident_pause=bool(gates.get("incident_intake_pause")),
        parked=int(gates.get("parked_prs", 0)),
        parked_limit=int(gates.get("parked_pr_limit", 0)),
        refused=tuple(dict(gate) for gate in report.get("refused", ())),
    )
