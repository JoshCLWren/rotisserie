"""Answer claim commands from this computer, without waiting for an Actions runner."""

from __future__ import annotations

from datetime import datetime, timedelta

from rotisserie.factory_console.github import GitHub, items, obj, string
from rotisserie.factory_console.service import commentclaims, labelclaims

# Older commands are left to the Actions job, which is slow but never skips one.
WINDOW = timedelta(hours=2)


def pending(github: GitHub, *, login: str, now: datetime) -> list[dict[str, object]]:
    """Unanswered commands by ``login``, oldest first.

    Outside Actions a claim is recorded for the local login. A command by anyone
    else must therefore stay with the Actions job, which knows its real author.
    """
    since = (now - WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    route = f"issues/comments?since={since}&sort=created&direction=desc&per_page=100"
    rows = items(github.repo_api(route))
    return [
        dict(row)
        for row in reversed(rows)
        if string(obj(row.get("user")), "login") == login
        and string(row, "created_at") >= since
        and row.get("created_at") == row.get("updated_at")
        and not obj(row.get("reactions")).get("eyes")
        and commentclaims.parse(string(row, "body"))
    ]


def answer(github: GitHub, *, now: datetime) -> list[dict[str, object]]:
    login = github.whoami()
    results: list[dict[str, object]] = []
    for row in pending(github, login=login, now=now):
        number = int(str(row["issue_url"]).rsplit("/", 1)[1])
        issue: dict[str, object] = {"number": number}
        if "/pull/" in str(row["html_url"]):
            issue["pull_request"] = {}
        payload = {
            "action": "created",
            "sender": {"login": login, "type": "User"},
            "issue": issue,
            "comment": row,
        }
        environment = {"GITHUB_ACTOR": login, "GITHUB_REPOSITORY": github.repo}
        try:
            result = labelclaims.handle(github, "issue_comment", payload, environment)
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the others
            _give_back(github, row["id"], login)
            result = {"status": "failed", "reason": type(exc).__name__}
        results.append({"number": number, "comment": row["id"], **result})
    return results


def _give_back(github: GitHub, comment: object, login: str) -> None:
    """Remove the mark, so that the Actions job or the next pass answers instead."""
    route = f"issues/comments/{comment}/reactions"
    for row in items(github.repo_api(f"{route}?content=eyes&per_page=100")):
        if string(obj(row.get("user")), "login") == login:
            github.gh("api", f"repos/{github.repo}/{route}/{row['id']}", "--method", "DELETE")
