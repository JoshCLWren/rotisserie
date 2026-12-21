"""Render the board as Markdown and write it to one repository discussion.

The discussion is a derived view with one writer at a time: only a board whose
store view was read may replace it, and never with an older snapshot. The
comments lock is left alone; editing a discussion body does not need it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import cast

from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj, items, obj, string
from rotisserie.factory_console.service import providers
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


def _row(row: Obj) -> str:
    state = ""
    if "head_sha" in row:
        threads = f"{row['unresolved_threads']}{'+' if row['more_threads'] else ''}"
        state = (
            f"review {row['review']}, merge {row['mergeable']}, ci {row['ci']} "
            f"({row['checks']}), open threads {threads}"
        )
    held = "; ".join(_strings(row.get("why_not")))
    lease = obj(row.get("lease"))
    owner = str(row["owner"] or "-")
    if lease:
        owner += f" (lease {lease.get('worker')} until {lease.get('expires_at')})"
    cells = (
        str(row["rank"]),
        f"[{_text(row['target'])}]({row['url']}) {_text(row['title'])}",
        f"`{str(row.get('head_sha'))[:10]}`" if row.get("head_sha") else "-",
        "yes" if row["executable"] else "no",
        _text(owner),
        _text(state or row.get("stage") or "-"),
        _text(held or "-"),
        _text(row["next_action"]),
    )
    return "| " + " | ".join(cells) + " |"


def _document(data: Obj, omitted: list[str]) -> str:
    """One rendering of ``data``; ``omitted`` says what was trimmed to fit."""
    metrics = obj(data["metrics"])
    baste = obj(data["baste"])
    store = "read" if baste["ok"] else f"NOT read ({_text(baste['note'])}); nothing is executable"
    lines = [
        "# Factory Board (LIVE view) — work ready to be claimed",
        "",
        "> **Read-only derived view, not the source of truth.** Claimability comes from "
        "`baste ready` and the factory store; a row is not a lease.",
        ">",
        f"> **Snapshot:** {data['snapshot_at']} · **Deploy:** {_text(data['deploy'])} · "
        f"**Factory store:** {store}",
        f"> Treat a snapshot older than {int(STALE_AFTER.total_seconds() // 60)} minutes, or a row "
        "whose head differs from live, as stale.",
    ]
    if omitted:
        lines += [
            "",
            f"**Trimmed to fit GitHub's size limit.** Left out: {'; '.join(omitted)}. "
            "`baste board` shows everything.",
        ]
    lines += [
        "",
        "## Metrics",
        "",
        " · ".join(f"{name.replace('_', ' ')}: **{value}**" for name, value in metrics.items()),
    ]
    if data.get("checks_truncated"):
        lines += ["", "Check results cover only the first page of open pull requests."]
    lines += [
        "",
        "## Queue (executable rows are the `baste ready` order)",
        "",
        "| # | Item | Head | Executable | Owner | State | Why not | Next action |",
        "|---:|---|---|---|---|---|---|---|",
        *(_row(row) for row in items(data["queue"])),
    ]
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
    lines += [
        "",
        "## Claim rules",
        "",
        "1. Read the item live first: exact head, checks, reviews, labels.",
        "2. Claim before working (`baste claim`, or your own unique `agent:NAME` label), then "
        "reread the labels. If another owner appeared, withdraw.",
        "3. Never review your own change. Put the exact head SHA and `Model:` on evidence.",
        "4. Release only your own claim, with a handoff comment.",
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
    if current is not None and current >= taken:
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
