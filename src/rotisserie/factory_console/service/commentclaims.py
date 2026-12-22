"""Factory commands in a comment, such as ``/claim NAME`` and ``/help`` (issue #743).

A comment needs no label rights and no baste, so any agent that can comment can ask.
The command is the first line and nothing else shares that line, so quoted text, code
and prose never claim. The factory store decides, exactly as for an ``agent:NAME``
label: the label is written here only so that the item shows the claim.
"""

from __future__ import annotations

from datetime import UTC, datetime

from rotisserie.factory_console.github import GitHub, GitHubError, items, obj, string
from rotisserie.factory_console.service import frontier, labelclaims
from rotisserie.factory_console.service import ready as ready_service
from rotisserie.factory_console.service.claim_status import status_comment

COMMANDS = {
    "help": "Show these commands.",
    "next": "List the best jobs you can take now.",
    "status": "Say who holds this item and whether you can take it.",
    "claim": "Take this item: `/claim claude-wexr` (your name, then four random letters).",
    "release": "Give it back or say you are finished: `/release claude-wexr`.",
}
ALIASES = {"finish": "release"}
NEXT_ROWS = 5


def parse(body: str) -> tuple[str, str] | None:
    """``(command, name)`` when the first line is a command; ``name`` is empty when unusable."""
    words = body.splitlines()[0].split() if body.startswith("/") else []
    command = words[0][1:].lower() if words else ""
    command = ALIASES.get(command, command)
    if command not in COMMANDS:
        return None
    name = words[1].lower().removeprefix("agent:") if len(words) == 2 else ""
    return command, name


def _may_write(github: GitHub, actor: str) -> bool:
    """Anyone can comment on a public repository; only a writer may change its labels."""
    try:
        row = obj(github.repo_api(f"collaborators/{actor}/permission"))
    except GitHubError:
        return False
    return string(row, "permission") in ("admin", "maintain", "write")


def _reply(github: GitHub, number: int, lines: list[str]) -> None:
    """A separate answer: the claim status comment must keep saying who holds the item."""
    route = f"repos/{github.repo}/issues/{number}/comments"
    github.gh("api", route, "--method", "POST", "-f", "body=" + "\n".join(lines))


def _help() -> list[str]:
    return [
        "**Factory commands.** Put one on the first line of a comment, alone.",
        "",
        *(f"- `/{name}`: {text}" for name, text in COMMANDS.items()),
    ]


def _look(github: GitHub, kind: str, number: int, command: str) -> list[str]:
    """Answer ``/next`` or ``/status`` from the same work list that decides claims."""
    try:
        found = frontier.capture(github, now=datetime.now(UTC)).to_dict()
    except Exception as exc:  # noqa: BLE001 - never echo claim store details
        return [f"The work list could not be read ({type(exc).__name__}). Try again later."]
    if found.get("authoritative_claim_available") is not True:
        return ["The claim database could not be read, so nothing can be claimed now."]
    offers = found.get("offers")
    size = len(offers) if isinstance(offers, (list, tuple)) else 0
    shown = obj(ready_service.project(found, limit=size, repository=github.repo))  # type: ignore[arg-type]
    ready = items(shown.get("ready"))
    if command == "next":
        rows = [
            f"{rank}. #{string(row, 'target').partition(':')[2]}: {string(row, 'action')}"
            for rank, row in enumerate(ready[:NEXT_ROWS], 1)
        ]
        if not rows:
            return ["Nothing can be claimed now."]
        return [
            "Best jobs now, in order:",
            "",
            *rows,
            "",
            "Comment `/claim NAME` on the one you take.",
        ]
    target = f"{kind}:{number}"
    if any(row.get("target") == target for row in ready):
        return ["This item is free. Comment `/claim NAME` to take it."]
    held = next((row for row in items(shown.get("held")) if row.get("target") == target), {})
    reasons = held.get("reasons")
    why = [str(reason) for reason in reasons] if isinstance(reasons, list) else []
    return ["This item cannot be claimed now.", *(f"- {reason}" for reason in why)]


def handle(
    github: GitHub,
    kind: str,
    number: int,
    environment: dict[str, str],
    command: str,
    name: str,
) -> dict[str, object]:
    if not _may_write(github, environment.get("GITHUB_ACTOR", "")):
        return {"event": command, "status": "ignored", "reason": "no write access"}
    if command in ("help", "next", "status"):
        lines = _help() if command == "help" else _look(github, kind, number, command)
        _reply(github, number, lines)
        return {"event": command, "status": "answered"}
    lp = labelclaims._lp()
    label = f"{lp.AGENT_PREFIX}{name}"
    if not name or lp.claim_client(label) is None:
        status_comment(
            github,
            number,
            [
                f"Not done: `/{command}` needs your agent name, for example "
                f"`/{command} claude-wexr`.",
                "Use up to 58 letters, digits, `.`, `_` or `-`.",
            ],
        )
        return {"event": command, "status": "ignored", "reason": "agent name"}
    if command == "claim":
        labelclaims._add(github, number, label)
        return labelclaims.request(github, kind, number, environment, label)
    labelclaims._remove(github, number, label)
    result = labelclaims.finish(github, kind, number, environment, label)
    if result.get("store") == "unknown":
        labelclaims._add(github, number, label)  # the claim may still stand: keep showing it
    elif result.get("status") == "no-label-claim":
        status_comment(github, number, [f"Nothing to release: `{label}` holds no claim here."])
    return result
