"""Read candidate issues' dependency edges in one read-only GraphQL operation."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    GitHubGraphQLUnavailableError,
    integer,
    obj,
    string,
)

type Blocker = tuple[bool, str]
UNREADABLE: Blocker = (True, "GitHub's dependency list could not be read, which counts as blocked")


def _result(issue: JSON) -> Blocker:
    edges = obj(obj(issue).get("blockedBy"))
    nodes = edges.get("nodes")
    if not isinstance(nodes, list) or obj(edges.get("pageInfo")).get("hasNextPage") is not False:
        return UNREADABLE
    opened = []
    for node in nodes:
        row = obj(node)
        number = integer(row, "number")
        state = string(row, "state")
        if number is None or state not in ("OPEN", "CLOSED"):
            return UNREADABLE
        if state == "OPEN":
            opened.append(f"#{number}")
    return (
        (True, "GitHub lists open blocking issues: " + ", ".join(opened)) if opened else (False, "")
    )


def read(
    github: GitHub, numbers: Sequence[int], rest: Callable[[GitHub, int], Blocker]
) -> dict[int, Blocker]:
    if not numbers:
        return {}
    if not github.rest_only:
        owner, name = github.repo.split("/", 1)
        fields = "blockedBy(first: 100) { nodes { number state } pageInfo { hasNextPage } }"
        aliases = " ".join(f"i{n}: issue(number: {n}) {{ {fields} }}" for n in numbers)
        query = "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
        try:
            reply = obj(
                json.loads(
                    github.gh(
                        "api",
                        "graphql",
                        "-f",
                        f"query={query}{aliases}}}}}",
                        "-f",
                        f"owner={owner}",
                        "-f",
                        f"name={name}",
                    )
                )
            )
        except GitHubGraphQLUnavailableError:
            pass  # Preserve REST-only support when this token cannot use GraphQL.
        except GitHubError, ValueError:
            return dict.fromkeys(numbers, UNREADABLE)
        else:
            repo = obj(obj(reply.get("data")).get("repository"))
            if reply.get("errors"):
                return dict.fromkeys(numbers, UNREADABLE)
            return {n: _result(repo.get(f"i{n}")) for n in numbers}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(numbers, pool.map(lambda n: rest(github, n), numbers), strict=True))
