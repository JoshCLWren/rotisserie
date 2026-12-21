"""Operator words for what holds an issue back.

The dispatcher's policy decides which gate dropped an issue and with what
numbers (``explain_issue_report``'s ``refused``); this module only words it.
"""

from __future__ import annotations

from collections.abc import Mapping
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
        work = "implementation" if code == "implement-budget" else "review"
        setting = f"FACTORY_WIP_{code.removesuffix('-budget').upper()}"
        return Reason(
            code, f"The {work} limit is full ({numbers}, setting {setting}).", setting=setting
        )
    if code == "review-limit":
        if parked.full(explanation):
            return Reason("parked-limit", parked.text(explanation))
        return Reason(
            code,
            f"{_count(gate, 'count')} pull requests are waiting on review or checks "
            f"(limit {_count(gate, 'limit')}, FACTORY_REVIEW_BACKLOG_LIMIT). "
            "Only main-breakage issues start new work until that drains.",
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


def pr_gate_texts(refused: Mapping[str, tuple[object, ...]]) -> dict[str, str]:
    """Why a pull request was left out of the ranking: its action class is full."""
    texts: dict[str, str] = {}
    for target, gates in refused.items():
        for gate in gates:
            if not target.startswith("pr:"):
                continue
            name = str(getattr(gate, "gate", "")).removesuffix("-budget")
            texts[target] = (
                f"The {name} limit is full ({getattr(gate, 'count', 0)} of "
                f"{getattr(gate, 'limit', 0)}, setting FACTORY_WIP_{name.upper()})."
            )
    return texts
