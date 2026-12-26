"""Rows as ``factory_release_receipts.read`` returns them."""

from __future__ import annotations

from typing import Any


def release(
    number: int,
    epoch: int,
    reason: str,
    *,
    kind: str = "issue",
    worker: str = "7",
    sha: str | None = None,
    stage: str | None = None,
    conflicted: int | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "number": number,
        "worker": worker,
        "claim": f"claim-{worker}-{epoch}",
        "run": "1",
        "epoch": epoch,
        "reason": reason,
        "sha": sha,
        "stage": stage,
        "conflicted": conflicted,
    }
