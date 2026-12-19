"""REST answers for ``gh issue|pr list|view --json`` when GitHub GraphQL is refused.

``gh issue list`` and ``gh pr list`` always use GraphQL. Some GitHub tokens and
proxies (fine-grained tokens without GraphQL, sandboxed agent sessions) allow
only the REST API, and then every console read that lists issues or pull
requests fails. This module rebuilds the same JSON rows from REST, field by
field, so the commands keep working. It covers only the fields it can
reproduce exactly; any other field or flag returns ``None`` and the caller
reports the original GraphQL error.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import cast

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None
type Row = dict[str, JSON]
type Fetch = Callable[[str], JSON]

PAGE = 100
# REST provides mergeability only on the individual PR endpoint, so each listed
# PR costs one detail read; the caller's own --limit already bounds that.
FLAGS = {
    "--repo": "repo",
    "-R": "repo",
    "--json": "json",
    "--state": "state",
    "-s": "state",
    "--limit": "limit",
    "-L": "limit",
    "--author": "author",
    "-A": "author",
}
MERGE_STATES = {
    "clean": "CLEAN",
    "dirty": "DIRTY",
    "blocked": "BLOCKED",
    "behind": "BEHIND",
    "unstable": "UNSTABLE",
    "draft": "DRAFT",
    "has_hooks": "HAS_HOOKS",
}
COMMON = frozenset(
    {"number", "title", "body", "labels", "createdAt", "updatedAt", "closedAt", "url"}
    | {"state", "author", "assignees", "id"}
)
PR_ONLY = frozenset(
    {"headRefName", "headRefOid", "baseRefName", "isDraft", "isCrossRepository", "mergedAt"}
)
NEEDS_DETAIL = frozenset({"mergeable", "mergeStateStatus"})


def merge_state_unavailable(row: Row) -> bool:
    """Whether the fallback lacks the full mergeability evidence a policy needs."""
    return any(row.get(field) in (None, "UNKNOWN") for field in NEEDS_DETAIL)


def _parse(args: Sequence[str]) -> tuple[str, str, dict[str, str], list[str]] | None:
    if len(args) < 2 or args[0] not in ("issue", "pr") or args[1] not in ("list", "view"):
        return None
    options: dict[str, str] = {}
    positional: list[str] = []
    rest = list(args[2:])
    while rest:
        arg = rest.pop(0)
        if arg.startswith("-"):
            name, equals, value = arg.partition("=")
            if name not in FLAGS:
                return None
            if not equals:
                if not rest:
                    return None
                value = rest.pop(0)
            options[FLAGS[name]] = value
        else:
            positional.append(arg)
    return args[0], args[1], options, positional


def supported(args: Sequence[str]) -> bool:
    """True when :func:`run` can answer this exact ``gh`` call from REST."""
    parsed = _parse(args)
    if parsed is None:
        return False
    kind, verb, options, positional = parsed
    if "json" not in options or "repo" not in options:
        return False
    if verb == "view" and len(positional) != 1:
        return False
    if verb == "list" and (
        positional or options.get("state", "open") not in ("open", "closed", "all")
    ):
        return False
    allowed = COMMON | (PR_ONLY | NEEDS_DETAIL if kind == "pr" else frozenset())
    return all(field in allowed for field in options["json"].split(",") if field)


def _user(value: JSON) -> JSON:
    if not isinstance(value, dict):
        return None
    return {"login": value.get("login"), "is_bot": value.get("type") == "Bot"}


def _labels(row: Row) -> JSON:
    found: list[JSON] = []
    for label in cast(list[JSON], row.get("labels") or []):
        if isinstance(label, dict):
            found.append(
                {
                    "id": label.get("node_id"),
                    "name": label.get("name"),
                    "color": label.get("color"),
                    "description": label.get("description") or "",
                }
            )
    return found


def _ref(row: Row, side: str) -> Row:
    value = row.get(side)
    return value if isinstance(value, dict) else {}


def _repo_name(ref: Row) -> JSON:
    repo = ref.get("repo")
    return repo.get("full_name") if isinstance(repo, dict) else None


def _field(field: str, row: Row, kind: str) -> JSON:
    simple: dict[str, str] = {
        "number": "number",
        "title": "title",
        "createdAt": "created_at",
        "updatedAt": "updated_at",
        "closedAt": "closed_at",
        "mergedAt": "merged_at",
        "url": "html_url",
        "id": "node_id",
    }
    if field in simple:
        return row.get(simple[field])
    if field == "body":
        return row.get("body") or ""
    if field == "labels":
        return _labels(row)
    if field == "state":
        if kind == "pr" and row.get("merged_at"):
            return "MERGED"
        return str(row.get("state") or "").upper()
    if field == "author":
        return _user(row.get("user"))
    if field == "assignees":
        return [_user(user) for user in cast(list[JSON], row.get("assignees") or [])]
    if field == "headRefName":
        return _ref(row, "head").get("ref")
    if field == "headRefOid":
        return _ref(row, "head").get("sha")
    if field == "baseRefName":
        return _ref(row, "base").get("ref")
    if field == "isDraft":
        return bool(row.get("draft"))
    if field == "isCrossRepository":
        return _repo_name(_ref(row, "head")) != _repo_name(_ref(row, "base"))
    if field == "mergeable":
        mergeable = row.get("mergeable")
        if not isinstance(mergeable, bool):
            return "UNKNOWN"
        return "MERGEABLE" if mergeable else "CONFLICTING"
    return MERGE_STATES.get(str(row.get("mergeable_state") or ""), "UNKNOWN")


def _convert(fields: list[str], row: Row, kind: str) -> Row:
    return {field: _field(field, row, kind) for field in fields}


def _pr_snapshot(row: Row, detail: JSON = None) -> Row:
    """Use one current-commit snapshot, or retain the list row without merge evidence."""
    head = _ref(row, "head").get("sha")
    base = _ref(row, "base").get("sha")
    if (
        isinstance(detail, dict)
        and head
        and base
        and _ref(detail, "head").get("sha") == head
        and _ref(detail, "base").get("sha") == base
        and detail.get("state") == row.get("state")
        and detail.get("number") == row.get("number")
    ):
        return detail
    return {key: value for key, value in row.items() if key not in ("mergeable", "mergeable_state")}


def _login(author: str, fetch: Fetch) -> str:
    """The REST login for a ``gh --author`` value, or fail rather than match nothing."""
    if author == "@me":
        user = fetch("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or not login:
            raise ValueError("GitHub did not say who @me is")
        return login
    if author.startswith("app/"):
        return f"{author[len('app/') :]}[bot]"
    return author


def run(args: Sequence[str], fetch: Fetch) -> str:
    """Answer a :func:`supported` ``gh`` call with REST reads through ``fetch``.

    ``fetch`` takes an API path such as ``repos/o/r/issues?state=open`` and
    returns the decoded JSON. The output is the JSON text ``gh`` would print.
    """
    parsed = _parse(args)
    if parsed is None or not supported(args):
        raise ValueError("this gh call has no REST equivalent here")
    kind, verb, options, positional = parsed
    repo = options["repo"]
    fields = [field for field in options["json"].split(",") if field]
    collection = "pulls" if kind == "pr" else "issues"

    if verb == "view":
        number = positional[0].rsplit("/", 1)[-1].lstrip("#")
        if not number.isdigit():
            raise ValueError("view needs an issue or pull request number")
        value = fetch(f"repos/{repo}/{collection}/{number}")
        row = value if isinstance(value, dict) else {}
        return json.dumps(_convert(fields, row, kind))

    limit = int(options.get("limit", "30"))
    author = _login(options.get("author", ""), fetch)
    state = options.get("state", "open")
    rows: list[Row] = []
    page = 1
    while len(rows) < limit:
        batch = fetch(f"repos/{repo}/{collection}?state={state}&per_page={PAGE}&page={page}")
        values = [row for row in batch if isinstance(row, dict)] if isinstance(batch, list) else []
        for row in values:
            if kind == "issue" and "pull_request" in row:
                continue
            user = row.get("user")
            if author and not (isinstance(user, dict) and user.get("login") == author):
                continue
            rows.append(row)
        if len(values) < PAGE:
            break
        page += 1
    selected = rows[:limit]
    if kind == "pr" and NEEDS_DETAIL.intersection(fields):
        selected = [
            _pr_snapshot(
                row,
                fetch(f"repos/{repo}/pulls/{row['number']}")
                if isinstance(row.get("number"), int)
                else None,
            )
            for row in selected
        ]
    return json.dumps([_convert(fields, row, kind) for row in selected])
