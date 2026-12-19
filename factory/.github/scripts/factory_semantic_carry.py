#!/usr/bin/env python3
"""Carry a factory semantic approval across a pure sync/rebase head by patch identity.

A sync that moves the head without changing the PR's own patch would
otherwise discard the approval and re-review a byte-identical patch. The
approval instead carries when the patch identity at both heads matches
(``factory_outside_approval.patch_identity``: ``git patch-id --stable`` plus
a whitespace-exact digest) and every safeguard holds. Any doubt fails
closed: no computed diff, no carry; an unreadable blob, an unclassifiable
path, or an old head that cannot be bound to this PR's history all void.

Safeguards (issue #520), defined operationally from diff paths:

- Execution context: a base-side change since the approved head branched
  voids the carry unless its path is provably inert documentation. Any
  code, config, script, workflow, dependency or otherwise unclassifiable
  path voids — the classifier defaults closed, not open.
- Conflict resolution: at a merge tip, every reviewed path's blob must be
  byte-identical to one parent's blob and every blob must be readable;
  matching neither, or any missing blob, is a new change. Conflict
  markers left in the patch also void.
- A later ``repair``/``reject`` verdict for the same PR vetoes the approval.
- Producer/approver separation is not re-decided here: callers still run
  the contributor to the current commit and cross-model gates, and CI still runs on
  the actual (new) head.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple
from urllib.parse import quote

import factory_outside_approval as outside
import factory_review_exclusion as exclusion
import factory_review_policy as policy
import factory_semantic_carry_rules as _rules

# The pure decision layer lives in factory_semantic_carry_rules (split out
# so this module may only shrink); re-exported for existing callers/tests.
CarryDecision = _rules.CarryDecision
HEAD_RE = _rules.HEAD_RE
MAX_RESOLUTION_PATHS = _rules.MAX_RESOLUTION_PATHS
Resolution = _rules.Resolution
VETO_VERDICTS = _rules.VETO_VERDICTS
changed_paths = _rules.changed_paths
decide = _rules.decide
has_conflict_markers = _rules.has_conflict_markers
is_execution_context_path = _rules.is_execution_context_path


Fetch = Callable[[str], object]
DiffFetch = Callable[[str], str | None]
PAGE_SIZE = 100
HISTORY_PAGE_CAP = 30
STAGE_LABELS = frozenset(
    {
        "factory:building",
        "factory:review",
        "factory:changes-requested",
        "factory:ci",
        "factory:ready",
        "factory:blocked",
        "factory:parked",
    }
)


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _safe(call: Callable[[str], Any], path: str) -> Any:
    try:
        return call(path)
    except Exception:  # noqa: BLE001 - a failed read carries nothing
        return None


class IncompleteHistory(ValueError):
    """A paged history could not be proven complete; nothing may be carried from it."""


def _strict_history_page(payload: object, path: str) -> list[dict[str, Any]]:
    """One provably well-formed history page, or :class:`IncompleteHistory`.

    A failed read, an empty body (``None`` / ``""``), an error object, a
    scalar, a non-object row, or an oversized page is an *unreadable* page,
    never a short one: silently treating it as the end of the history could
    hide a later veto and let an approval carry.
    """
    if not isinstance(payload, list):
        raise IncompleteHistory(f"unreadable history page {path}: not a list")
    if len(payload) > PAGE_SIZE:
        raise IncompleteHistory(f"unreadable history page {path}: more than {PAGE_SIZE} rows")
    if any(not isinstance(row, dict) for row in payload):
        raise IncompleteHistory(f"unreadable history page {path}: non-object row")
    return payload


def strict_comment_records(
    fetch: Fetch, pr: int, *, limit: int = HISTORY_PAGE_CAP
) -> list[dict[str, Any]]:
    """Every issue comment on the PR, proven complete, or :class:`IncompleteHistory`.

    Completeness is proven only by a short (``< PAGE_SIZE``) well-formed page
    -- the pagination marker -- or, after ``limit`` full pages, by a provably
    empty probe of the next page. The carry never acts on a history it cannot
    prove complete: a failed fetch, an empty body, a malformed first or middle
    page, a missing pagination marker (a full final page with no empty probe),
    a truncated final page, or history past the cap all raise instead of
    returning a partial list.
    """
    rows: list[dict[str, Any]] = []
    for page in range(1, limit + 1):
        path = f"issues/{pr}/comments?per_page={PAGE_SIZE}&page={page}"
        try:
            payload = fetch(path)
        except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
            raise IncompleteHistory(f"unreadable history page {path}: {exc}") from exc
        batch = _strict_history_page(payload, path)
        rows += batch
        if len(batch) < PAGE_SIZE:
            return rows
    probe = f"issues/{pr}/comments?per_page={PAGE_SIZE}&page={limit + 1}"
    try:
        payload = fetch(probe)
    except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
        raise IncompleteHistory(f"unreadable history page {probe}: {exc}") from exc
    if _strict_history_page(payload, probe):
        raise IncompleteHistory(
            f"history continues past the {limit}-page cap at issues/{pr}/comments"
        )
    return rows


def _parsed_markers(bodies: list[str]) -> list[tuple[int, dict[str, str]]]:
    parsed: list[tuple[int, dict[str, str]]] = []
    for index, body in enumerate(bodies):
        first_line = body.splitlines()[0] if body else ""
        marker = policy.parse_review_marker(first_line)
        if marker:
            parsed.append((index, marker))
    return parsed


def _diff_for(diff_fetch: DiffFetch, base_branch: str, head: str) -> str | None:
    diff = _safe(diff_fetch, f"compare/{base_branch}...{head}")
    return diff if isinstance(diff, str) and diff.strip() else None


def _base_side_paths(fetch: Fetch, base_branch: str, old_head: str) -> tuple[str, ...] | None:
    payload = _safe(fetch, f"compare/{old_head}...{base_branch}")
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        return None
    files = payload["files"]
    if len(files) >= exclusion.MAX_BASE_MERGE_FILES:
        return None
    paths: list[str] = []
    for raw in files:
        row = _obj(raw)
        for key in ("filename", "previous_filename"):
            value = row.get(key)
            if value:
                paths.append(str(value))
            elif key == "filename":
                return None
    return tuple(paths)


def _blob_token(fetch: Fetch, path: str, ref: str) -> str | None:
    payload = _safe(fetch, f"contents/{quote(path, safe='/')}?ref={ref}")
    sha = _obj(payload).get("sha")
    return str(sha) if isinstance(sha, str) and sha else None


def _resolutions(
    fetch: Fetch, new_head: str, reviewed: tuple[str, ...]
) -> tuple[Resolution, ...] | None:
    """Merge-tip resolutions for the reviewed paths; ``None`` fails closed."""
    if len(reviewed) > MAX_RESOLUTION_PATHS:
        return None
    commit = _obj(_safe(fetch, f"commits/{new_head}"))
    if str(commit.get("sha") or "") != new_head:
        return None
    parents = [str(_obj(raw).get("sha") or "") for raw in _rows(commit.get("parents"))]
    if not all(HEAD_RE.fullmatch(sha) for sha in parents):
        return None
    if len(parents) == 1:
        return ()
    if len(parents) != 2:
        return None
    resolved: list[Resolution] = []
    for path in reviewed:
        result = _blob_token(fetch, path, new_head)
        parent_tokens = (_blob_token(fetch, path, parents[0]), _blob_token(fetch, path, parents[1]))
        # Missing/deleted/unreadable on either side: unknown, never a match.
        if result is None or any(token is None for token in parent_tokens):
            return None
        resolved.append(Resolution(path, result, parent_tokens))
    return tuple(resolved)


def _shares_history(fetch: Fetch, old_head: str, head: str) -> bool:
    """Whether ``old_head`` is a real commit in this PR's history line.

    Bound by compare: the old head must resolve and share a merge base with
    the current head (``ahead`` for a merge sync, ``diverged`` for a rebase,
    ``identical`` when equal). ``behind`` (the current head is an ancestor
    of the old one), an unreadable compare, or no merge base — an unrelated
    40-hex name — never binds, so its marker carries nothing.
    """
    payload = _obj(_safe(fetch, f"compare/{old_head}...{head}"))
    merge_base = str(_obj(payload.get("merge_base_commit")).get("sha") or "")
    return (
        payload.get("status") in ("ahead", "identical", "diverged")
        and HEAD_RE.fullmatch(merge_base) is not None
    )


def carried_approvers(
    comments: Iterable[str],
    *,
    pr: int,
    head: str,
    base_branch: str,
    fetch: Fetch,
    diff_fetch: DiffFetch,
) -> set[str]:
    """Reviewers whose approval of an older head carries to ``head``.

    ``comments`` must be trusted bodies in posted order (callers pass
    ``policy.trusted_comment_bodies`` output, so a marker from any other
    actor is already invisible here); a later repair/reject verdict vetoes
    an earlier approval. Approvals on the current commit are skipped. An older head
    binds only when it shares history with ``head`` (``_shares_history``)
    and its patch identity matches the current patch exactly.
    """
    if not HEAD_RE.fullmatch(head) or not base_branch:
        return set()
    bodies = [str(body or "") for body in comments]
    parsed = [(i, m) for i, m in _parsed_markers(bodies) if int(m["pr"]) == pr]
    vetoes = [i for i, m in parsed if m["verdict"] in VETO_VERDICTS]
    current_diff = _diff_for(diff_fetch, base_branch, head)
    if current_diff is None:
        return set()
    reviewed = changed_paths(current_diff)
    if reviewed is None:
        return set()
    current_identity = outside.patch_identity(current_diff)
    base_paths_cache: dict[str, tuple[str, ...] | None] = {}
    history_cache: dict[str, bool] = {}
    carried: set[str] = set()
    for index, marker in reversed(parsed):
        if marker["verdict"] != "approve" or marker["head"] == head:
            continue
        if marker["reviewer"] in carried or any(veto > index for veto in vetoes):
            continue
        old_head = marker["head"]
        if old_head not in history_cache:
            history_cache[old_head] = _shares_history(fetch, old_head, head)
        if not history_cache[old_head]:
            continue
        old_diff = _diff_for(diff_fetch, base_branch, old_head)
        if old_diff is None or outside.patch_identity(old_diff) != current_identity:
            continue
        if old_head not in base_paths_cache:
            base_paths_cache[old_head] = _base_side_paths(fetch, base_branch, old_head)
        decision = decide(
            approved_diff=old_diff,
            current_diff=current_diff,
            base_side_paths=base_paths_cache[old_head],
            resolutions=_resolutions(fetch, head, reviewed),
        )
        if decision.carried:
            carried.add(marker["reviewer"])
    return carried


def _gh_api(repo: str, path: str, *extra: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["gh", "api", *extra, f"repos/{repo}/{path}"],
        input=input_text,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return proc.stdout


def _gh_fetch(repo: str) -> Fetch:
    return lambda path: json.loads(_gh_api(repo, path) or "null")


def _gh_diff_fetch(repo: str) -> DiffFetch:
    return lambda path: _gh_api(repo, path, "-H", "Accept: application/vnd.github.diff")


class Approval(NamedTuple):
    """One comment-history decision: who may approve, and the history behind it.

    ``strict_bodies`` is the trusted body list from the single strict read the
    carry performed, or ``None`` when no strict read proved complete (no carry
    was attempted, or the history was incomplete). A caller that derives a
    contributor exclusion for this decision must use this same list, never its
    own possibly lenient one: the grant and the exclusion are one decision.
    """

    approvers: set[str]
    strict_bodies: list[str] | None


def approval(comments: Iterable[str], *, pr: int, head: str, repo: str) -> Approval:
    """Current-commit approvers plus any carry, with the strict history used for both.

    ``comments`` must be trusted bodies. When an incomplete history makes a
    carry unprovable, the result is current-commit only and ``strict_bodies`` is
    ``None``: no carry is ever granted with an uncertain exclusion.
    """
    bodies = [str(body or "") for body in comments]
    exact = policy.current_head_approvers(bodies, pr=pr, head=head)
    if exact or not repo:
        return Approval(exact, None)
    parsed = [(i, m) for i, m in _parsed_markers(bodies) if int(m["pr"]) == pr]
    if not any(m["verdict"] == "approve" and m["head"] != head for _i, m in parsed):
        return Approval(exact, None)
    fetch = _gh_fetch(repo)
    pull = _obj(_safe(fetch, f"pulls/{pr}"))
    base_branch = str(_obj(pull.get("base")).get("ref") or "")
    if (
        pull.get("state") != "open"
        or pull.get("draft")
        or str(_obj(pull.get("head")).get("sha") or "") != head
        or not base_branch
    ):
        return Approval(exact, None)
    try:
        # Never carry from the caller's possibly lenient comment list: a
        # missing later veto would otherwise let an approval through.
        records = strict_comment_records(fetch, pr)
    except IncompleteHistory:
        return Approval(exact, None)
    trusted = policy.trusted_comment_bodies(records)
    carried = carried_approvers(
        trusted,
        pr=pr,
        head=head,
        base_branch=base_branch,
        fetch=fetch,
        diff_fetch=_gh_diff_fetch(repo),
    )
    return Approval(exact | carried, trusted)


def approvers(comments: Iterable[str], *, pr: int, head: str, repo: str) -> set[str]:
    """Current-commit semantic approvers, plus any carried across a pure sync head."""
    return approval(comments, pr=pr, head=head, repo=repo).approvers


def _put_labels(repo: str, pr: int, labels: list[str]) -> None:
    _gh_api(
        repo,
        f"issues/{pr}/labels",
        "--method",
        "PUT",
        "--input",
        "-",
        "--silent",
        input_text=json.dumps({"labels": labels}),
    )


def reconcile(
    repo: str,
    pr: int,
    *,
    fetch: Fetch | None = None,
    diff_fetch: DiffFetch | None = None,
    put_labels: Callable[[str, int, list[str]], None] | None = None,
) -> dict[str, object]:
    """Report carried approval eligibility without minting labels.

    Carry can inform the controller's review-eligibility read, but it never
    promotes a stage or projects ``factory:approved``: review of the current commit,
    issue acceptance, and mechanical gates must pass through the single
    authorization decision on the new head first.
    """
    read = fetch or _gh_fetch(repo)
    pull = _obj(_safe(read, f"pulls/{pr}"))
    head = str(_obj(pull.get("head")).get("sha") or "")
    labels = {
        str(row.get("name"))
        for row in _rows(pull.get("labels"))
        if isinstance(row, dict) and row.get("name")
    }
    base_branch = str(_obj(pull.get("base")).get("ref") or "")
    body = str(pull.get("body") or "")
    if (
        pull.get("state") != "open"
        or pull.get("draft")
        or not HEAD_RE.fullmatch(head)
        or not base_branch
        or "factory" not in labels
        or any(label.startswith("agent:") for label in labels)
        or outside.MANUAL_ONLY.search(re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S))
    ):
        return {"pr": pr, "minted": False, "reason": "pull request is not carry-eligible"}
    stages = labels & STAGE_LABELS
    if stages != {"factory:review"}:
        return {"pr": pr, "minted": False, "reason": f"stage is {sorted(stages) or 'unset'}"}
    try:
        records = strict_comment_records(read, pr)
    except IncompleteHistory:
        # Malformed/truncated pagination, a failed read, or history past the
        # read cap: completeness is unproven, so a later veto cannot be
        # ruled out and no approval carries.
        return {
            "pr": pr,
            "minted": False,
            "reason": "comment history is incomplete; a later veto cannot be ruled out",
        }
    bodies = policy.trusted_comment_bodies(records)
    carried = carried_approvers(
        bodies,
        pr=pr,
        head=head,
        base_branch=base_branch,
        fetch=read,
        diff_fetch=diff_fetch or _gh_diff_fetch(repo),
    )
    # The mint is visibility only, but never show an approval from a recorded
    # contributor: the controller's independence gate still decides merges.
    excluded = policy.recorded_pr_contributors(bodies, pr=pr)
    producer = policy.producer_worker_from_pr(
        branch=str(_obj(pull.get("head")).get("ref") or ""), body=body
    )
    if producer is not None:
        excluded.add(producer)
    carried -= excluded
    if not carried:
        return {"pr": pr, "minted": False, "reason": "no carried semantic approval"}
    return {
        "pr": pr,
        "minted": False,
        "carried": sorted(carried),
        "reason": "current-commit canonical authorization required",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("reconcile",))
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    print(json.dumps(reconcile(args.repo, args.pr), sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
