"""Repository-pinned inputs to the board's deterministic job requirements."""

from __future__ import annotations

import base64
import binascii
import json
import tomllib
from dataclasses import dataclass

from rotisserie.domain.job_needs import Needs, PathIndex, Rule, resolve, rules
from rotisserie.factory_console.github import GitHub, GitHubError, Obj, items, obj, string


@dataclass(frozen=True)
class Policy:
    tree_sha: str
    index: PathIndex
    checks: tuple[Rule, ...]

    def issue(self, issue: Obj) -> Needs:
        text = f"{string(issue, 'title')}\n{string(issue, 'body')}"
        return resolve(self.index.issue_paths(text), self.checks)

    def pull(self, pull: Obj) -> Needs:
        return resolve(
            (string(row, "path") for row in items(obj(pull.get("files")).get("nodes"))), self.checks
        )


def read(github: GitHub) -> Policy:
    # HEAD is the repository's own default branch, not necessarily "main".
    # Fetch the config blob by the immutable ID in *this* tree, not a
    # second live branch lookup. Do not publish guesses from partial inputs.
    tree = obj(github.repo_api("git/trees/HEAD?recursive=1"))
    rev = string(tree, "sha")
    if tree.get("truncated") is not False or not rev or not isinstance(tree.get("tree"), list):
        raise GitHubError("Job needs: incomplete default-branch Git tree")
    blobs = {
        string(e, "path"): string(e, "sha") for e in items(tree["tree"]) if e.get("type") == "blob"
    }
    config = blobs.get(".rotisserie/config.toml")
    policy: tuple[Rule, ...] = ()
    if config:
        record = obj(github.repo_api(f"git/blobs/{config}", final=config))
        if record.get("sha") != config or record.get("encoding") != "base64":
            raise GitHubError("Job needs: incomplete repository config blob")
        try:
            source = base64.b64decode(
                "".join(string(record, "content").splitlines()), validate=True
            ).decode()
            policy = rules(tomllib.loads(source))
        except (ValueError, binascii.Error) as exc:
            raise GitHubError(f"Job needs: invalid .rotisserie/config.toml at {rev}") from exc
    return Policy(rev, PathIndex(blobs), policy)


def complete_pull_files(github: GitHub, pulls: list[Obj]) -> list[Obj]:
    """Follow nested file cursors on the same head; never silently lose file 101."""
    owner, name = github.repo.split("/", 1)
    query = (
        "query($owner:String!,$name:String!,$n:Int!,$cursor:String!){"
        "repository(owner:$owner,name:$name){pullRequest(number:$n){headRefOid "
        "files(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{path}}}}}"
    )
    for pull in pulls:
        first = obj(pull.get("files"))
        nodes = items(first.get("nodes"))
        page = obj(first.get("pageInfo"))
        seen: set[str] = set()
        while page.get("hasNextPage") is True:
            cursor = string(page, "endCursor")
            if not cursor or cursor in seen:
                raise GitHubError("Job needs: pull file cursor did not advance")
            seen.add(cursor)
            reply = obj(
                json.loads(
                    github.gh(
                        "api",
                        "graphql",
                        "-f",
                        f"query={query}",
                        "-f",
                        f"owner={owner}",
                        "-f",
                        f"name={name}",
                        "-F",
                        f"n={pull['number']}",
                        "-f",
                        f"cursor={cursor}",
                    )
                )
            )
            following = obj(obj(obj(reply.get("data")).get("repository")).get("pullRequest"))
            files = obj(following.get("files"))
            page = obj(files.get("pageInfo"))
            if (
                not string(pull, "headRefOid")
                or following.get("headRefOid") != pull["headRefOid"]
                or not isinstance(files.get("nodes"), list)
                or not isinstance(page.get("hasNextPage"), bool)
            ):
                raise GitHubError("Job needs: pull head changed or file page is incomplete")
            nodes += items(files.get("nodes"))
        expected = pull.get("changedFiles")
        if isinstance(expected, int) and expected != len(nodes):
            raise GitHubError("Job needs: incomplete pull file inventory")
        pull["files"] = {"nodes": list(nodes)}
    return pulls
