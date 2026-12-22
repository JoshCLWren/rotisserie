"""A small in-memory GitHub and lease store for the re-age tests (no network)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "factory/.github/scripts"))
import factory_re_age as re_age

REPO = "acme/shop"
MAIN, HEAD = "m" * 40, "a" * 40


class Crash(RuntimeError):
    pass


class Hub:
    """A small GitHub: enough state for a re-age to read back what it wrote."""

    def __init__(self) -> None:
        self.main = MAIN
        self.pulls: dict[int, dict] = {}
        self.commits = {MAIN: {"tree": {"sha": "tree-main"}, "parents": []}}
        self.refs: dict[str, str] = {}
        self.comments: dict[int, list[dict]] = {}
        self.reviews: dict[int, list[dict]] = {}
        self.threads: list[dict] = []
        self.log = [
            {
                "parents": [{}],
                "commit": {
                    "message": "work\n\nModel: glm-5.3",
                    "author": {"name": "Ada", "email": "ada@example.com"},
                },
            }
        ]
        self.moved = ["db.rs", "only-main.rs"]
        self.files = ["db.rs", "only-pr.rs"]
        self.writes: list[tuple[str, str]] = []
        self.crash_on = ""

    def add(self, number: int = 7, **changes) -> dict:
        merge = f"merge-{number}"
        pull = {
            "number": number, "state": "open", "draft": False, "title": "Fix the shelf",
            "body": "Closes #5.", "created_at": "2026-12-01T10:00:00Z",
            "user": {"login": "ada"}, "mergeable": True, "merge_commit_sha": merge,
            "head": {"sha": HEAD, "ref": "fix/shelf", "repo": {"full_name": REPO}},
            "base": {"ref": "main"}, "labels": [{"name": "factory"}, {"name": "factory:review"}],
        }  # fmt: skip
        pull.update(changes)
        self.pulls[number] = pull
        parents = [{"sha": self.main}, {"sha": pull["head"]["sha"]}]
        self.commits[merge] = {"tree": {"sha": "tree-both"}, "parents": parents}
        return pull

    def labels(self, number: int) -> set[str]:
        return {label["name"] for label in self.pulls[number]["labels"]}

    def __call__(self, path, method="GET", body=None):
        path = path.removeprefix(f"repos/{REPO}/")
        if path == "graphql":
            page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.threads}
            return {"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}
        if method != "GET":
            self.writes.append((method, path))
            if self.crash_on and re.search(self.crash_on, f"{method} {path}"):
                self.crash_on = ""
                raise Crash("connection lost")
        base, _, query = path.partition("?")
        parts = base.split("/")
        if base == "pulls" and method == "GET":
            branch = re.search(r"head=acme:([^&]+)", query)[1]
            return [p for p in self.pulls.values() if p["head"]["ref"] == branch]
        if base == "pulls":
            number = max(self.pulls) + 1
            pull = self.add(number, title=body["title"], body=body["body"], labels=[])
            pull["head"] = {**pull["head"], "ref": body["head"], "sha": self.refs[body["head"]]}
            self.commits[f"merge-{number}"]["parents"][1]["sha"] = pull["head"]["sha"]
            return pull
        if parts[0] == "pulls" and len(parts) == 2:
            pull = self.pulls[int(parts[1])]
            pull.update(body or {})
            return json.loads(json.dumps(pull))
        if parts[0] == "pulls":
            rows = {
                "reviews": self.reviews.get(int(parts[1]), []),
                "commits": self.log,
                "files": [{"filename": name} for name in self.files],
            }[parts[2]]
            return rows
        if parts[0] == "compare":
            return {"files": [{"filename": name} for name in self.moved]}
        if parts[2:3] == ["labels"]:
            number = int(parts[1])
            names = set() if method == "PUT" else self.labels(number)
            names |= set((body or {}).get("labels", []))
            names -= {unquote(name) for name in parts[3:]}
            self.pulls[number]["labels"] = [{"name": name} for name in sorted(names)]
            return None
        if parts[2:] == ["comments"]:
            rows = self.comments.setdefault(int(parts[1]), [])
            if method == "POST":
                rows.append(body)
            return rows
        if base.startswith("git/ref/heads/"):
            return {"object": {"sha": self.main}}
        if base.startswith("git/matching-refs/"):
            prefix = base.removeprefix("git/matching-refs/heads/")
            return [{"ref": f"refs/heads/{n}"} for n in self.refs if n.startswith(prefix)]
        if base == "git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return None
        if base == "git/commits":
            sha = f"fresh-{len(self.commits)}"
            tree, parents = {"sha": body["tree"]}, [{"sha": p} for p in body["parents"]]
            self.commits[sha] = {"tree": tree, "parents": parents, "message": body["message"]}
            return {"sha": sha}
        if base.startswith("git/commits/"):
            return self.commits[parts[2]]
        raise AssertionError(f"unexpected request: {method} {path}")


class Leases:
    consulted = True

    def __init__(self, holder=None, token: str | None = "token") -> None:
        self.held, self.token = holder, token
        self.released: list[int] = []

    def holder(self, number):
        return self.held

    def acquire(self, number):
        return self.token

    def release(self, number, token):
        self.released.append(number)


def ager(hub, leases=None, sleep=lambda _: None):
    return re_age.ReAger(hub, leases or Leases(), REPO, sleep=sleep)
