"""Preview issue parking; no reservation, mutation or durable park is implied."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, label_names, obj, string
from rotisserie.factory_console.service import store_claims


@dataclass(frozen=True)
class ParkPlan:
    issue: int
    operation: str
    reason: str
    current_labels: tuple[str, ...]
    proposed_labels: tuple[str, ...] | None
    blockers: tuple[str, ...]
    can_apply: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def preview(github: GitHub, number: int, *, unpark: bool, reason: str) -> ParkPlan:
    row = obj(github.repo_api(f"issues/{number}"))
    names = label_names(row)
    blockers = []
    if row.get("number") != number or "pull_request" in row or string(row, "state") != "open":
        blockers.append("Expected a readable open issue, not a pull request.")
    policy = runtime.module("factory_work_policy")
    owner_labels = [
        label
        for label in sorted(names)
        if label != "factory:unowned"
        and (policy.OWNER_LABEL_RE.fullmatch(label) or label.startswith("agent:"))
    ]
    if owner_labels:
        blockers.append("Visible ownership: " + ", ".join(owner_labels))
    leases, problem = store_claims.active_leases(github.repo)
    if problem:
        blockers.append("Cannot establish store ownership: " + problem)
    if number in leases:
        lease = leases[number]
        worker = str(lease.get("worker") or "unknown worker")
        blockers.append(f"Store lease held by {worker}; release or reconcile it first.")
    if unpark and "factory:parked" not in names:
        blockers.append("Issue does not carry factory:parked; refusing to admit unrelated work.")
    if not unpark and "factory" not in names:
        blockers.append("Issue is not factory work.")

    projected = {
        label
        for label in names
        if label != "factory" and not label.startswith(("factory:", "ralph-status:", "via:"))
    }
    if unpark:
        projected.update(("factory", "factory:unowned", "ralph-task", "ralph-status:pending"))
    else:
        projected.add("factory:parked")

    return ParkPlan(
        number,
        "unpark" if unpark else "park",
        reason,
        tuple(sorted(names)),
        tuple(sorted(projected)) if not blockers else None,
        tuple(blockers),
    )
