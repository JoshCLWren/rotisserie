"""The one status comment the label claim controller keeps on an item."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Literal

from rotisserie.factory_console.github import JSON, GitHub, GitHubError, obj, string

STATUS_MARKER = "<!-- rotisserie-label-claim-status-v1 -->"
BOT = "github-actions[bot]"


def is_status(row: dict[str, JSON]) -> bool:
    """The controller's comment: written by the Actions job, or by the owner's `baste answer`."""
    trusted = (
        string(obj(row.get("user")), "login") == BOT or string(row, "author_association") == "OWNER"
    )
    return trusted and string(row, "body").startswith(STATUS_MARKER)


def status_comment(
    github: GitHub,
    number: int,
    lines: list[str],
    *,
    expected_claim: str | None = None,
    expected_release: str | None = None,
    write_allowed: Callable[[], bool] | None = None,
) -> Literal["written", "unchanged", "absent", "claim-mismatch", "fence-lost"]:
    """Distinguish an exact no-op from refusing an unattributed status write."""
    body = "\n".join([STATUS_MARKER, "**Rotisserie claim status**", "", *lines])
    try:
        pages = json.loads(
            github.gh(
                "api",
                "--paginate",
                "--slurp",
                f"repos/{github.repo}/issues/{number}/comments?per_page=100",
            )
        )
    except json.JSONDecodeError as exc:
        raise RuntimeError("claim status comments unreadable") from exc
    if not isinstance(pages, list) or any(
        not isinstance(page, list) or any(not isinstance(row, dict) for row in page)
        for page in pages
    ):
        raise RuntimeError("claim status comments unreadable")
    existing = next(
        (row for page in pages for row in page if is_status(row)),
        None,
    )
    if write_allowed is not None and not write_allowed():
        return "fence-lost"
    # A repeated revoke is already reconciled even though its terminal body
    # no longer carries a live Claim: line. Never write it again.
    if existing is not None and string(existing, "body") == body:
        return "unchanged"
    if expected_claim is not None:
        if existing is None and expected_release is None:
            return "absent"
        if existing is not None and not any(
            line.startswith(f"Claim: `{expected_claim}`,")
            or (expected_release is not None and line == expected_release)
            for line in string(existing, "body").splitlines()
        ):
            return "claim-mismatch"
    if existing is None:
        github.gh(
            "api",
            f"repos/{github.repo}/issues/{number}/comments",
            "--method",
            "POST",
            "-f",
            f"body={body}",
        )
        return "written"
    github.gh(
        "api",
        f"repos/{github.repo}/issues/comments/{existing['id']}",
        "--method",
        "PATCH",
        "-f",
        f"body={body}",
    )
    return "written"


def claim_line(claim: Mapping[str, object]) -> str:
    """Canonical UUID attribution for every status representing a live claim."""
    return f"Claim: `{claim.get('claim_id')}`, expires {claim.get('expires_at')}."


def accepted(who: str, label: str, agent: str, claim: Mapping[str, object]) -> list[str]:
    """The answer that means the job is theirs; also what repairs an overwritten answer."""
    handoff = claim.get("handoff")
    facts = handoff if isinstance(handoff, dict) else claim
    evidence = facts.get("evidence_required")
    done = f"comment `/release {agent}` or remove `{label}`" if agent else f"remove `{label}`"
    return [
        f"Accepted: {who} holds `{facts.get('action', '')}` on this item.",
        claim_line(claim),
        "Start now; no further go-ahead is needed.",
        "The claimant's pushes and comments on this item renew it.",
        *([f"Done means: {evidence}."] if evidence else []),
        f"Then {done}. The factory takes the next step.",
    ]


def project_release_status(
    github: GitHub,
    ledger: ModuleType,
    number: int,
    lines: list[str],
    *,
    expected_claim: str,
    expected_release: str,
) -> str:
    """Serialize the bounded status write against successor claim acquisition.

    The operation lease shares the target key with ordinary claims. GitHub
    writes remain projections; report a lost fence rather than treating an
    ambiguous projection as proof of ownership.
    """
    token = ledger.acquire_operation_lease(github.repo, "release-status-projection", number)
    if not token:
        return "fence-lost"

    def owns_fence() -> bool:
        live = ledger.target_lease(github.repo, number)
        return isinstance(live, dict) and live.get("claim_id") == token

    uncertain = False
    write_admitted = False

    def can_write() -> bool:
        nonlocal write_admitted
        started = time.monotonic()
        live = ledger.target_lease(github.repo, number)
        if not isinstance(live, dict) or live.get("claim_id") != token:
            return False
        remaining = live.get("remaining_seconds")
        timeout = github.timeout
        # Use the store's clock, conservatively subtract the entire read
        # round-trip and whole-second timestamp rounding, plus a small guard
        # for starting and reaping the bounded GitHub subprocess.
        write_admitted = (
            type(remaining) is int
            and math.isfinite(timeout)
            and timeout > 0
            and remaining - (time.monotonic() - started) - 5 > timeout
        )
        return write_admitted

    try:
        status = status_comment(
            github,
            number,
            lines,
            expected_claim=expected_claim,
            expected_release=expected_release,
            write_allowed=can_write,
        )
        return status if owns_fence() else "fence-lost"
    except GitHubError:
        # A failed HTTP transport is not proof of mutation failure. Keep the
        # operation lease until its bounded expiry rather than immediately
        # admitting a successor into an ambiguous write window. The durable
        # release receipt remains authoritative; do not replay the PATCH
        # against a possible successor.
        uncertain = write_admitted
        raise
    finally:
        if not uncertain:
            ledger.release_operation_lease(github.repo, number, token, "release status projected")
