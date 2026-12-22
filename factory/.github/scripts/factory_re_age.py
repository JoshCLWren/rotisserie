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
- never carries an approval over, and never drops an open finding.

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
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from factory_branch_sync import QUEUE_LABEL, TICK_SYNC_BUDGET, GhHub, HubError, Leases, leases_for
from factory_merge_guard import HOLD_LABELS
from factory_re_age_text import (
    build_body,
    commit_message,
    earlier_findings,
    factory_verdict,
    findings_text,
    history,
)
from factory_work_policy import is_manual_only

RE_AGED = "re-aged"
WOULD = "would-re-age"
SKIPPED = "skipped"
CONFLICTS = "conflicts"
ERROR = "error"

CONFLICT_MARKER = "<!-- rotisserie-re-age-conflict-v1:{head} -->"
REPAIR_STAGE = "factory:changes-requested"
OWNER = re.compile(r"^(?:factory:(?:unowned|local|claimed|[0-9]+)|agent:.*)$")
# A change request is work to carry over; every other hold waits for a person.
HOLDS = HOLD_LABELS - {REPAIR_STAGE}
STAGES = frozenset(
    f"factory:{name}" for name in ("building", "review", "changes-requested", "ci", "ready")
)
APPROVED = frozenset({"factory:ci", "factory:ready"})
BOTS = ("dependabot", "renovate")
FRONT = "ralph-priority:critical"
BRANCH = "factory/re-age-{}-"
COMPARE_LIMIT = 300  # GitHub names no more changed files than this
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
    held = sorted(labels & HOLDS)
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


def new_labels(labels: Iterable[str], *, repair: bool) -> list[str]:
    kept = {
        label
        for label in labels
        if not OWNER.match(label)
        and label not in STAGES
        and label not in (QUEUE_LABEL, "factory:approved")
        and not label.startswith("ralph-priority:")
    }
    stage = REPAIR_STAGE if repair else "factory:review"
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

        reason = self._protected(pull, head)
        if reason:
            return skipped(reason)
        holder = self.leases.holder(number)
        if holder:
            return skipped(f"{holder} holds it")
        branch = f"{BRANCH.format(number)}{head[:12]}"
        existing = self._replacement(number, branch)
        if existing and existing["head"]["ref"] != branch:
            return skipped(f"#{existing['number']} already replaces an earlier commit; close one")
        if existing and existing["state"] != "open":
            return skipped(f"#{existing['number']} already replaced this commit")
        tree = base = ""
        if not existing:
            pull, base, tree = self._trial_merge(pull)
            if not tree:
                return self._conflict(pull, dry_run)
            if tree == self._tree(base):
                return skipped("main already contains its change")
        opened, count = history(pull)
        count += 1
        if dry_run:
            text = f"PR #{number}: would become one commit on main (re-age {count})"
            return Outcome(number, WOULD, text, count=count)
        token = self.leases.acquire(number)
        if token is None:
            return skipped("a worker took it first")
        try:
            # Anything may have changed before the claim: decide again from now on.
            now = self.api(f"{self.root}/pulls/{number}")
            reason = self._protected(now, head)
            if reason:
                return skipped(reason)
            fresh = existing or self._open(now, branch, base, tree)
            if not label_names(fresh) & STAGES:  # a worker may already be on it
                self._label(fresh["number"], new_labels(label_names(now), repair=self._repair(now)))
            reason = self._protected(self.api(f"{self.root}/pulls/{number}"), head)
            if reason and existing:
                return skipped(f"{reason}; #{existing['number']} is open too, so close one")
            if reason:
                self._withdraw(fresh["number"], number, reason)
                return skipped(f"{reason}; closed its replacement #{fresh['number']}")
            self._close(number, fresh["number"])
        finally:
            try:
                self.leases.release(number, token)
            except (RuntimeError, OSError):
                pass  # the short lease lifetime frees it
        text = f"PR #{number}: re-aged as #{fresh['number']} (re-age {count})"
        if count > 1:
            text += f"; it keeps going stale since {opened[:10]}"
        return Outcome(number, RE_AGED, text, int(fresh["number"]), count)

    def _reviews(self, number: int) -> list[dict[str, Any]]:
        return _pages(self.api, f"{self.root}/pulls/{number}/reviews")

    def _protected(self, pull: Mapping[str, Any], head: str) -> str:
        """Why ``pull`` must stay as it is right now, or ""."""
        if pull["head"]["sha"] != head:
            return "it changed while it was being re-aged"
        reason = skip_reason(pull, self.repo)
        if not reason and review_state(self._reviews(pull["number"]), head)[0]:
            reason = "it is approved; merge it instead"
        return reason

    def _repair(self, pull: Mapping[str, Any]) -> bool:
        """A change request stands: a formal one, or the factory's own stage label."""
        wanted = review_state(self._reviews(pull["number"]), pull["head"]["sha"])[1]
        return bool(wanted) or REPAIR_STAGE in label_names(pull)

    def _tree(self, commit: str) -> str:
        return str(self.api(f"{self.root}/git/commits/{commit}")["tree"]["sha"])

    def _replacement(self, number: int, branch: str) -> dict[str, Any] | None:
        """The PR opened for this commit, else an open one for an earlier commit."""
        owner = self.repo.split("/", 1)[0]
        refs = self.api(f"{self.root}/git/matching-refs/heads/{BRANCH.format(number)}") or []
        names = {str(ref["ref"]).removeprefix("refs/heads/") for ref in refs} | {branch}
        rows: list[dict[str, Any]] = []
        for name in sorted(names, key=lambda name: name != branch):
            rows += self.api(f"{self.root}/pulls?head={owner}:{name}&state=all") or []
        mine = [row for row in rows if row["head"]["ref"] == branch]
        still_open = [row for row in rows if row["state"] == "open"]
        return next(iter([*(r for r in still_open if r in mine), *still_open, *mine]), None)

    def _trial_merge(self, pull: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """``(pull, main, tree)``; an empty tree means the two conflict.

        A busy main moves again before GitHub rebuilds the merge, so waiting for
        an exact match can fail for ever. The last merge GitHub built is also
        safe: the new commit goes on the same main that it was merged with, so
        nothing that landed later is reverted.
        """
        head = pull["head"]["sha"]
        last = ("", "")
        for wait in (*REBUILD_WAITS, None):
            if pull.get("mergeable") is False:
                return pull, "", ""
            merge = pull.get("merge_commit_sha")
            if pull.get("mergeable") and merge:
                base = self.api(f"{self.root}/git/ref/heads/{pull['base']['ref']}")["object"]["sha"]
                commit = self.api(f"{self.root}/git/commits/{merge}")
                parents = [parent["sha"] for parent in commit["parents"]]
                if parents == [base, head]:
                    return pull, base, commit["tree"]["sha"]
                if len(parents) == 2 and parents[1] == head:
                    last = (parents[0], commit["tree"]["sha"])
            if wait is None:
                break
            self.sleep(wait)
            pull = self.api(f"{self.root}/pulls/{pull['number']}")
            if pull["head"]["sha"] != head:
                raise HubError("a push landed while it was being read")
        if last[1]:
            # Main may have gained this exact change since that merge was built.
            return (pull, base, last[1]) if last[1] == self._tree(base) else (pull, *last)
        raise HubError("GitHub has not built a trial merge of this commit yet; try again")

    def _conflict(self, pull: Mapping[str, Any], dry_run: bool) -> Outcome:
        """Change no code; put the PR first in line for conflict repair."""
        number = pull["number"]
        compare = self.api(
            f"{self.root}/compare/{pull['head']['sha']}...{pull['base']['ref']}"
        )
        moved = {row["filename"] for row in compare.get("files") or []}
        own = [row["filename"] for row in _pages(self.api, f"{self.root}/pulls/{number}/files")]
        files = tuple(sorted(moved & set(own)))
        partial = len(moved) >= COMPARE_LIMIT
        names = ", ".join(files) or "GitHub does not name the files"
        if partial:
            names += "; there may be more, main changed too many files to list"
        text = f"PR #{number}: conflicts with main, so a worker must repair it first ({names})"
        if dry_run:
            return Outcome(number, CONFLICTS, text, files=files)
        # Only the priority changes, so a worker's labels cannot be overwritten.
        labels = label_names(pull)
        if FRONT not in labels:
            self.api(f"{self.root}/issues/{number}/labels", "POST", {"labels": [FRONT]})
        for old in sorted(labels - {FRONT}):
            if old.startswith("ralph-priority:"):
                self.api(f"{self.root}/issues/{number}/labels/{quote(old, safe='')}", "DELETE")
        marker = CONFLICT_MARKER.format(head=pull["head"]["sha"])
        listed = "\n".join(f"- `{name}`" for name in files) or "GitHub does not name them."
        if partial:
            listed += "\n\nMain changed too many files for GitHub to list, so there may be more."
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

    def _findings(self, pull: Mapping[str, Any]) -> str:
        """Every finding still open: formal, inline, the factory's own, and carried ones."""
        number = pull["number"]
        reviews = self._reviews(number)
        wanted = list(review_state(reviews, pull["head"]["sha"])[1])
        carried = ""
        if REPAIR_STAGE in label_names(pull):
            comments = _pages(self.api, f"{self.root}/issues/{number}/comments")
            verdict = factory_verdict(number, reviews, comments)
            wanted += [verdict] if verdict else []
            carried = earlier_findings(str(pull.get("body") or ""))
        text = findings_text(wanted, open_threads(self.api, self.repo, number))
        found = "\n\n".join(part for part in (text, carried) if part)
        if not found and REPAIR_STAGE in label_names(pull):
            found = f"Changes were requested on #{number}. Read its comments."
        return found

    def _open(
        self, pull: Mapping[str, Any], branch: str, base: str, tree: str
    ) -> dict[str, Any]:
        number = pull["number"]
        # Read everything the new body needs before the first write.
        body = build_body(pull, self._findings(pull))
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

    def _close(self, number: int, new: int) -> None:
        """Point the old PR at its replacement and close it. Safe to repeat."""
        text = f"Re-aged as #{new}: the same change, as one commit on main. This branch stays."
        self._comment(number, f"<!-- rotisserie-re-age-v1:to-{new} -->", text)
        self.api(f"{self.root}/pulls/{number}", "PATCH", {"state": "closed"})

    def _withdraw(self, new: int, number: int, reason: str) -> None:
        """The old PR moved on, so its fresh copy is out of date: close the copy."""
        text = f"Closed: #{number} stays open, because {reason}."
        self._comment(new, "<!-- rotisserie-re-age-v1:withdrawn -->", text)
        self.api(f"{self.root}/pulls/{new}", "PATCH", {"state": "closed"})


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
        if outcome.status == RE_AGED and outcome.count > 1:
            print(f"::warning title=Pull request went stale again::{outcome.text}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
