"""Render the board as Markdown and write it to one repository discussion.

The discussion is a derived view with one writer at a time: only a board whose
store view was read may replace it, and never with an older snapshot. The
comments lock is left alone; editing a discussion body does not need it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import cast

from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj, items, obj, string
from rotisserie.factory_console.service import board_guide, providers
from rotisserie.factory_console.service.board import SNAPSHOT_FORMAT

DISCUSSION_VARIABLE = "FACTORY_BOARD_DISCUSSION"
# Readers and the adopter's fallback publisher both treat an older board as stale.
STALE_AFTER = timedelta(minutes=30)
MACHINE_HEADING = "\n## Machine-readable queue\n"
# GitHub rejects a discussion body longer than this many characters.
DISCUSSION_BODY_LIMIT = 65_536
# Where free text would become a mention, an item reference or a link. GitHub
# decodes entities before it looks for these, so the token itself is split.
REFERENCE = re.compile(
    r"(?<=@)|(?<=#)(?=\d)|(?<=\bGH-)(?=\d)|(?<=:)(?=//)|(?<=/)(?=\d)|(?<=\bwww)(?=\.)",
    re.IGNORECASE,
)
# A zero-width space. An HTML comment does not stop a mention inside a table.
BREAK = "&#8203;"


def _encode(text: str) -> str:
    return "".join(c if c.isalnum() or c in " .,:;/-" else f"&#{ord(c)};" for c in text)


def _text(value: object) -> str:
    """Display text only: never Markdown syntax, a table break, a mention or a reference."""
    flat = " ".join(str(value).split())
    return BREAK.join(_encode(piece) for piece in REFERENCE.split(flat))


def _strings(value: JSON) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _numbers(value: JSON) -> list[int]:
    return [n for n in value if isinstance(n, int)] if isinstance(value, list) else []


def _item(row: Obj) -> str:
    return f"[{_text(row['target'])}]({row['url']}) {_text(row['title'])}"


def _ready_row(row: Obj) -> str:
    cells = (
        str(row["rank"]),
        _item(row),
        _text(board_guide.job(str(row["action"]))),
        _text(", ".join(_strings(row.get("needs"))) or str(row.get("needs_note") or "Not known")),
        _text(row.get("priority") or "-"),
    )
    return "| " + " | ".join(cells) + " |"


def _new_work(rows: list[Obj]) -> list[str]:
    if not rows:
        return []
    return [
        "",
        f"## New work ({len(rows)})",
        "",
        "Also free to claim. The factory's own workers are busy with other jobs, so these wait "
        "for someone like you. Finishing an open pull request above helps more.",
        "",
        "| Item | Job | Needs | Priority |",
        "|---|---|---|---|",
        *("| " + _ready_row({"rank": 0, **row}).split(" | ", 1)[1] for row in rows),
    ]


def _other_row(row: Obj) -> str:
    held = "; ".join(_strings(row.get("why_not")))
    cells = (_item(row), _text(row["owner"] or "-"), _text(held or "-"), _text(row["next_action"]))
    return "| " + " | ".join(cells) + " |"


def _document(data: Obj, omitted: list[str]) -> str:
    """One rendering of ``data``; ``omitted`` says what was trimmed to fit."""
    metrics = obj(data["metrics"])
    baste = obj(data["baste"])
    store = "read" if baste["ok"] else f"NOT read ({_text(baste['note'])}); nothing is executable"
    lines = [
        "# Factory board: work you can take now",
        "",
        f"Updated {data['snapshot_at']} from the factory's claim database "
        f"(**Factory store:** {store}). Last deploy: {_text(data['deploy'])}.",
        "",
        *board_guide.take(),
    ]
    if omitted:
        lines += [
            "",
            f"**Trimmed to fit GitHub's size limit.** Left out: {'; '.join(omitted)}. "
            "`baste board` shows everything.",
        ]
    ready = [row for row in items(data["queue"]) if row["executable"]]
    others = [row for row in items(data["queue"]) if not row["executable"]]
    lines += [
        f"## Ready now ({len(ready)})",
        "",
        "| # | Item | Job | Needs | Priority |",
        "|---:|---|---|---|---|",
        *(_ready_row(row) for row in ready),
        *([] if ready else ["", "Nothing can be claimed at the moment."]),
        *_new_work(items(data.get("new_work"))),
        *board_guide.jobs(str(row["action"]) for row in [*ready, *items(data.get("new_work"))]),
        "",
        "## Open pull requests nobody can take now",
        "",
        "| Item | Holder | Why not | What moves it |",
        "|---|---|---|---|",
        *(_other_row(row) for row in others),
        "",
        " · ".join(f"{name.replace('_', ' ')}: **{value}**" for name, value in metrics.items()),
    ]
    if data.get("checks_truncated"):
        lines += ["", "Check results cover only the first page of open pull requests."]
    if "ownership_conflicts" in data:
        lines += [
            "",
            "## Ownership conflicts",
            "",
            *(
                f"- {_text(entry['target'])}: {_text('; '.join(_strings(entry['conflicts'])))}"
                for entry in items(data["ownership_conflicts"])
            ),
            *([] if data["ownership_conflicts"] else ["None."]),
        ]
    if "held_issues" in data:
        lines += [
            "",
            "## Held issues",
            "",
            *(
                f"- {', '.join(f'#{n}' for n in _numbers(group['numbers']))}: "
                f"{_text('; '.join(_strings(group['reasons'])))}"
                for group in items(data["held_issues"])
            ),
            *([] if data["held_issues"] else ["None."]),
        ]
    shown = {**data, "omitted": list(omitted)} if omitted else data
    machine = json.dumps(shown, sort_keys=True, separators=(",", ":"))
    return "\n".join(lines) + f"\n{MACHINE_HEADING}\n```json\n{machine}\n```\n"


def render_markdown(data: Obj) -> str:
    """The whole board, trimmed only as far as the discussion limit requires.

    Held issues go first, then the conflict list, then non-executable rows from
    the bottom. Executable rows are never dropped.
    """
    omitted: list[str] = []
    body = _document(data, omitted)
    if len(body) <= DISCUSSION_BODY_LIMIT:
        return body
    trimmed = dict(data)
    for key, words in (
        ("held_issues", "the held issues list"),
        ("ownership_conflicts", "the ownership conflicts list"),
    ):
        del trimmed[key]
        omitted.append(words)
        body = _document(trimmed, omitted)
        if len(body) <= DISCUSSION_BODY_LIMIT:
            return body
    rows = items(data["queue"])
    spare = [index for index, row in enumerate(rows) if not row["executable"]]
    base = list(omitted)
    for count in range(1, len(spare) + 1):
        gone = set(spare[-count:])
        trimmed["queue"] = cast(JSON, [row for i, row in enumerate(rows) if i not in gone])
        omitted = [*base, f"{count} of {len(spare)} non-executable rows"]
        body = _document(trimmed, omitted)
        if len(body) <= DISCUSSION_BODY_LIMIT:
            return body
    waiting = items(data.get("new_work"))
    base = list(omitted)
    for count in range(1, len(waiting) + 1):
        trimmed["new_work"] = cast(JSON, waiting[:-count])
        omitted = [*base, f"{count} of {len(waiting)} new work rows"]
        body = _document(trimmed, omitted)
        if len(body) <= DISCUSSION_BODY_LIMIT:
            return body
    raise ValueError(
        f"The board cannot fit GitHub's {DISCUSSION_BODY_LIMIT}-character discussion limit "
        "without dropping executable rows, so it was not sent."
    )


def published_snapshot(body: str) -> datetime | None:
    """When the store-backed board in ``body`` was taken; None for any other body."""
    try:
        block = body.replace("\r\n", "\n").rsplit(MACHINE_HEADING, 1)[1].split("```json\n", 1)[1]
        board = json.loads(block.rsplit("\n```", 1)[0])
        if board["baste"]["ok"] is not True:
            return None
        return datetime.strptime(board["snapshot_at"], SNAPSHOT_FORMAT)
    except IndexError, KeyError, TypeError, ValueError:
        return None


def discussion_number(github: GitHub, explicit: int | None) -> int:
    """The board's discussion: the flag, else the adopter's repository variable."""
    if explicit is not None:
        value = str(explicit)
    else:
        value = providers.repository_variables(github).get(DISCUSSION_VARIABLE, "").strip()
    if not value.isdecimal() or int(value) <= 0:
        raise ValueError(
            f"Name the board's discussion: --discussion N, or set the {DISCUSSION_VARIABLE} "
            "repository variable."
        )
    return int(value)


def publish(github: GitHub, number: int, data: Obj) -> Obj:
    """Replace the discussion body, unless this board must not overwrite what is there."""
    if obj(data["baste"]).get("ok") is not True:
        raise ValueError(
            "The factory store was not read, so this board is not published. "
            "Use --via github for the store's view."
        )
    owner, name = github.repo.split("/", 1)
    query = (
        "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, "
        "name: $name) { discussion(number: $number) { id url body } } }"
    )
    reply = obj(
        json.loads(
            github.gh(
                *("api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}"),
                *("-f", f"name={name}", "-F", f"number={number}"),
            )
        )
    )
    found = obj(obj(obj(reply.get("data")).get("repository")).get("discussion"))
    if not string(found, "id"):
        raise GitHubError(f"Discussion #{number} was not found in {github.repo}")
    current = published_snapshot(string(found, "body"))
    taken = datetime.strptime(str(data["snapshot_at"]), SNAPSHOT_FORMAT)
    # A stamp later than now came from a wrong clock; honouring it would freeze the board.
    if current is not None and taken <= current <= datetime.now(UTC).replace(tzinfo=None):
        return {"published": False, "url": string(found, "url"), "reason": "a newer board is up"}
    mutation = (
        "mutation($id: ID!, $body: String!) { updateDiscussion(input: {discussionId: $id, "
        "body: $body}) { discussion { updatedAt } } }"
    )
    answer = obj(
        json.loads(
            github.gh(
                *("api", "graphql", "-f", f"query={mutation}", "-f", f"id={string(found, 'id')}"),
                *("-F", "body=@-"),
                stdin=render_markdown(data),
            )
        )
    )
    updated = obj(obj(obj(answer.get("data")).get("updateDiscussion")).get("discussion"))
    if not string(updated, "updatedAt"):
        raise GitHubError(f"GitHub did not confirm the update of discussion #{number}")
    return {"published": True, "url": string(found, "url"), "reason": ""}
