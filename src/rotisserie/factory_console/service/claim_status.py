"""The one status comment the label claim controller keeps on an item."""

from __future__ import annotations

import json

from rotisserie.factory_console.github import GitHub, obj, string

STATUS_MARKER = "<!-- rotisserie-label-claim-status-v1 -->"
BOT = "github-actions[bot]"


def status_comment(github: GitHub, number: int, lines: list[str]) -> bool:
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
            if isinstance(row, dict)
            and string(obj(row.get("user")), "login") == BOT
            and string(row, "body").startswith(STATUS_MARKER)
        ),
        None,
    )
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
