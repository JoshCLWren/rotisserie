"""Operator words for what holds an issue back.

The dispatcher's policy decides which gate dropped an issue and with what
numbers (``explain_issue_report``'s ``refused``); this module only words it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import parked

# Gates that pace work which is otherwise eligible; the rest are the issue's own.
PACING = ("incident", "wip-limit", "implement-budget", "review-budget", "review-limit")


@dataclass(frozen=True)
class Reason:
    """One thing standing between an issue and a worker.

    ``code`` is stable (see ``CATEGORY_WORDS``) for front ends to switch on;
    ``text`` is the default English sentence. ``issues``/``prs`` name the
    items involved and ``setting`` the factory setting that governs it.
    """

    code: str
    text: str
    issues: tuple[int, ...] = ()
    prs: tuple[int, ...] = ()
    setting: str | None = None


# Part of the hold text for an issue that waits only for a free factory worker.
IMPLEMENT_FULL = "The implementation limit is full"


def waits_only_for_a_worker(target: str, reasons: Sequence[str]) -> bool:
    """A claim by name succeeds on this issue: only the factory's own pacing holds it."""
    return (
        target.startswith("issue:")
        and bool(reasons)
        and all(IMPLEMENT_FULL in reason for reason in reasons)
    )


def _count(gate: Mapping[str, object], key: str) -> int:
    value = gate.get(key)
    return value if isinstance(value, int) else 0


def _reason(gate: Mapping[str, object], explanation: runtime.Explanation) -> Reason | None:
    code = str(gate.get("gate"))
    numbers = f"{_count(gate, 'count')} of {_count(gate, 'limit')}"
    if code == "incident":
        return Reason(
            code,
            "An incident is open (baste incident). New intake of other "
            "issues pauses until the incident issue closes.",
            setting="FACTORY_INCIDENTS",
        )
    if code == "wip-limit":
        return Reason(
            code,
            f"The open PR work limit is full ({numbers}, setting FACTORY_PR_WIP_LIMIT). It "
            "counts factory PRs with a worker and live outside claims. Only urgent work (main "
            "breakage, user-reported bugs, critical priority) starts now.",
            setting="FACTORY_PR_WIP_LIMIT",
        )
    if code in ("implement-budget", "review-budget"):
        full = IMPLEMENT_FULL if code == "implement-budget" else "The review limit is full"
        setting = f"FACTORY_WIP_{code.removesuffix('-budget').upper()}"
        return Reason(code, f"{full} ({numbers}, setting {setting}).", setting=setting)
    if code == "review-limit":
        chosen = str(gate.get("detail") or "")
        first = f" The one urgent slot goes to #{chosen} first." if chosen else ""
        issues = (int(chosen),) if chosen else ()
        if parked.full(explanation):
            return Reason("parked-limit", parked.text(explanation) + first, issues=issues)
        rule = first or " Only main-breakage issues start new work until that drains."
        return Reason(
            code,
            f"{_count(gate, 'count')} pull requests are waiting on review or checks "
            f"(limit {_count(gate, 'limit')}, FACTORY_REVIEW_BACKLOG_LIMIT).{rule}",
            issues=issues,
            setting="FACTORY_REVIEW_BACKLOG_LIMIT",
        )
    if code == "partial-pr":
        found = gate.get("prs")
        prs = tuple(int(n) for n in found) if isinstance(found, (list, tuple)) else ()
        names = ", ".join(f"#{n}" for n in prs)
        return Reason(
            code,
            f"Open pull request {names} delivers part of it; no new work starts until "
            "that pull request is merged or closed.",
            prs=prs,
        )
    if code == "needs-split":
        return Reason(
            code,
            f"It needs a split before a worker takes it: {gate.get('detail')}. "
            "The factory:override label sends it as one task.",
        )
    if code == "dedicated-branch":
        return None  # the static rules already name the branch
    return Reason("other", f"The factory's {code} gate holds it.")


def gate_lines(explanation: runtime.Explanation, *, pacing: bool) -> list[Reason]:
    """The pacing gates, or the issue's own intake holds, that dropped it."""
    found = [
        _reason(gate, explanation)
        for gate in explanation.refused
        if (str(gate.get("gate")) in PACING) is pacing
    ]
    return [reason for reason in found if reason is not None]


def _pr_text(gate: str, count: object, limit: object) -> str:
    numbers = f"{count} of {limit}"
    if gate == "wip-limit":
        return (
            f"The open PR work limit is full ({numbers}, setting FACTORY_PR_WIP_LIMIT), "
            "so no slot is open for this one."
        )
    if gate == "repair-reserved":
        return (
            "No open PR work slot is left for repairs (FACTORY_PR_WIP_LIMIT): review, review "
            f"findings and new implementation go first ({count} waiting, {limit} free)."
        )
    if gate == "review-ceiling":
        return f"Repairs are capped by the review limit ({numbers}, setting FACTORY_WIP_REVIEW)."
    if gate == "repair-loop-hold":
        return "It is parked or looping, so no repair slot is opened for it."
    name = gate.removesuffix("-budget")
    return f"The {name} limit is full ({numbers}, setting FACTORY_WIP_{name.upper()})."


def pr_gate_texts(refused: Mapping[str, tuple[object, ...]]) -> dict[str, str]:
    """Why a pull request was left out of the ranking, as the policy recorded it."""
    return {
        target: _pr_text(
            str(getattr(gate, "gate", "")),
            getattr(gate, "count", 0),
            getattr(gate, "limit", 0),
        )
        for target, gates in refused.items()
        if target.startswith("pr:")
        for gate in gates
    }
