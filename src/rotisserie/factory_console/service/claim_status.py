"""The one status comment the label claim controller keeps on an item."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from rotisserie.factory_console.github import JSON, GitHub, obj, string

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
    write_allowed: Callable[[], bool] | None = None,
) -> bool:
    """Create or edit the one bot status comment; an identical edit writes nothing."""
    body = "\n".join([STATUS_MARKER, "**Rotisserie claim status**", "", *lines])
    pages = json.loads(
        github.gh(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{github.repo}/issues/{number}/comments?per_page=100",
        )
    )
    existing = next(
        (
            row
            for page in (pages if isinstance(pages, list) else [])
            if isinstance(page, list)
            for row in page
            if isinstance(row, dict) and is_status(row)
        ),
        None,
    )
    if expected_claim is not None:
        if existing is None or not any(
            line.startswith(f"Claim: `{expected_claim}`,")
            for line in string(existing, "body").splitlines()
        ):
            return False
    if write_allowed is not None and not write_allowed():
        return False
    if existing is None:
        github.gh(
            "api",
            f"repos/{github.repo}/issues/{number}/comments",
            "--method",
            "POST",
            "-f",
            f"body={body}",
        )
        return True
    if string(existing, "body") == body:
        return False  # the repeated handoff of one transition: zero duplicate writes
    github.gh(
        "api",
        f"repos/{github.repo}/issues/comments/{existing['id']}",
        "--method",
        "PATCH",
        "-f",
        f"body={body}",
    )
    return True


def accepted(who: str, label: str, agent: str, claim: Mapping[str, object]) -> list[str]:
    """The answer that means the job is theirs; also what repairs an overwritten answer."""
    handoff = claim.get("handoff")
    facts = handoff if isinstance(handoff, dict) else claim
    evidence = facts.get("evidence_required")
    done = f"comment `/release {agent}` or remove `{label}`" if agent else f"remove `{label}`"
    return [
        f"Accepted: {who} holds `{facts.get('action', '')}` on this item.",
        f"Claim: `{claim.get('claim_id')}`, expires {claim.get('expires_at')}.",
        "Start now; no further go-ahead is needed.",
        "The claimant's pushes and comments on this item renew it.",
        *([f"Done means: {evidence}."] if evidence else []),
        f"Then {done}. The factory takes the next step.",
    ]
