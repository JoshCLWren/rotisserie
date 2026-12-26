"""Answer claim commands from this computer, without waiting for an Actions runner."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import JSON, GitHub, items, obj, string
from rotisserie.factory_console.service import comment_release, commentclaims, labelclaims

# Older commands are left to the Actions job, which is slow but never skips one.
WINDOW = timedelta(hours=2)
SEEN = "answered-commands"


def _number(row: Mapping[str, JSON]) -> int:
    return int(str(row["issue_url"]).rsplit("/", 1)[1])


def _moot(github: GitHub, number: int, claimant: str, released: list[str]) -> bool:
    """Whether late answers to these releases could not touch the claimant's claim."""
    if not claimant or claimant in released or "" in released:
        return False
    try:
        return labelclaims._holder(github, number) is None
    except Exception:  # noqa: BLE001 - an unreadable store proves nothing
        return False


def _expired(github: GitHub, number: int, now: datetime) -> bool:
    """Whether the item's lease has run out, or cannot be read."""
    try:
        expiry = (labelclaims._holder(github, number) or {}).get("expires_at")
        return expiry is not None and datetime.fromisoformat(str(expiry)) <= now
    except Exception:  # noqa: BLE001 - an unreadable store proves nothing
        return True


def _seen(github: GitHub) -> set[int]:
    """Comments an earlier pass found answered, so this pass need not ask GitHub again."""
    try:
        found = runtime.module("factory_turso_cursors").get(github.repo, SEEN)
        return {int(number) for number in found[1]["comments"]} if found else set()
    except Exception:  # noqa: BLE001 - without the list every comment is checked again
        return set()


def _remember(github: GitHub, answered: set[int], now: datetime) -> None:
    try:
        runtime.module("factory_turso_cursors").advance(
            github.repo, SEEN, int(now.timestamp()), {"comments": sorted(answered)}
        )
    except Exception:  # noqa: BLE001 - the next pass checks these comments again
        pass


def pending(github: GitHub, *, login: str, now: datetime) -> list[dict[str, JSON]]:
    """Unanswered commands by ``login`` that this computer may answer, oldest first.

    Outside Actions a claim is recorded for the local login. A command by anyone
    else must therefore stay with the Actions job, which knows its real author.
    A local release frees its exact lease; only the job may hand work to the next stage.
    A claim waits for the job when its own agent released later, or when a release on
    its item is unanswered, with two exceptions. A release is moot when it names another
    agent and nobody holds the item. An older release by the claimant itself is replaced
    by its new claim, unless its lease has expired: only the job can end that one. The
    row lists the replaced releases under ``superseded``, and they are marked once the
    claim stands.
    """
    since = (now - WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    route = f"issues/comments?since={since}&sort=created&direction=desc&per_page=100"
    commands: list[tuple[dict[str, JSON], str, str, bool]] = []
    seen = _seen(github)
    marked: set[int] = set()
    for row in reversed(items(github.repo_api(route))):
        found = commentclaims.parse(string(row, "body"))
        if (
            found is None
            or string(obj(row.get("user")), "login") != login
            or string(row, "created_at") < since
            or row.get("created_at") != row.get("updated_at")
        ):
            continue
        number = int(str(row["id"]))
        done = bool(obj(row.get("reactions")).get("eyes")) and (
            number in seen or commentclaims.answered(github, row)
        )
        if done:
            marked.add(number)
        commands.append((dict(row), *found, done))
    if not marked <= seen:
        _remember(github, marked, now)
    waiting = []
    for index, (row, command, name, done) in enumerate(commands):
        if done:
            continue
        if command == "release":
            # A newer request under the same name intentionally supersedes its old
            # release. Do not undo the latest request while scanning old comments.
            if not any(
                k == "claim" and n == name and _number(other) == _number(row)
                for other, k, n, _ in commands[index + 1 :]
            ) and comment_release.locally_applicable(github, _number(row), name, now):
                waiting.append(row)
            continue
        releases = [
            (place, released, answered, other)
            for place, (other, kind, released, answered) in enumerate(commands)
            if kind == "release" and _number(other) == _number(row)
        ]
        if command == "claim":
            open_releases = [(who, other) for _, who, done, other in releases if not done]
            others = [who for who, _ in open_releases if not name or who != name]
            # A later release ends this claim only when it is the claimant's own. Another
            # agent's says nothing about it, and the store decides who holds the item.
            if any(
                place > index and (not name or released in ("", name))
                for place, released, *_ in releases
            ) or (others and not _moot(github, _number(row), name, others)):
                continue
            own: list[JSON] = [other for who, other in open_releases if name and who == name]
            if own and _expired(github, _number(row), now):
                continue
            row["superseded"] = own
        waiting.append(row)
    return waiting


def answer(github: GitHub, *, now: datetime) -> list[dict[str, object]]:
    login = github.whoami()
    results: list[dict[str, object]] = []
    for row in pending(github, login=login, now=now):
        number = _number(row)
        issue: dict[str, object] = {"number": number}
        if "/pull/" in str(row["html_url"]):
            issue["pull_request"] = {}
        payload = {
            "action": "created",
            "sender": {"login": login, "type": "User"},
            "issue": issue,
            "comment": row,
        }
        environment = {
            "GITHUB_ACTOR": login,
            "GITHUB_REPOSITORY": github.repo,
            "ROTISSERIE_LOCAL_ANSWER": "true",
        }
        try:
            # An unreadable store fails here, before anything is written on the item.
            labelclaims._holder(github, number)
            result = labelclaims.handle(github, "issue_comment", payload, environment)
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the others
            result = {"status": "failed", "reason": type(exc).__name__}
        results.append({"number": number, "comment": row["id"], **result})
    return results
