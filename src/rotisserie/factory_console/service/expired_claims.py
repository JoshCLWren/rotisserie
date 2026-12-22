"""Expired outside claims: a claim nobody renewed for a day stops holding its item.

An outside claim keeps its target after it expires, because the store cannot tell
a slow worker from a dead one. An expired claim can never be renewed, so without
this step it held its item, and kept ``factory:claimed`` on it, until a person
revoked it. The hourly label doctor gives it the same quiet day as an ``agent:*``
label, then revokes it before the audit, so the same pass clears the label.
"""

from __future__ import annotations

from datetime import datetime

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external, frontier
from rotisserie.factory_console.service.agent_holds import STALE_SECONDS

OPERATOR = "label-doctor"
REASON = "The claim expired more than 24 hours ago and an expired claim cannot be renewed"


def abandoned(leases: dict[int, dict[str, object]], now: datetime) -> dict[str, list[int]]:
    """Outside claims that expired at least a day ago, with the items each one holds."""
    found: dict[str, list[int]] = {}
    for number, lease in sorted(leases.items()):
        if lease.get("active") is True or not str(lease.get("operation", "")).startswith(
            "external:"
        ):
            continue
        try:
            expired = datetime.fromisoformat(str(lease.get("expires_at", "")))
        except ValueError:
            continue  # Unknown expiry: keep the hold.
        if expired.tzinfo is None or (now - expired).total_seconds() < STALE_SECONDS:
            continue
        found.setdefault(str(lease.get("claim_id", "")), []).append(number)
    return found


def release(github: GitHub, now: datetime) -> list[dict[str, object]]:
    """Revoke each abandoned claim. The store fences on the claim id and logs the event."""
    leases, problem = frontier._active_leases(github.repo)
    if problem:
        return []  # The store is unavailable, so no claim is known to be dead.
    done: list[dict[str, object]] = []
    for claim_id, numbers in abandoned(leases, now).items():
        entry: dict[str, object] = {"claim_id": claim_id, "numbers": numbers}
        try:
            result = external.ledger().revoke_external(
                github.repo, OPERATOR, claim_id, reason=REASON
            )
        except (RuntimeError, ValueError) as exc:
            done.append({**entry, "status": "failed", "reason": str(exc)})
            continue
        if result.get("status") == "revoked":
            done.append({**entry, "status": "released"})
        else:
            done.append({**entry, "status": "failed", "reason": str(result.get("reason", ""))})
    return done
