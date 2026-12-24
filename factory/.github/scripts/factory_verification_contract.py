"""Declarative verification checks evaluated by trusted Entry, never model output.

The authoritative issue names the exact acceptance criteria and a bounded JSON
check contract. Only literal source checks and exact-main trusted Actions jobs
are executable. Authenticated deployment/interactive QA is an explicit blocker
until a trusted environment adapter is available.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from typing import Any

import factory_review_exclusion as exclusion
import factory_review_policy as policy
from factory_strict_pagination import IncompleteHistory, PAGE_SIZE, strict_paged_records
from factory_verification_evidence import (
    Observation, PriorDelivery, VerificationContext, verification_criteria,
)

SECTION = re.compile(
    r"(?im)^#{1,6}[ \t]+Verification checks[ \t]*$([\s\S]*?)(?=^#{1,6}[ \t]+|\Z)"
)
PATH = re.compile(r"[A-Za-z0-9_. /-]{1,200}")
WORKFLOW = re.compile(r"[A-Za-z0-9_.-]{1,100}\.ya?ml")
SHA = re.compile(r"[a-f0-9]{40}")


class ContractError(ValueError):
    """No complete executable verification contract exists."""


def digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _path(value: object) -> bool:
    return (
        isinstance(value, str) and bool(PATH.fullmatch(value))
        and not value.startswith(("/", "-")) and all(
            part not in ("", ".", "..") for part in value.split("/")
        )
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ContractError("duplicate verification contract field")
        found[key] = value
    return found


def plan(body: str) -> dict[str, Any]:
    """Read exactly one bounded, explicit JSON plan covering the entire rubric."""
    sections = SECTION.findall(body)
    if len(sections) != 1:
        raise ContractError("missing or ambiguous Verification checks section")
    raw = sections[0].strip()
    if raw.startswith("```json\n") and raw.endswith("\n```"):
        raw = raw[8:-4].strip()
    if len(raw) > 16000:
        raise ContractError("verification contract too large")
    try:
        found = json.loads(raw, object_pairs_hook=_unique_object)
        rubric = verification_criteria(body)
    except ValueError as exc:
        raise ContractError("invalid verification JSON or acceptance criteria") from exc
    if not isinstance(found, dict) or set(found) - {"checks", "prior_pr"}:
        raise ContractError("invalid verification contract fields")
    prior = found.get("prior_pr")
    if prior is not None and (type(prior) is not int or prior <= 0):
        raise ContractError("invalid earlier merged PR")
    checks = found.get("checks")
    if not isinstance(checks, list) or not 1 <= len(checks) <= 30:
        raise ContractError("one to thirty explicit checks required")
    ids = {f"A{i}" for i in range(1, len(rubric) + 1)}
    covered: set[str] = set()
    literals: dict[tuple[str, tuple[str, ...]], str] = {}
    for item in checks:
        if (not isinstance(item, dict) or not isinstance(item.get("criterion"), str)
                or item["criterion"] not in ids or not isinstance(item.get("kind"), str)):
            raise ContractError("unknown acceptance criterion")
        criterion, kind = item["criterion"], item.get("kind")
        covered.add(criterion)
        if kind in {"contains", "absent"}:
            if set(item) != {"criterion", "kind", "paths", "text"}:
                raise ContractError("invalid literal check fields")
            paths, needle = item["paths"], item["text"]
            if (not isinstance(paths, list) or not 1 <= len(paths) <= 20
                    or not all(_path(p) for p in paths) or not isinstance(needle, str)
                    or not 1 <= len(needle) <= 500 or any(c in needle for c in "\r\n\0")):
                raise ContractError("invalid literal path or search text")
            key = (needle, tuple(sorted(set(paths))))
            if key in literals and literals[key] != kind:
                raise ContractError("conflicting literal checks")
            literals[key] = kind
        elif kind == "ci":
            if (set(item) != {"criterion", "kind", "workflow", "job"}
                    or not isinstance(item["workflow"], str)
                    or not WORKFLOW.fullmatch(item["workflow"])
                    or not isinstance(item["job"], str) or not 1 <= len(item["job"]) <= 200):
                raise ContractError("invalid exact-main CI check")
        elif kind == "authenticated-qa":
            if set(item) != {"criterion", "kind"}:
                raise ContractError("invalid authenticated QA check")
        else:
            raise ContractError("unsupported check kind; arbitrary commands are not allowed")
        if rubric[int(criterion[1:]) - 1].verify_after_merge and kind != "authenticated-qa":
            raise ContractError("deployed criterion requires authenticated QA")
    if covered != ids:
        raise ContractError("not every acceptance criterion has a check")
    return found


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--literal-pathspecs", *args], capture_output=True, text=True,
        timeout=60, check=False,
    )


def literal_check(item: dict[str, Any], head: str) -> tuple[str, str, str]:
    """Inspect committed blobs at the exact revision; never execute issue text."""
    paths = item["paths"]
    for path in paths:
        listing = _git("ls-tree", "-r", "--name-only", head, "--", path)
        if listing.returncode or not listing.stdout.strip():
            return "unavailable", "checkout", "declared source path unreadable or missing"
    found = _git("grep", "-F", "-q", "-e", item["text"], head, "--", *paths)
    if found.returncode not in (0, 1):
        return "unavailable", "checkout", "git grep failed"
    matches = found.returncode == 0
    passed = matches == (item["kind"] == "contains")
    return ("pass" if passed else "fail"), "checkout", (
        f"git grep {item['kind']} on {head}: {'match' if matches else 'no match'}; "
        f"literal SHA256 {digest(item['text'])}; paths: " + ", ".join(paths)
    )


def _positive_id(value: object) -> bool:
    return type(value) is int and value > 0


def _complete_inventory(result: Any, field: str) -> list[Mapping[str, Any]] | None:
    """An absent, partial or malformed page cannot establish the latest evidence."""
    if not isinstance(result, Mapping):
        return None
    total, rows = result.get("total_count"), result.get(field)
    if (type(total) is not int or not isinstance(rows, list)
            or not 0 <= total <= 100 or len(rows) != total):
        return None
    if any(not isinstance(row, Mapping) or not _positive_id(row.get("id")) for row in rows):
        return None
    if len({row["id"] for row in rows}) != total:
        return None
    return rows


def ci_check(api: Any, repo: str, item: dict[str, Any], head: str) -> tuple[str, str, str]:
    """Only the actual named job in the latest same-repository main push attempt counts."""
    workflow = item["workflow"]
    result = api(
        f"actions/workflows/{workflow}/runs?head_sha={head}&branch=main&event=push&per_page=100"
    )
    runs = _complete_inventory(result, "workflow_runs")
    if runs is None or any(
        row.get("head_sha") != head or row.get("head_branch") != "main"
        or row.get("event") != "push" or row.get("path") != f".github/workflows/{workflow}"
        or not isinstance(row.get("head_repository"), Mapping)
        or row["head_repository"].get("full_name") != repo
        or not _positive_id(row.get("run_attempt"))
        or not isinstance(row.get("status"), str)
        for row in (runs or [])
    ):
        return "unavailable", "ci", "workflow runs unreadable or not bound to exact main"
    if not runs:
        return "unavailable", "ci", "no exact-main workflow run"
    run = max(runs, key=lambda row: row["id"])
    if run.get("status") != "completed":
        return "unavailable", "ci", "exact-main workflow is not finished"
    jobs = _complete_inventory(api(f"actions/runs/{run['id']}/jobs?per_page=100"), "jobs")
    if jobs is None or any(
        not _positive_id(job.get("run_id")) or not _positive_id(job.get("run_attempt"))
        or job.get("run_id") != run["id"] or job.get("run_attempt") != run["run_attempt"]
        or job.get("head_sha") != head or not isinstance(job.get("name"), str)
        or not isinstance(job.get("status"), str)
        for job in (jobs or [])
    ):
        return "unavailable", "ci", "workflow jobs unreadable or not bound to exact attempt"
    matching = [job for job in jobs if job["name"] == item["job"]]
    if len(matching) != 1 or matching[0].get("status") != "completed":
        return "unavailable", "ci", "missing, unfinished or conflicting exact job"
    job = matching[0]
    conclusion = job.get("conclusion")
    status = "pass" if conclusion == "success" else "fail" if conclusion == "failure" else "unavailable"
    return status, "ci", (
        f"Actions run {run['id']} job {job['id']} (attempt {run['run_attempt']}, "
        f"{item['job']}): {conclusion}"
    )


def _authorized_head(api: Any, row: dict[str, Any], pr: int, head: str) -> bool:
    """Replay trusted, pre-merge exact-head review evidence, never today's PR labels."""
    when = row.get("merged_at")
    stamp = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
    if not isinstance(when, str) or not stamp.fullmatch(when):
        return False
    # The short terminal page alone cannot prove completeness when a later
    # repair has been silently omitted. Bind it to the PR's comment count.
    # Preserve the existing ten-page verification limit (a full tenth page
    # used to be an explicit hold, not proof of the end of history).
    count = row.get("comments")
    if type(count) is not int or not 0 <= count < 10 * PAGE_SIZE:
        raise ContractError("prior review history count missing or exceeds verification limit")
    try:
        history = strict_paged_records(api, f"issues/{pr}/comments", limit=10)
    except IncompleteHistory as exc:
        raise ContractError(f"prior review history unavailable: {exc}") from exc
    if len(history) != count:
        raise ContractError(f"prior review history count mismatch: expected {count}, read {len(history)}")
    rows = []
    seen: set[int] = set()
    for comment in history:
        ident = comment.get("id")
        if not _positive_id(ident) or ident in seen or not isinstance(comment.get("body"), str):
            raise ContractError("invalid or duplicate prior review record")
        seen.add(ident)
        if not policy.trusted_comment_bodies([comment]):
            continue
        created, updated = comment.get("created_at"), comment.get("updated_at")
        if not all(isinstance(v, str) and stamp.fullmatch(v) for v in (created, updated)):
            raise ContractError("prior review timestamp unavailable")
        if created > when:
            continue
        if not created <= updated <= when:
            raise ContractError("pre-merge review history was edited or is inconsistent")
        rows.append(comment)
    trusted, models = policy.trusted_comment_bodies(rows), policy.controller_comment_bodies(rows)
    # Review order matters. A newer exact-head repair/terminal verdict invalidates
    # earlier approvals. Do not treat a later edit as historical authorization.
    approvers = set()
    producers = set()
    reset = 0
    for index, comment in enumerate(rows, start=1):
        bodies = policy.controller_comment_bodies([comment])
        body = bodies[0].strip() if bodies else ""
        marker = policy.parse_review_marker(body.splitlines()[0]) if body else None
        if marker and int(marker["pr"]) == pr and marker["head"] == head:
            if marker["producer"] != "unknown":
                producers.add(marker["producer"])
            if marker["verdict"] == "approve":
                if marker["producer"] != "unknown":
                    approvers.add(marker["reviewer"])
            else:
                approvers.clear()
                reset = index
    if not approvers or len(producers) != 1:
        return False
    # Read producer identity from the trusted historical attestation, not
    # mutable PR prose or a branch name that may be an opaque checkpoint.
    producer = next(iter(producers))
    contributors, _ = policy.head_contributor_provenance(trusted, pr=pr, head=head, producer=producer)
    found = exclusion.resolve(api, pr=pr, head=head, base_branch="main", comments=models)
    # Owner ruling 2026-12-15: an unresolved author (unattributable or
    # unrecorded-worker) is a warning, not an author-source failure; the
    # approval-evidence checks below still decide. Other fail-closed
    # sources (unprovable merge structure) keep failing closed here.
    unresolved = found.source in ("unattributable", "unrecorded-worker")
    if found.source in exclusion.FAIL_CLOSED and not unresolved:
        return False
    surviving_models = policy.controller_comment_bodies(rows[reset:])
    gate = policy.evaluate_review_eligibility(
        surviving_models, pr=pr, head=head, approvers=approvers, excluded=found.excluded,
        author_unresolved=unresolved)
    if found.excluded:
        # A surviving semantic approval and its eligible runtime model must
        # name the same approver. Unrelated attestations cannot clear it.
        cleared = set(gate.cleared_agents)
        approvers = {reviewer for reviewer in approvers if policy.marker_model_token(reviewer) in cleared}
    return gate.eligible and policy.head_has_authorized_approval(
        approvers=approvers, contributors=contributors, model_cleared=gate.cleared_agents)


def previous(api: Any, context: VerificationContext, pr: int) -> PriorDelivery:
    """Read actual merged PR and compare merge commit to exact verification revision."""
    row = api(f"pulls/{pr}")
    merge = str(row.get("merge_commit_sha") or "")
    merged = (row.get("number") == pr and row.get("merged") is True
              and (row.get("base") or {}).get("ref") == "main"
              and ((row.get("base") or {}).get("repo") or {}).get("full_name") == context.repo)
    head = str((row.get("head") or {}).get("sha") or "")
    reviewed = bool(merged and SHA.fullmatch(head) and _authorized_head(api, row, pr, head))
    ancestor = False
    if merged and SHA.fullmatch(merge):
        comparison = api(f"compare/{merge}...{context.revision}")
        ancestor = (
            comparison.get("status") in {"ahead", "identical"}
            and (comparison.get("merge_base_commit") or {}).get("sha") == merge
        )
    return PriorDelivery(context.repo, pr, merge, context.revision, merged, ancestor, head if reviewed else "")


def observe(api: Any, context: VerificationContext, contract: dict[str, Any]) -> list[Observation]:
    """Aggregate independently executed checks into one structured observation per criterion."""
    grouped: dict[str, list[tuple[str, str, str]]] = {}
    for item in contract["checks"]:
        try:
            if item["kind"] in {"contains", "absent"}:
                result = literal_check(item, context.revision)
            elif item["kind"] == "ci":
                result = ci_check(api, context.repo, item, context.revision)
            else:
                result = "unavailable", "deployed", "authenticated QA capability unavailable"
        except (RuntimeError, ValueError, TypeError, OSError, subprocess.TimeoutExpired):
            result = "unavailable", "deployed" if item["kind"] == "authenticated-qa" else "ci", "trusted check unavailable"
        grouped.setdefault(item["criterion"], []).append(result)
    output = []
    for criterion, results in grouped.items():
        states = {row[0] for row in results}
        environment = "deployed" if any(row[1] == "deployed" for row in results) else (
            "ci" if any(row[1] == "ci" for row in results) else "checkout"
        )
        status = "fail" if "fail" in states else "unavailable" if "unavailable" in states else "pass"
        detail = "; ".join(row[2] for row in results)
        output.append(Observation(
            context.repo, context.issue, digest(context.body), context.revision, context.claim_id,
            criterion, "trusted-entry", environment, status, detail, detail,
        ))
    return output
