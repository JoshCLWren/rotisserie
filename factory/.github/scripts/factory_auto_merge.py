#!/usr/bin/env python3
"""Approved pull request -> auto-merge on. Run after any approval, review or repair.

Owner decision, 2026-12-29: one approval from the owner's account or the formal
reviewer, never from the model that wrote the last commit, then GitHub merges as
soon as the required CI check is green. Later pushes and change requests take
nothing back, and nothing is reviewed again. Unknown authorship never blocks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import Any

DEFAULT_REVIEWER = "RotisserieOven"
VERDICT = re.compile(r"(?i)verdict:\s*(approve|changes-requested)")
MODEL = re.compile(r"(?mi)^[ \t]*Model:[ \t]*(.+?)[ \t]*$")
Run = Callable[..., str]


def run(args: list[str], *, token: str = "") -> str:
    env = {**os.environ, "GH_TOKEN": token} if token else None
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, env=env, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("gh timed out") from exc
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[-400:])
    return done.stdout


def pages(gh: Run, path: str) -> list[dict[str, Any]]:
    found = json.loads(gh(["api", "--paginate", "--slurp", f"{path}?per_page=100"]))
    return [row for page in found for row in page]


def model_of(text: str) -> str:
    """``Claude Sonnet 5.6``, ``x (claude-sonnet-5-6)`` and ``a/claude-sonnet-5-6`` match."""
    found = MODEL.findall(text)
    if not found:
        return ""
    value = found[-1].lower()
    inner = re.search(r"\(([^()]*[0-9-][^()]*)\)", value)
    name = (inner[1] if inner else value.split("(")[0]).strip().rsplit("/", 1)[-1]
    return re.sub(r"[^a-z0-9]", "", name)


def login(row: Mapping[str, Any]) -> str:
    return str((row.get("user") or {}).get("login") or "").lower()


def verdict_approves(row: Mapping[str, Any]) -> bool:
    lines = [line.strip() for line in str(row.get("body") or "").splitlines() if line.strip()]
    found = VERDICT.fullmatch(lines[-1]) if lines else None
    return bool(found) and found[1].lower() == "approve"


def writer_of(row: Mapping[str, Any], commits: list[dict[str, Any]]) -> str:
    """Model that wrote the commit this approval looked at, not whatever came later."""
    seen = str(row.get("commit_id") or "")
    at = str(row.get("submitted_at") or row.get("created_at") or "")
    reviewed = [c for c in commits if c["sha"] == seen] or [
        c for c in commits if not at or c["commit"]["committer"]["date"] <= at
    ]
    return model_of(reviewed[-1]["commit"]["message"]) if reviewed else ""


def approval(
    rows: list[dict[str, Any]], commits: list[dict[str, Any]], *, owner: str, reviewer: str
) -> str | None:
    """``"native"``, ``"verdict"`` or None. The repository may be public: two accounts count."""
    trusted = {owner.lower(), reviewer.lower()}
    kinds = set()
    for row in rows:
        native = row.get("state") == "APPROVED"
        if login(row) not in trusted or not (native or verdict_approves(row)):
            continue
        by = model_of(str(row.get("body") or ""))
        if by and by == writer_of(row, commits):
            continue
        kinds.add("native" if native else "verdict")
    return "native" if "native" in kinds else "verdict" if kinds else None


def arm(repo: str, number: int, *, gh: Run, env: Mapping[str, str]) -> str:
    pull = json.loads(gh(["api", f"repos/{repo}/pulls/{number}"]))
    if pull.get("state") != "open" or pull.get("draft"):
        return "not open and ready"
    head = pull["head"]["sha"]
    fork = (pull["head"].get("repo") or {}).get("full_name") != repo
    reviewer = env.get("FACTORY_FORMAL_REVIEWER") or DEFAULT_REVIEWER
    rows = pages(gh, f"repos/{repo}/pulls/{number}/reviews")
    if fork:
        # Outsiders control these commits: only a real approval of exactly this one counts.
        rows = [r for r in rows if r.get("state") == "APPROVED" and r.get("commit_id") == head]
    else:
        rows += pages(gh, f"repos/{repo}/issues/{number}/comments")
    commits = pages(gh, f"repos/{repo}/pulls/{number}/commits")
    kind = approval(rows, commits, owner=repo.split("/")[0], reviewer=reviewer)
    if kind is None:
        return "not approved"
    if kind == "verdict":
        post_native(repo, number, login(pull), reviewer, gh=gh, env=env)
    if pull.get("auto_merge"):
        return "already armed"
    # A person's token, so the merge to main still starts the deploy workflows.
    token = env.get("PR_REBASE_TOKEN") or env.get("FACTORY_OWNER_REVIEWER_TOKEN") or ""
    if not token:
        print("::warning::no person token: this merge will not start deploy workflows")
    merge = ["pr", "merge", str(number), "--repo", repo, "--auto", "--squash"]
    gh(merge + (["--match-head-commit", head] if fork else []), token=token)
    return "armed"


def post_native(
    repo: str, number: int, author: str, reviewer: str, *, gh: Run, env: Mapping[str, str]
) -> None:
    """Turn a verdict into a GitHub approval. Best effort: the merge does not need it."""
    own = author == reviewer.lower()
    token = env.get("FACTORY_OWNER_REVIEWER_TOKEN" if own else "FACTORY_REVIEWER_TOKEN")
    if not token:
        return
    try:
        gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{repo}/pulls/{number}/reviews",
                "-f",
                "event=APPROVE",
                "-f",
                "body=Approved: an approving verdict is on this pull request.",
            ],
            token=token,
        )
    except RuntimeError as exc:
        print(f"#{number}: native approval not posted: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=False)
    parser.add_argument("--pr", type=int, help="one pull request; default is every open one")
    args = parser.parse_args(argv)
    numbers = (
        [args.pr] if args.pr else [p["number"] for p in pages(run, f"repos/{args.repo}/pulls")]
    )
    failed = 0
    for number in numbers:
        try:
            print(f"#{number}: {arm(args.repo, number, gh=run, env=os.environ)}")
        except RuntimeError as exc:
            failed += 1
            print(f"#{number}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
