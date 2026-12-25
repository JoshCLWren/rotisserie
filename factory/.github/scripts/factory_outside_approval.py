#!/usr/bin/env python3
"""Recognize outside evidence and project ready labels.

Legacy outside merge evidence stays exact-head or identical-patch. The ready
sweep also honors canonical PR-level native approval; it never authorizes a
merge. The merge controller independently enforces its current-revision gates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from functools import cache
from typing import Any

import factory_approval
import factory_outside_verdict as verdicts
import factory_review_exclusion as exclusion
import factory_review_policy as policy
from factory_outside_promotion import native_promotion
from factory_strict_pagination import IncompleteHistory, strict_paged_records, strict_pr_commits

Fetch = Callable[[str], object]
Diff = Callable[[int], str]
ORIGIN = "outside-approval"
MODEL_VALUE = re.compile(r"(?m)^Model:[ \t]*(?P<value>\S.*?)[ \t]*$")
LEGACY_REPAIR = re.compile(r"-factory-review-v\d+:(?P<head>[0-9a-f]{40}):changes-required -->")
PATCH_ID = re.compile(r"(?m)^Patch-Id:[ \t]*(?P<value>[0-9a-f]{40})[ \t]*$")
PATCH_DIGEST = re.compile(r"(?m)^Patch-Digest:[ \t]*(?P<value>[0-9a-f]{64})[ \t]*$")
UNTRUSTED_REVIEWERS = frozenset({"coderabbitai", "coderabbitai[bot]"})
HELD = frozenset(
    {
        "factory:building",
        "factory:ready",
        "factory:blocked",
        "factory:parked",
        "ralph-status:blocked",
    }
)
MANUAL_ONLY = re.compile(r"(?m)^[ \t]*(<!-- factory-execution:manual-only -->|manual-only)[ \t]*$")


@dataclass(frozen=True)
class Approval:
    approved: bool
    reason: str
    head: str = ""
    model: str = ""
    url: str = ""
    login: str = ""
    carried_patch_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def patch_identity(diff: str) -> tuple[str, str] | None:
    """The identity of a PR's own patch: ``git patch-id --stable`` plus a whitespace-exact digest.

    The patch-id ignores line numbers, context and whitespace, so it survives a rebase.
    The digest covers every added and removed line byte for byte (and the file headers),
    so an indentation-only edit, which patch-id cannot see, still changes the identity.
    ``None`` when either cannot be computed: the caller then carries nothing.
    """
    if not diff.strip():
        return None
    try:
        proc = subprocess.run(
            ["git", "patch-id", "--stable"], input=diff, text=True, capture_output=True, check=True
        )
    except OSError, subprocess.CalledProcessError:
        return None
    fields = proc.stdout.split()
    if not fields or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
        return None
    changed = "\n".join(
        line
        for line in diff.split("\n")
        if line and line[0] != " " and not line.startswith(("@@", "index "))
    )
    return fields[0], hashlib.sha256(changed.encode()).hexdigest()


def patch_lines(identity: tuple[str, str]) -> str:
    """The two body lines that bind an approval to a patch."""
    return f"Patch-Id: {identity[0]}\nPatch-Digest: {identity[1]}"


def patch_of(body: str) -> tuple[str, str] | None:
    unfenced = "\n".join(line for line, fenced in verdicts.lines(body) if not fenced)
    ids, digests = PATCH_ID.findall(unfenced), PATCH_DIGEST.findall(unfenced)
    return (ids[-1], digests[-1]) if ids and digests else None


def _rows(value: object) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def approver_model(body: str) -> str:
    unfenced = "\n".join(line for line, fenced in verdicts.lines(body) if not fenced)
    found = MODEL_VALUE.findall(unfenced)
    return found[-1] if found else ""


def model_ids(value: str) -> list[str]:
    """The model ids a ``Model:`` value names: the whole value, its parts, and any (id)."""
    ids = [*re.findall(r"\(([^()\s]+)\)", value), *value.split()]
    return [value, *(token for token in ids if re.search(r"[a-z].*[-/]|[-/].*[a-z]", token, re.I))]


def tool_identity(value: str) -> str:
    """A tool name from ``<tool> (model unavailable)`` or a bare name, as one lowercase token.

    Owner decision 2026-11-25: a value that names no model id is that tool's identity.
    """
    name = re.sub(r"\(\s*model\s+(?:id(?:entifier)?\s+)?unavailable\s*\)", "", value, flags=re.I)
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def same_model(approver: str, author: str) -> bool:
    if tool_identity(approver) and tool_identity(approver) == tool_identity(author):
        return True
    return any(
        policy.same_actual_model(mine, theirs)
        for mine in model_ids(approver)
        for theirs in model_ids(author)
    )


def substantive(value: str) -> bool:
    return any(
        any(char.isdigit() for char in policy.canonical_model_identity(token))
        for token in model_ids(value)
    )


def latest_approval(
    reviews: Iterable[Mapping[str, Any]],
    comments: Iterable[Mapping[str, Any]],
    *,
    head: str,
    owner: str,
    carry: tuple[str, str] | None = None,
) -> Mapping[str, Any] | None:
    """The newest owner approval on ``head``, or (with ``carry``) on any head of the same patch."""
    rows: list[tuple[str, Mapping[str, Any]]] = []
    for review in reviews:
        if not verdicts.owner_authored(review, owner):
            continue
        if carry is None and review.get("commit_id") != head:
            continue
        if carry is not None and patch_of(str(review.get("body") or "")) != carry:
            continue
        body = str(review.get("body") or "")
        formal = str(review.get("state") or "").upper() == "APPROVED" and approver_model(body)
        if formal or verdicts.verdict_of(body) == "approve":
            rows.append((str(review.get("submitted_at") or ""), review))
    for comment in comments:
        body = str(comment.get("body") or "")
        if (
            verdicts.owner_authored(comment, owner)
            and (patch_of(body) == carry if carry is not None else verdicts.names_head(body, head))
            and verdicts.verdict_of(body) == "approve"
        ):
            rows.append((str(comment.get("created_at") or ""), comment))
    rows = [
        (at, row)
        for at, row in rows
        if f"{policy.MARKER_PREFIX}-factory-" not in str(row.get("body") or "")
    ]
    return max(rows, key=lambda pair: pair[0])[1] if rows else None


def _stamp(row: Mapping[str, Any]) -> str:
    return str(row.get("submitted_at") or row.get("created_at") or "")


def carried_approval(
    reviews: list[dict[str, Any]],
    comments: list[Mapping[str, Any]],
    *,
    owner: str,
    current: tuple[str, str],
) -> Mapping[str, Any] | None:
    """An owner approval of this same patch on an earlier head, unless a later change request exists."""
    found = latest_approval(reviews, comments, head="", owner=owner, carry=current)
    if found is None:
        return None
    approved_at = _stamp(found)
    for review in reviews:
        login = str((review.get("user") or {}).get("login") or "")
        body = str(review.get("body") or "")
        if login in UNTRUSTED_REVIEWERS or _stamp(review) <= approved_at:
            continue
        if str(review.get("state") or "").upper() == "CHANGES_REQUESTED" or (
            verdicts.owner_authored(review, owner)
            and verdicts.verdict_of(body) == "changes-requested"
        ):
            return None
    for comment in comments:
        body = str(comment.get("body") or "")
        if (
            _stamp(comment) > approved_at
            and verdicts.owner_authored(comment, owner)
            and f"{policy.MARKER_PREFIX}-factory-" not in body
            and verdicts.verdict_of(body) == "changes-requested"
        ):
            return None
    return found


def change_request(
    reviews: Iterable[Mapping[str, Any]],
    comments: Iterable[Mapping[str, Any]],
    *,
    head: str,
    owner: str,
    pr: int | None = None,
) -> str:
    """Why a change request stands on head, or across this PR when head is empty."""
    comments = list(comments)
    target = "this head" if head else "this PR"
    for review in reviews:
        login = str((review.get("user") or {}).get("login") or "")
        if (head and review.get("commit_id") != head) or login in UNTRUSTED_REVIEWERS:
            continue
        # The PR-level native reader has already considered authoritative
        # review states; do not promote an unrelated outsider to a PR veto.
        if not head and not (
            verdicts.owner_authored(review, owner)
            or review.get("author_association") in policy.TRUSTED_COMMENT_ASSOCIATIONS
        ):
            continue
        if str(review.get("state") or "").upper() == "CHANGES_REQUESTED":
            return f"{login} requested changes on {target}"
        if (
            verdicts.owner_authored(review, owner)
            and verdicts.verdict_of(str(review.get("body") or "")) == "changes-requested"
        ):
            return f"an outside agent's review requested changes on {target}"
    for comment in comments:
        body = str(comment.get("body") or "")
        if (
            verdicts.owner_authored(comment, owner)
            and (verdicts.names_head(body, head) if head else verdicts.SHA.search(body))
            and f"{policy.MARKER_PREFIX}-factory-" not in body
            and verdicts.verdict_of(body) == "changes-requested"
        ):
            return f"an outside agent's summary requested changes on {target}"
    for body in policy.controller_comment_bodies(comments):
        for line in body.splitlines():
            marker = policy.REVIEW_MARKER_RE.match(line.strip())
            if (
                marker
                and (marker["head"] == head if head else marker["pr"] == str(pr))
                and marker["verdict"] in ({"repair"} if head else {"repair", "reject"})
            ):
                return f"a factory reviewer requested repair on {target}"
            legacy = LEGACY_REPAIR.search(line)
            if legacy and (not head or legacy["head"] == head):
                return f"a factory reviewer requested changes on {target}"
    return ""


def commit_models(commits: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        match["value"]
        for commit in commits
        for match in MODEL_VALUE.finditer(str((commit.get("commit") or {}).get("message") or ""))
    ]


def evaluate(
    fetch: Fetch, pr: int, *, owner: str, diff: Diff | None = None, repo: str = ""
) -> Approval:
    """Read outside review evidence for this target.

    ``diff`` reads the PR's own diff; without it no approval carries across a
    head change. An omitted target repository never opts into the alternate.
    """
    pull = fetch(f"pulls/{pr}")
    pull = pull if isinstance(pull, dict) else {}
    head = str((pull.get("head") or {}).get("sha") or "")
    if pull.get("state") != "open" or pull.get("draft") or not head:
        return Approval(False, "the PR is not an open, ready pull request", head)
    try:
        return _evaluate_history(fetch, pr, pull, head=head, owner=owner, diff=diff, repo=repo)
    except IncompleteHistory as exc:
        return Approval(False, f"outside approval history incomplete: {exc}", head)


def _evaluate_history(
    fetch: Fetch, pr: int, pull: dict[str, Any], *,
    head: str, owner: str, diff: Diff | None, repo: str,
) -> Approval:
    reviews = strict_paged_records(fetch, f"pulls/{pr}/reviews")
    comments = strict_paged_records(fetch, f"issues/{pr}/comments")
    # Formal lane: designated reviewer's APPROVED on exact head stands alone
    # (no Model: line, no patch carry); account independence + model check if named.
    formal = factory_approval.formal_approval(
        reviews, head=head,
        author_login=str((pull.get("user") or {}).get("login") or "") or None,
        repo=repo,
    )
    if formal is not None:
        login = str((formal.get("user") or {}).get("login") or "")
        url = str(formal.get("html_url") or "")
        fmodel = approver_model(str(formal.get("body") or ""))
        blocked = change_request(reviews, comments, head=head, owner=owner)
        if blocked:
            return Approval(False, blocked, head, fmodel, url, login)
        if fmodel and any(same_model(fmodel, a) for a in commit_models(strict_pr_commits(fetch, pr, head=head, pull=pull))):
            return Approval(False, f"{fmodel} authored this PR", head, fmodel, url, login)
        return Approval(True, "formal reviewer approval at the current head", head, fmodel, url, login)
    found = latest_approval(reviews, comments, head=head, owner=owner)
    carried = ""
    if found is None and diff is not None:
        try:
            current = patch_identity(diff(pr))
        except RuntimeError, OSError, ValueError, subprocess.CalledProcessError:
            current = None
        if current is not None:
            found = carried_approval(reviews, comments, owner=owner, current=current)
            carried = current[0]
    if found is None:
        return Approval(False, "no outside approval on the current head", head)
    body = str(found.get("body") or "")
    model = approver_model(body)
    url = str(found.get("html_url") or "")
    login = str((found.get("user") or {}).get("login") or "")
    if not model or not (substantive(model) or tool_identity(model)):
        return Approval(False, "the approval names no model id", head, model, url, login)
    blocked = change_request(reviews, comments, head=head, owner=owner)
    if blocked:
        return Approval(False, blocked, head, model, url, login)
    authors = commit_models(strict_pr_commits(fetch, pr, head=head, pull=pull))
    recorded = exclusion.resolve(
        fetch,
        pr=pr,
        head=head,
        base_branch=str((pull.get("base") or {}).get("ref") or ""),
        comments=policy.controller_comment_bodies(comments),
    )
    for author in [*authors, *recorded.excluded]:
        if same_model(model, author):
            return Approval(False, f"{model} authored this PR ({author})", head, model, url, login)
    if carried:
        reason = f"outside approval carried across a head change: patch-id {carried} is unchanged"
        return Approval(True, reason, head, model, url, login, carried)
    return Approval(True, "outside approval at the current head", head, model, url, login)


def record(repo: str, pr: int, approval: Approval) -> bool:
    """The merge authorization event in the factory store, where one is configured."""
    try:
        import factory_turso_core as core

        if not core.enabled():
            return False
        detail = {**approval.to_dict(), "event_id": f"outside-approval:{pr}:{approval.head}"}
        core.store().batch(
            [
                core.event_insert(
                    repo, ORIGIN, "merge_authorized", detail, subject_type="pr", subject_number=pr
                )
            ]
        )
        return True
    except Exception as exc:  # noqa: BLE001 - the GitHub facts stay the gate
        print(f"outside approval: store event not recorded: {exc}", file=sys.stderr)
        return False


def authorization(
    repo: str, pr: int, *, head: str, fetch: Fetch | None = None, store: bool = True
) -> dict[str, object] | None:
    """The outside approval that authorizes merging ``head``, recorded in the store."""
    try:
        approval = evaluate(
            fetch or _fetch(repo), pr, owner=repo.split("/", 1)[0], diff=_diff(repo), repo=repo
        )
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"outside approval for #{pr} unreadable: {exc}", file=sys.stderr)
        return None
    if not approval.approved or approval.head != head:
        return None
    if (
        store
        and not record(repo, pr, approval)
        and os.environ.get("FACTORY_STATE_REQUIRED") == "true"
    ):
        return None
    return approval.to_dict()


def _fetch(repo: str) -> Fetch:
    def read(path: str) -> object:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/{path}"], text=True, capture_output=True, check=True
        )
        return json.loads(proc.stdout or "null")

    return read


def _diff(repo: str) -> Diff:
    def read(pr: int) -> str:
        proc = subprocess.run(
            ["gh", "api", "-H", "Accept: application/vnd.github.diff", f"repos/{repo}/pulls/{pr}"],
            text=True,
            capture_output=True,
            check=True,
        )
        return proc.stdout

    return read


def promote(repo: str, pr: int, fetch: Fetch | None = None) -> dict[str, object]:
    """Move an outside-approved factory PR in review to ``factory:ready``."""
    read = cache(fetch or _fetch(repo))
    pull = read(f"issues/{pr}")
    labels = {
        str(label.get("name"))
        for label in _rows((pull or {}).get("labels") if isinstance(pull, dict) else [])
    }
    if "factory" not in labels or labels & HELD:
        return {"pr": pr, "promoted": False, "reason": "not a factory PR waiting for review"}
    body = str(pull.get("body") or "") if isinstance(pull, dict) else ""
    if MANUAL_ONLY.search(re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S)):
        return {"pr": pr, "promoted": False, "reason": "the PR is manual-only"}
    approval = native_promotion(repo, pr, read, later_veto=change_request)
    if approval is None:
        approval = evaluate(
            read, pr, owner=repo.split("/", 1)[0], diff=_diff(repo), repo=repo
        ).to_dict()
    if not approval["approved"]:
        return {"pr": pr, "promoted": False, **approval}
    stages = {"factory:review", "factory:changes-requested", "factory:ci"}
    owners = {label for label in labels if re.fullmatch(r"factory:(\d+|local|unowned)", label)}
    keep = sorted(labels - stages - owners - {"factory:available", "factory:approved"})
    next_labels = [*keep, *(sorted(owners) or ["factory:unowned"])[:1], "factory:ready"]
    result = subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "PUT",
            f"repos/{repo}/issues/{pr}/labels",
            "--input",
            "-",
            "--silent",
        ],
        input=json.dumps({"labels": next_labels}),
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return {
            "pr": pr,
            "promoted": False,
            "error": True,
            "reason": f"label update failed: {result.stderr.strip() or 'gh api error'}",
        }
    return {"pr": pr, "promoted": True, **approval}


def sweep(repo: str, fetch: Fetch | None = None) -> dict[str, object]:
    """Drain sweep: promote open factory PRs an approval now covers (bounded, oldest first)."""
    read = fetch or _fetch(repo)
    rows = strict_paged_records(read, "pulls?state=open&sort=created&direction=asc")
    promoted: list[int] = []
    for row in rows[:100]:
        labels = {str(l.get("name")) for l in _rows(row.get("labels")) if isinstance(l, dict)}
        if "factory" in labels and promote(repo, int(row.get("number") or 0), fetch=read).get("promoted"):
            promoted.append(int(row["number"]))
    return {"promoted": promoted, "scanned": min(len(rows), 100)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("promote", "check", "sweep"))
    parser.add_argument("--pr", type=int, default=0)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    if args.command == "sweep":
        result = sweep(args.repo)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.pr <= 0:
        parser.error("--pr is required for promote/check")
    if args.command == "promote":
        result = promote(args.repo, args.pr)
    else:
        result = evaluate(
            _fetch(args.repo), args.pr, owner=args.repo.split("/", 1)[0], diff=_diff(args.repo)
        ).to_dict()
    print(json.dumps(result, sort_keys=True))
    return int(result.get("error") is True)


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
