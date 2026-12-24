"""Find one eligible implementation PR without guessing among same-account work."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, obj, string
from rotisserie.factory_console.service import partial_handoff


@dataclass(frozen=True)
class Evidence:
    url: str = ""
    head: str = ""
    metadata: str = ""


def discover(github: GitHub, claim: Mapping[str, object]) -> Evidence:
    target = int(str(claim["target"]).split(":")[1])
    core = runtime.module("factory_work_policy")
    rows = json.loads(
        github.gh(
            "pr",
            "list",
            "--repo",
            github.repo,
            "--state",
            "open",
            "--author",
            str(claim.get("actor")),
            "--limit",
            "1000",
            "--json",
            "number,isDraft,body,title,headRefName",
        )
    )
    if (
        not isinstance(rows, list)
        or len(rows) >= 1000
        or not all(
            isinstance(row, dict)
            and type(row.get("number")) is int
            and isinstance(row.get("body"), str)
            and isinstance(row.get("isDraft"), bool)
            for row in rows
        )
    ):
        raise ValueError("incomplete implementation PR inventory")
    matches: list[Evidence] = []
    for row in rows:
        body = string(row, "body")
        if row.get("isDraft"):
            continue
        if core.issue_explicitly_closed_by_pr(row) == target:
            matches.append(Evidence(f"https://github.com/{github.repo}/pull/{int(row['number'])}"))
        elif partial_handoff.has_partial(body):
            if partial_handoff.local_target(body) != target:
                continue
            number = int(row["number"])
            live = obj(github.repo_api(f"pulls/{number}"))
            try:
                partial_handoff.validate(github, claim, live)
            except ValueError:
                continue
            matches.append(
                Evidence(
                    f"https://github.com/{github.repo}/pull/{number}",
                    string(obj(live.get("head")), "sha"),
                    partial_handoff.metadata_digest(live),
                )
            )
    if len(matches) > 1:
        raise ValueError("ambiguous implementation PR evidence")
    return matches[0] if matches else Evidence()
