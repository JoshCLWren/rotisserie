"""Outside agent claims: an ``agent:NAME`` label shows a claim in the factory store.

The store decides who holds an item. Adding the label asks for a claim and
removing it ends the claim (``labelclaims``). GitHub can drop either event, so the
hourly label doctor closes the gap from both sides: here it ends a claim whose
label is gone, and the label policy drops a label that no claim backs.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, obj
from rotisserie.factory_console.service import external

OPERATOR = "label-doctor"


def names(row: Mapping[str, Any]) -> set[str]:
    return {str(label.get("name")) for label in row.get("labels") or [] if isinstance(label, dict)}


def agent_labels(labels: set[str]) -> list[str]:
    return sorted(filter(runtime.module("factory_label_policy").is_agent_label, labels))


def unlabelled(
    leases: Mapping[int, Mapping[str, object]], rows: list[dict[str, Any]]
) -> dict[str, tuple[str, list[int]]]:
    """Agent claims, by claim id, whose label is on none of the items they hold.

    Read ``leases`` before ``rows``: the label is always added before its claim, so
    a claim in the older read has its label in the newer one unless it was removed.
    """
    lp = runtime.module("factory_label_policy")
    shown = {int(row["number"]): names(row) for row in rows}
    held: dict[str, tuple[str, list[int]]] = {}
    for number, lease in sorted(leases.items()):
        holder = lp.holder_from_lease(lease)
        label = lp.claim_label(holder.client) if holder.kind == "external" else None
        if label and lp.is_agent_label(label):
            held.setdefault(holder.claim_id, (label, []))[1].append(number)
    return {
        claim_id: (label, numbers)
        for claim_id, (label, numbers) in held.items()
        if not any(label in shown.get(number, set()) for number in numbers)
    }


def release(
    github: GitHub,
    leases: Mapping[int, Mapping[str, object]],
    rows: list[dict[str, Any]],
) -> list[dict[str, object]]:
    """End each agent claim whose label was removed. The store fences on the claim id."""
    done: list[dict[str, object]] = []
    for claim_id, (label, numbers) in unlabelled(leases, rows).items():
        entry: dict[str, object] = {"claim_id": claim_id, "numbers": numbers}
        try:
            if any(label in names(obj(github.repo_api(f"issues/{n}"))) for n in numbers):
                continue  # The agent added it again after the listing.
            result = external.ledger().revoke_external(
                github.repo, OPERATOR, claim_id, reason=f"{label} was removed from the item"
            )
        except (GitHubError, RuntimeError, ValueError) as exc:
            done.append({**entry, "status": "failed", "reason": str(exc)})
            continue
        if result.get("status") == "revoked":
            done.append({**entry, "status": "released"})
        else:
            done.append({**entry, "status": "failed", "reason": str(result.get("reason", ""))})
    return done


def explain_removal(github: GitHub, number: int, removed: list[str]) -> None:
    """Say on the item why the doctor removed an agent's label."""
    shown = ", ".join(f"`{name}`" for name in removed)
    github.gh(
        "api",
        f"repos/{github.repo}/issues/{number}/comments",
        "--method",
        "POST",
        "-f",
        f"body=Removed {shown}: the factory database has no claim behind it. The claim was "
        "never recorded, or it ended. Add the label again to claim this item.",
    )
