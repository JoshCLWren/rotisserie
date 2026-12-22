#!/usr/bin/env python3
"""Re-age an old pull request: one fresh commit on current main, first in line.

GitHub keeps a trial merge of every open pull request. Its tree is main plus the
pull request's net change, so a commit with that tree and main as its only
parent is the whole pull request, current, in one commit. No checkout is needed.

A re-age:

- leaves approved, held, blocked, draft, fork, manual-only and bot PRs alone;
- changes no code when the trial merge conflicts; it moves the PR to the front
  of the queue for conflict repair and names the likely files;
- holds the PR's target lease while it writes;
- opens the replacement first, then closes the old PR; the old branch stays;
- names its branch after the old PR and head, so a rerun finishes the same
  replacement instead of opening a second one;
- never carries an approval over.

The console (``baste re-age``) and the scheduled stale check share this module.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from factory_branch_sync import QUEUE_LABEL, TICK_SYNC_BUDGET, GhHub, HubError, Leases, leases_for
from factory_work_policy import is_manual_only

RE_AGED = "re-aged"
WOULD = "would-re-age"
SKIPPED = "skipped"
CONFLICTS = "conflicts"
ERROR = "error"

START = "<!-- rotisserie-re-age-start -->"
END = "<!-- rotisserie-re-age-end -->"
SECTION = re.compile(rf"\n*{START}.*?{END}\n*", re.DOTALL)
MARKER = re.compile(r"<!-- rotisserie-re-age-v1:from-(\d+):opened-(\S+):count-(\d+) -->")
CONFLICT_MARKER = "<!-- rotisserie-re-age-conflict-v1:{head} -->"
TRAILER = re.compile(r"^(Co-Authored-By|Model): *(\S.*)$", re.IGNORECASE | re.MULTILINE)
FACTORY_BRANCH = re.compile(r"^factory/\d+-(\d+)-")
OWNER = re.compile(r"^(?:factory:(?:unowned|local|claimed|[0-9]+)|agent:.*)$")
BLOCKED = frozenset({"factory:blocked", "factory:parked"})
STAGES = frozenset(
    f"factory:{name}" for name in ("building", "review", "changes-requested", "ci", "ready")
)
APPROVED = frozenset({"factory:ci", "factory:ready"})
BOTS = ("dependabot", "renovate")
FRONT = "ralph-priority:critical"
# GitHub rebuilds a trial merge after it is read; wait for that rebuild.
REBUILD_WAITS = (2.0, 4.0, 8.0)

THREADS = """query($owner:String!,$name:String!,$number:Int!,$after:String){
repository(owner:$owner,name:$name){pullRequest(number:$number){
reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor}
nodes{isResolved path line comments(first:1){nodes{body url}}}}}}}"""


class Api(Protocol):
    """One GitHub request: a JSON body in, decoded JSON out, HubError on failure."""

    def __call__(self, path: str, method: str = "GET", body: object | None = None) -> Any: ...


@dataclass(frozen=True)
class Outcome:
    pr: int
    status: str
    text: str
    replacement: int = 0
    count: int = 0
    files: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status != ERROR

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "ok": self.ok}


def gh_api(path: str, method: str = "GET", body: object | None = None) -> Any:
    """``Api`` over the gh CLI, as every factory script reaches GitHub."""
    command = ["gh", "api", path, "--method", method]
    if body is not None:
        command += ["--input", "-"]
    proc = subprocess.run(
        command,
        input=None if body is None else json.dumps(body),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if proc.returncode:
        raise HubError((proc.stderr or proc.stdout).strip() or f"gh api {path} failed")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def _pages(api: Api, path: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    page = 1
    while True:
        joint = "&" if "?" in path else "?"
        rows = api(f"{path}{joint}per_page=100&page={page}") or []
        found += rows
        if len(rows) < 100:
            return found
        page += 1


def label_names(pull: Mapping[str, Any]) -> set[str]:
    return {str(label["name"]) for label in pull.get("labels") or []}


def skip_reason(pull: Mapping[str, Any], repo: str) -> str:
    """Why this pull request must not be re-aged, or ""."""
    labels = label_names(pull)
    head = pull["head"]
    login = str((pull.get("user") or {}).get("login") or "").lower()
    if pull.get("state") != "open":
        return "it is not open"
    if pull.get("draft"):
        return "it is a draft"
    if ((head.get("repo") or {}).get("full_name") or "").lower() != repo.lower():
        return "it comes from a fork"
    if login.startswith(BOTS) or str(head["ref"]).startswith(tuple(f"{b}/" for b in BOTS)):
        return "a dependency bot maintains it"
    if is_manual_only(str(pull.get("body") or "")):
        return "it is marked manual-only"
    held = sorted(labels & BLOCKED)
    if held:
        return f"it is on hold ({held[0]})"
    if labels & APPROVED:
        return "it is approved; merge it instead"
    return ""


def review_state(reviews: Iterable[Mapping[str, Any]], head: str) -> tuple[bool, list[Any]]:
    """Whether ``head`` is approved, and each author's standing change request."""
    latest: dict[str, Mapping[str, Any]] = {}
    for review in reviews:
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[str((review.get("user") or {}).get("login") or "")] = review
    wanted = [r for r in latest.values() if r["state"] == "CHANGES_REQUESTED"]
    approved = any(
        r["state"] == "APPROVED" and r.get("commit_id") == head for r in latest.values()
    )
    return approved and not wanted, wanted


def open_threads(api: Api, repo: str, number: int) -> list[dict[str, Any]]:
    owner, name = repo.split("/", 1)
    found: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        variables = {"owner": owner, "name": name, "number": number, "after": after}
        answer = api("graphql", "POST", {"query": THREADS, "variables": variables})
        try:
            threads = answer["data"]["repository"]["pullRequest"]["reviewThreads"]
        except (KeyError, TypeError) as exc:
            raise HubError("its review threads could not be read") from exc
        found += [node for node in threads["nodes"] if not node["isResolved"]]
        if not threads["pageInfo"]["hasNextPage"]:
            return found
        after = threads["pageInfo"]["endCursor"]


def _quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.strip().splitlines())


def findings_text(wanted: Sequence[Mapping[str, Any]], threads: Sequence[Mapping[str, Any]]) -> str:
    parts = [
        f"[Changes requested]({review.get('html_url')}):\n{_quote(str(review.get('body') or ''))}"
        for review in wanted
    ]
    for thread in threads:
        first = (thread["comments"]["nodes"] or [{}])[0]
        place = f"{thread['path']}:{thread['line']}" if thread.get("line") else thread["path"]
        parts.append(f"[`{place}`]({first.get('url')}):\n{_quote(str(first.get('body') or ''))}")
    return "\n\n".join(parts)


def history(pull: Mapping[str, Any]) -> tuple[str, int]:
    """When the work was first opened, and how often it was re-aged already."""
    found = MARKER.search(str(pull.get("body") or ""))
    return (found[2], int(found[3])) if found else (str(pull["created_at"]), 0)


def build_body(pull: Mapping[str, Any], findings: str) -> str:
    opened, count = history(pull)
    number = pull["number"]
    body = SECTION.sub("\n\n", str(pull.get("body") or "")).strip()
    linked = FACTORY_BRANCH.match(str(pull["head"]["ref"]))
    lines = [
        START,
        MARKER.pattern.replace(r"(\d+)", str(number), 1)
        .replace(r"(\S+)", opened)
        .replace(r"(\d+)", str(count + 1)),
        "## Re-aged",
        "",
        f"Same change as #{number}, as one commit on current main. First opened "
        f"{opened[:10]}; re-aged {count + 1} time{'s' if count else ''}. "
        "It needs a new review and new checks.",
    ]
    if linked and not re.search(rf"#{linked[1]}\b", body):
        lines += ["", f"Part of #{linked[1]}."]
    if findings:
        lines += ["", "### Findings still open", "", findings]
    return "\n".join([body, "", *lines, END]).strip() + "\n"


def commit_message(pull: Mapping[str, Any], commits: Iterable[Mapping[str, Any]]) -> str:
    """The title plus every co-author and model credit, in one trailer block."""
    people: dict[str, None] = {}
    models: dict[str, None] = {}
    for entry in commits:
        commit = entry["commit"]
        if len(entry.get("parents") or []) > 1:
            continue  # merges of main are not the pull request's own work
        author = commit.get("author") or {}
        if author.get("name") and author.get("email"):
            people[f"Co-Authored-By: {author['name']} <{author['email']}>"] = None
        for name, value in TRAILER.findall(str(commit.get("message") or "")):
            if name.lower() == "model":
                models[f"Model: {value.strip()}"] = None
            else:
                people[f"Co-Authored-By: {value.strip()}"] = None
    credits = [*people, *models]
    text = f"{pull['title']}\n\nRe-aged from #{pull['number']}."
    return text + ("\n\n" + "\n".join(credits) if credits else "") + "\n"


def new_labels(labels: Iterable[str], *, repair: bool) -> list[str]:
    kept = {
        label
        for label in labels
        if not OWNER.match(label)
        and label not in STAGES
        and label != QUEUE_LABEL
        and not label.startswith("ralph-priority:")
    }
    stage = "factory:changes-requested" if repair else "factory:review"
    return sorted(kept | {"factory", "factory:unowned", stage, FRONT})


class ReAger:
    """Re-ages pull requests of one repository through ``api`` under ``leases``."""

    def __init__(
        self,
        api: Api,
        leases: Leases,
        repo: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api = api
        self.leases = leases
        self.repo = repo
        self.root = f"repos/{repo}"
        self.sleep = sleep

    def run(self, number: int, *, dry_run: bool = False) -> Outcome:
        try:
            return self._run(number, dry_run)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            return Outcome(number, ERROR, f"PR #{number}: not re-aged: {exc}")

    def _run(self, number: int, dry_run: bool) -> Outcome:
        pull = self.api(f"{self.root}/pulls/{number}")
        head = str(pull["head"]["sha"])

        def skipped(reason: str) -> Outcome:
            return Outcome(number, SKIPPED, f"PR #{number}: left alone, {reason}")

        reason = skip_reason(pull, self.repo)
        if reason:
            return skipped(reason)
        approved, wanted = review_state(_pages(self.api, f"{self.root}/pulls/{number}/reviews"), head)
        if approved:
            return skipped("it is approved; merge it instead")
        holder = self.leases.holder(number)
        if holder:
            return skipped(f"{holder} holds it")
        branch = f"factory/re-age-{number}-{head[:12]}"
        existing = self._replacement(branch)
        if existing and existing["state"] != "open":
            return skipped(f"#{existing['number']} already replaced this commit")
        tree = base = ""
        if not existing:
            pull, base, tree = self._trial_merge(pull)
            if not tree:
                return self._conflict(pull, dry_run)
            if tree == self._tree(base):
                return skipped("main already contains its change")
        count = history(pull)[1] + 1
        if dry_run:
            text = f"PR #{number}: would become one commit on current main (re-age {count})"
            return Outcome(number, WOULD, text, count=count)
        token = self.leases.acquire(number)
        if token is None:
            return skipped("a worker took it first")
        try:
            now = self.api(f"{self.root}/pulls/{number}")
            if now["state"] != "open" or now["head"]["sha"] != head:
                return skipped("it changed while it was being re-aged")
            fresh = existing or self._open(now, wanted, branch, base, tree)
            self._finish(now, fresh, repair=bool(wanted))
        finally:
            try:
                self.leases.release(number, token)
            except (RuntimeError, OSError):
                pass  # the short lease lifetime frees it
        text = f"PR #{number}: re-aged as #{fresh['number']} (re-age {count})"
        return Outcome(number, RE_AGED, text, int(fresh["number"]), count)

    def _tree(self, commit: str) -> str:
        return str(self.api(f"{self.root}/git/commits/{commit}")["tree"]["sha"])

    def _replacement(self, branch: str) -> dict[str, Any] | None:
        owner = self.repo.split("/", 1)[0]
        rows = self.api(f"{self.root}/pulls?head={owner}:{branch}&state=all") or []
        return next((r for r in rows if r["state"] == "open"), rows[0] if rows else None)

    def _trial_merge(self, pull: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """``(pull, main, tree)``; an empty tree means the two conflict."""
        head = pull["head"]["sha"]
        for wait in (*REBUILD_WAITS, None):
            if pull.get("mergeable") is False:
                return pull, "", ""
            merge = pull.get("merge_commit_sha")
            if pull.get("mergeable") and merge:
                base = self.api(f"{self.root}/git/ref/heads/{pull['base']['ref']}")["object"]["sha"]
                commit = self.api(f"{self.root}/git/commits/{merge}")
                if [parent["sha"] for parent in commit["parents"]] == [base, head]:
                    return pull, base, commit["tree"]["sha"]
            if wait is None:
                break
            self.sleep(wait)
            pull = self.api(f"{self.root}/pulls/{pull['number']}")
            if pull["head"]["sha"] != head:
                raise HubError("a push landed while it was being read")
        raise HubError("GitHub has not rebuilt its trial merge against current main yet; try again")

    def _conflict(self, pull: Mapping[str, Any], dry_run: bool) -> Outcome:
        """Change no code; put the PR first in line for conflict repair."""
        number = pull["number"]
        compare = self.api(
            f"{self.root}/compare/{pull['head']['sha']}...{pull['base']['ref']}"
        )
        moved = {row["filename"] for row in compare.get("files") or []}
        own = [row["filename"] for row in _pages(self.api, f"{self.root}/pulls/{number}/files")]
        files = tuple(sorted(moved & set(own)))
        names = ", ".join(files) or "GitHub does not name the files"
        text = f"PR #{number}: conflicts with main, so a worker must repair it first ({names})"
        if dry_run:
            return Outcome(number, CONFLICTS, text, files=files)
        labels = label_names(pull)
        if FRONT not in labels:
            kept = {label for label in labels if not label.startswith("ralph-priority:")}
            self._label(number, sorted(kept | {FRONT}))
        marker = CONFLICT_MARKER.format(head=pull["head"]["sha"])
        listed = "\n".join(f"- `{name}`" for name in files) or "GitHub does not name them."
        self._comment(
            number,
            marker,
            "This conflicts with main, so it was not re-aged. Merge main in, repair the "
            f"conflicts and push.\n\nFiles changed on both sides:\n\n{listed}\n",
        )
        return Outcome(number, CONFLICTS, text, files=files)

    def _comment(self, number: int, marker: str, text: str) -> None:
        """Say it once: a rerun finds its own marker and stays quiet."""
        path = f"{self.root}/issues/{number}/comments"
        if not any(marker in str(row.get("body") or "") for row in _pages(self.api, path)):
            self.api(path, "POST", {"body": f"{marker}\n{text}"})

    def _label(self, number: int, labels: list[str]) -> None:
        self.api(f"{self.root}/issues/{number}/labels", "PUT", {"labels": labels})

    def _open(
        self, pull: Mapping[str, Any], wanted: Sequence[Any], branch: str, base: str, tree: str
    ) -> dict[str, Any]:
        number = pull["number"]
        # Read everything the new body needs before the first write.
        body = build_body(pull, findings_text(wanted, open_threads(self.api, self.repo, number)))
        refs = self.api(f"{self.root}/git/matching-refs/heads/{branch}") or []
        if not any(ref["ref"] == f"refs/heads/{branch}" for ref in refs):
            commits = _pages(self.api, f"{self.root}/pulls/{number}/commits")
            commit = self.api(
                f"{self.root}/git/commits",
                "POST",
                {"message": commit_message(pull, commits), "tree": tree, "parents": [base]},
            )
            ref = {"ref": f"refs/heads/{branch}", "sha": commit["sha"]}
            self.api(f"{self.root}/git/refs", "POST", ref)
        fields = {
            "title": pull["title"],
            "body": body,
            "head": branch,
            "base": pull["base"]["ref"],
        }
        opened: dict[str, Any] = self.api(f"{self.root}/pulls", "POST", fields)
        return opened

    def _finish(self, old: Mapping[str, Any], fresh: Mapping[str, Any], *, repair: bool) -> None:
        """Label the replacement, then close the old PR. Safe to repeat."""
        number, new = old["number"], fresh["number"]
        self._label(new, new_labels(label_names(old), repair=repair))
        text = f"Re-aged as #{new}: the same change, as one commit on main. This branch stays."
        self._comment(number, f"<!-- rotisserie-re-age-v1:to-{new} -->", text)
        self.api(f"{self.root}/pulls/{number}", "PATCH", {"state": "closed"})


def stale_numbers(report: Mapping[str, Any]) -> list[int]:
    """Stale PRs from ``factory-work-controller.py stale``, oldest first."""
    rows = [row for row in report.get("results") or [] if row.get("status") == "stale-preserved"]
    rows.sort(key=lambda row: row["age_seconds"], reverse=True)
    return [int(row["pr"]) for row in rows]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-age the pull requests a stale report names")
    parser.add_argument("--report", required=True, help="JSON from the controller's stale command")
    parser.add_argument("--holder", required=True, help="name recorded on the lease")
    parser.add_argument("--max", type=int, default=TICK_SYNC_BUDGET, help="most PRs to re-age")
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args(argv)
    repo = os.environ["GITHUB_REPOSITORY"]
    report = json.loads(Path(arguments.report).read_text())
    ager = ReAger(gh_api, leases_for(repo, GhHub(repo), arguments.holder), repo)
    done = 0
    failed = False
    for number in stale_numbers(report):
        if done >= arguments.max:
            break
        outcome = ager.run(number, dry_run=arguments.dry_run)
        done += outcome.status in (RE_AGED, WOULD)
        failed = failed or not outcome.ok
        print(json.dumps(outcome.to_dict()))
    return 1 if failed else 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
