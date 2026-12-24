"""Read the immutable previous revoke receipt without consulting successor claims."""

from __future__ import annotations

import json
from typing import Any

from factory_libsql import Store


def read_revoked_receipt(db: Store, repo: str, claim_id: str) -> dict[str, Any] | None:
    """Reconcile a successful revoke whose GitHub projection was interrupted.

    The immutable event carries the old targets, never the successor's lease.
    Older events without that scope fail closed.
    """
    rows = db.read(
        "SELECT detail FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'external_revoked' AND event_id = :event",
        {"repo": repo, "event": f"external-revoked:{claim_id}"},
    )
    detail = json.loads(rows[0]["detail"]) if rows else {}
    if isinstance(detail.get("targets"), list) and detail["targets"]:
        return {
            "status": "revoked",
            "claim_id": claim_id,
            "targets": detail["targets"],
            "client": detail.get("client"),
            "actor": detail.get("actor"),
        }
    return None
