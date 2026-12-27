#!/usr/bin/env python3
"""Controller-owned semantic review authorization and mechanical merge gates."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

sys.path.insert(0, os.path.dirname(__file__))
from factory_adopter import MARKER_PREFIX, repository  # noqa: E402
from factory_review_controller_checks import (  # noqa: E402
    FULL_RUN_OWED_REASONS,
    GateResult,
    gate_result,
    settle_full_run,
    interpret_reported_checks,
    interpret_required_checks,
)
from factory_review_findings import advisory_review_thread  # noqa: E402
import factory_approval  # noqa: E402
import factory_serial_review as _serial  # noqa: E402
import factory_review_merge_gates as _factory_review_merge_gates  # noqa: E402
import factory_review_terminal as _factory_review_terminal  # noqa: E402
import factory_crash  # noqa: E402
import factory_merge_guard  # noqa: E402
import factory_merge_authority  # noqa: E402
import factory_self_heal  # noqa: E402
import factory_reconcile_operation as _operation  # noqa: E402
import factory_quick_checks  # noqa: E402
issue_acceptance = importlib.import_module("factory_issue_acceptance")
acceptance_escalation = importlib.import_module("factory_acceptance_escalation")
implementation_delivery = importlib.import_module("factory_implementation_delivery")
# Reuse the post-merge closure selector so the merge-side dependency check
# always inspects the exact issue the merge will deliver and close.
_post_merge_closure = importlib.import_module("factory_post_merge_closure")
_eligibility_dir = Path(__file__).resolve().parent
if not (_eligibility_dir / "factory_eligibility.py").is_file():
    _eligibility_dir = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_eligibility_dir))
eligibility = importlib.import_module("factory_eligibility")
_review_policy = importlib.import_module("factory_review_policy")
_review_lease = importlib.import_module("factory_review_lease")
_review_exclusion = importlib.import_module("factory_review_exclusion")
_outside_approval = importlib.import_module("factory_outside_approval")
_carry = importlib.import_module("factory_semantic_carry")
line_gate = importlib.import_module("factory_review_line_gate")
factory_formal_post = importlib.import_module("factory_formal_post")
approval_can_promote = _review_policy.approval_can_promote
current_head_approvers = _review_policy.current_head_approvers
current_head_contributors = _review_policy.current_head_contributors
classify_ci_reconciliation = _review_policy.classify_ci_reconciliation
head_contributor_marker = _review_policy.head_contributor_marker
head_has_authorized_approval = _review_policy.head_has_authorized_approval
head_contributor_provenance = _review_policy.head_contributor_provenance
head_has_cross_model_review = _review_policy.head_has_cross_model_review
evaluate_review_eligibility = _review_policy.evaluate_review_eligibility
reviewer_model_marker = _review_policy.reviewer_model_marker
agent_model_author_marker = _review_policy.agent_model_author_marker
agent_model_review_marker = _review_policy.agent_model_review_marker
controller_comment_bodies = _review_policy.controller_comment_bodies
current_head_author_identity = _review_policy.current_head_author_identity
marker_model_token = _review_policy.marker_model_token
normalize_model_family = _review_policy.normalize_model_family
parse_review_marker = _review_policy.parse_review_marker
producer_worker_from_pr = _review_policy.producer_worker_from_pr
owner_attested_head_identity = _review_policy.owner_attested_head_identity
review_marker = _review_policy.review_marker
semantic_repair_heads = _review_policy.semantic_repair_heads
trusted_comment_bodies = _review_policy.trusted_comment_bodies

REPO = repository()
OWNER_RE = re.compile(r"^factory:(?:unowned|local|[1-9][0-9]*)$")
FIXED_WORKER_RE = re.compile(r"^(?:[6-9]|[1-9][0-9]+)$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
# Accept authoritative PR-diff commands, common review inspection paths, and
# unified-diff hunks. Workers append `gh pr diff` evidence before invoking this
# controller; the excerpt is a 7000-char tail, so matching `diff --git` keeps
# honest approvals from soft-failing when only the dumped hunks remain in-window.
DIFF_INSPECTION_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"gh (?:pr|api)[^\n]{0,80}\bdiff\b"
    r"|git (?:diff|show|log -p)"
    r"|gh pr view\b"
    r"|gh api[^\n]{0,100}/pulls/\d+/(?:files|commits)\b"
    rf"|{MARKER_PREFIX}-factory-authoritative-diff-evidence"
    r"|diff --git "
    r"|\+\+\+ b/"
    r")"
)
STAGE_LABELS = {
    "factory:building", "factory:review", "factory:changes-requested",
    "factory:ci", "factory:ready", "factory:blocked",
}
GH_TIMEOUT_SECONDS = 120
# A worker records the commit its own push just created, so the authoritative PR
# head can still report the previous SHA for a moment. Retry that read a bounded
# number of times before abandoning the contributor record.
CONTRIBUTION_HEAD_SYNC_ATTEMPTS = 4
CONTRIBUTION_HEAD_SYNC_INTERVAL_SECONDS = 1.0
MERGEABLE_POLL_ATTEMPTS = 10
MERGEABLE_POLL_INTERVAL_SECONDS = 2.0
FACTORY_REPAIR_CYCLE_LIMIT = 3
STRIKE_RESET_MARKER = f"{MARKER_PREFIX}-factory-strike-reset-v1"
DEPENDENCY_BLOCK_MARKER_PREFIX = f"{MARKER_PREFIX}-factory-dependency-block-v1"

def run_gh(
    args: list[str],
    *,
    input_json: object | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one bounded GitHub CLI command."""
    if _mutates(args):
        # Anything this process writes may change the comment stream it reads.
        _COMMENT_RECORDS.clear()
    command, stdin = ["gh", *args], None if input_json is None else json.dumps(input_json)
    try:
        proc = factory_crash.gh_with_retry(command, lambda: _operation.guarded_attempt(
            lambda: subprocess.run(command, input=stdin, text=True, capture_output=True,
                                   check=False, timeout=GH_TIMEOUT_SECONDS, env=env),
            repo=REPO, mutates=_mutates(args),
        ), stdin=stdin)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{' '.join(command)} timed out") from exc
    if check and proc.returncode:
        raise RuntimeError(f"{' '.join(command)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


def gh_json(args: list[str], *, input_json: object | None = None,
            env: dict[str, str] | None = None) -> object | None:
    """Run GitHub CLI and decode JSON stdout.

    Returns untyped ``object``; consumers narrow via json_object/json_array.
    """
    output = run_gh(args, input_json=input_json, env=env).stdout
    return json.loads(output) if output.strip() else None


def json_object(value: object) -> dict[str, Any] | None:
    """Return ``value`` as a str-keyed dict when it is one, else ``None``.

    RFC 8259 guarantees JSON object keys are strings, so once
    :func:`isinstance` confirms dict-ness the key type is known - this is the
    documented boundary that replaces scattered blind casts over ``gh_json``
    output.
    """
    if not isinstance(value, dict):
        return None
    if not all(isinstance(key, str) for key in value):
        return None
    return cast(dict[str, Any], value)


def json_array(value: object) -> list[object] | None:
    """Return ``value`` as a list when it is one, else ``None``."""
    if isinstance(value, list):
        return cast(list[object], value)
    return None


def pr_json(pr_number: int) -> dict[str, Any]:
    """Fetch authoritative current PR state."""
    payload = gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            REPO,
            "--json",
            "state,isDraft,mergeable,headRefOid,headRefName,body,labels,author",
        ]
    )
    obj = json_object(payload)
    if obj is None:
        raise RuntimeError(f"PR #{pr_number} payload was not an object")
    return obj


def target_json(number: int) -> dict[str, Any]:
    """Fetch issue-compatible target state."""
    return cast(dict[str, Any], gh_json(["api", f"repos/{REPO}/issues/{number}"]))


def labels_of(item: dict[str, Any]) -> set[str]:
    """Return normalized label names from a GitHub payload."""
    labels: set[str] = set()
    for label in item.get("labels") or []:
        if isinstance(label, dict) and label.get("name"):
            labels.add(str(label["name"]))
        elif isinstance(label, str):
            labels.add(label)
    return labels


def replace_factory_labels(number: int, owner: str, stage: str) -> None:
    """Atomically replace factory owner/stage labels on one target.

    Uses GET-then-PUT with bounded retry on transient 409/429/5xx so
    concurrent drain vs dispatcher label clobber is eventually recovered.
    """
    last_exc: RuntimeError | None = None
    for attempt in range(3):
        try:
            target = target_json(number)
            # Shared write choke point: never add or rewrite factory labels on
            # a manual-only hold. Leftover factory* labels stay for humans.
            if eligibility.is_manual_only(str(target.get("body") or "")) or any(l.startswith("agent:") for l in labels_of(target)):
                return
            current = labels_of(target)
            labels = {
                label
                for label in current
                if not OWNER_RE.fullmatch(label) and label not in STAGE_LABELS and label != "factory"
                and label != "factory:available"
                and label != "factory:approved"
            }
            labels.update({"factory", owner, stage})
            run_gh(
                [
                    "api",
                    "--method",
                    "PUT",
                    f"repos/{REPO}/issues/{number}/labels",
                    "--input",
                    "-", "--silent",
                ],
                input_json={"labels": sorted(labels)},
            )
            return
        except RuntimeError as exc:
            last_exc = exc
            message = str(exc)
            is_transient = any(code in message for code in ("409", "429", "409 Conflict", "429 Too"))
            is_transient = is_transient or "rate limit" in message.lower()
            if is_transient and attempt < 2:
                time.sleep(0.5 * (2**attempt))
                continue
            # Retry once on any other transient PUT failure (GET consistency window).
            if attempt < 1:
                time.sleep(0.25)
                continue
            raise
    if last_exc is not None:
        raise last_exc


def linked_issue_from_branch(branch: str | None) -> int | None:
    """Extract an issue number from a canonical fixed-model branch."""
    if not branch:
        return None
    match = re.match(r"^factory/\d+-(\d+)-", branch)
    return int(match.group(1)) if match else None


def linked_issue_mode_for_pr(
    pr_number: int, branch: str | None, *, body: str | None = None
) -> tuple[int | None, bool]:
    """Resolve a PR's issue and whether the link is review-only.

    A canonical factory branch retains issue ownership, but a matching
    ``Part of #N.`` line makes its PR non-closing unless the body explicitly
    claims closure. Without a factory branch, explicit closing references
    take precedence over a canonical non-closing ``Part of`` line. Mismatched
    references cannot redirect issue identity or relax acceptance; merge-time
    closure still follows explicit closing references alone.

    Args:
        pr_number: Pull request number.
        branch: Pull request head branch.
        body: Optional already-fetched PR description to avoid redundant API reads.

    Returns:
        ``(issue, non_closing)``; ``non_closing`` is true only for a ``Part of``
        link.
    """
    if body is None:
        body = str(pr_json(pr_number).get("body") or "")
    return issue_acceptance.linked_issue_mode(branch or "", body)


def owner_pr_exempt(pr_number: int, pr: dict[str, Any]) -> bool:
    """Fetch expensive authorship evidence only for a candidate unlinked owner PR."""
    return issue_acceptance.owner_exempt(
        pr, REPO, lambda: json_object(gh_json([
            "pr", "view", str(pr_number), "--repo", REPO, "--json", "headRefOid,commits",
        ])),
    )


def linked_issue_for_pr(pr_number: int, branch: str | None) -> int | None:
    """Resolve a manual/local PR's executable issue for trusted semantic review.

    Args:
        pr_number: Pull request number.
        branch: Pull request head branch.

    Returns:
        Canonical linked issue number, if any.
    """
    return linked_issue_mode_for_pr(pr_number, branch)[0]


def flatten_pages(value: object | None) -> list[dict[str, Any]]:
    """Flatten gh api --paginate --slurp JSON pages into item dicts.

    ``--slurp`` normally yields a list of pages (each page a list of items),
    but a single-page response can arrive as one bare object. Both shapes
    narrow through :func:`json_object` so the str-key invariant is checked,
    not assumed.
    """
    top = json_object(value)
    if top is not None:
        return [top]
    pages = json_array(value)
    if pages is None:
        return []
    result: list[dict[str, Any]] = []
    for page in pages:
        page_obj = json_object(page)
        if page_obj is not None:
            result.append(page_obj)
            continue
        page_items = json_array(page)
        if page_items is None:
            continue
        for item in page_items:
            item_obj = json_object(item)
            if item_obj is not None:
                result.append(item_obj)
    return result


# One controller invocation reads a PR's comments for several trust streams
# (review markers, model markers, provenance). They are one endpoint, so fetch
# it once and pass the state along; any write this process makes drops it.
_COMMENT_RECORDS: dict[int, list[dict[str, Any]]] = {}
_READ_ONLY_COMMANDS = frozenset({
    ("pr", "view"), ("pr", "diff"), ("pr", "list"), ("pr", "checks"),
    ("issue", "view"), ("issue", "list"), ("run", "list"), ("run", "view"),
})
_READ_ONLY_FLAGS = frozenset({"--paginate", "--slurp", "--jq", "-q", "--cache", "-H", "--header"})


def _mutates(args: list[str]) -> bool:
    """Whether a gh invocation can write (anything but a plain ``gh api`` GET)."""
    if len(args) >= 2 and (args[0], args[1]) in _READ_ONLY_COMMANDS:
        return False
    if not args or args[0] != "api":
        return True
    return any(
        flag in ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
        or flag.startswith(("--method=", "-X"))
        for flag in args[1:]
        if flag.startswith("-") and flag not in _READ_ONLY_FLAGS
    )


_COMMENT_SCOPE: list[bool] = []


def comment_snapshot(func: Any) -> Any:
    """Share one comment read across a top-level controller command.

    Outside such a command every read is fresh. Inside it, the PR's comments
    are fetched once and passed along until this process writes anything.
    """
    import functools

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _COMMENT_SCOPE.append(True)
        try:
            return func(*args, **kwargs)
        finally:
            _COMMENT_SCOPE.pop()
            if not _COMMENT_SCOPE:
                _COMMENT_RECORDS.clear()

    return wrapper


def issue_comment_records(pr_number: int) -> list[dict[str, Any]]:
    """Return raw issue-comment payloads for one pull request.

    Reads go to ``repos/{repo}/issues/{n}/comments``; inside a
    :func:`comment_snapshot` command they are memoized until a write.
    """
    if not _COMMENT_SCOPE:
        return _fetch_issue_comment_records(pr_number)
    cached = _COMMENT_RECORDS.get(pr_number)
    if cached is not None:
        return list(cached)
    records = _fetch_issue_comment_records(pr_number)
    _COMMENT_RECORDS[pr_number] = records
    return list(records)


def _fetch_issue_comment_records(pr_number: int) -> list[dict[str, Any]]:
    pages = gh_json(
        [
            "api",
            "--paginate",
            "--slurp",
            f"repos/{REPO}/issues/{pr_number}/comments?per_page=100",
        ]
    )
    return flatten_pages(pages)


def review_comment_bodies(pr_number: int) -> list[str]:
    """Return trusted comments that may contain review attestations.

    Factory workers post through ``GITHUB_TOKEN`` as ``github-actions[bot]``.
    The repository owner may also run the review controller during incidents;
    those OWNER-authored exact-head markers must remain visible to authorize /
    drain or ready PRs get falsely demoted (incident #2309 observation).
    """
    return trusted_comment_bodies(issue_comment_records(pr_number))


def model_comment_bodies(pr_number: int) -> list[str]:
    """Return controller-bot comments trusted for author/reviewer model markers.

    OWNER and collaborator comments are ignored here even when they are trusted
    for factory worker provenance. Cursor cloud agents act as those accounts
    and must not be able to declare their own author or reviewer model.
    """
    return controller_comment_bodies(issue_comment_records(pr_number))


def exact_head_provenance(
    *,
    reviewer_comments: list[str],
    model_comments: list[str],
    pr_number: int,
    head: str,
    producer: str | None,
) -> tuple[set[str], bool]:
    """Return trusted exact-head contributors and whether authorship is recorded.

    Contributor markers and author-model markers come from different trust
    streams: contributor markers may also be written by the owner during
    incidents, while author and reviewer model markers are trusted only from the
    controller bot. An exact-head author attestation is complete provenance for
    the same reason a head-contributor marker is: it names who authored this
    exact head, so one independent approval authorizes it exactly as it does for
    a wrapper-pushed head. A head with neither record still fails closed at two
    distinct approvals.

    Args:
        reviewer_comments: Trusted comment bodies from the human/bot stream.
        model_comments: Comment bodies trusted for author and reviewer models.
        pr_number: Pull request number.
        head: Exact commit SHA under consideration.
        producer: Declared branch or body producer worker, if any.

    Returns:
        ``(contributors, provenance_complete)``.
    """
    contributors, head_recorded = head_contributor_provenance(
        reviewer_comments, pr=pr_number, head=head, producer=producer
    )
    author_recorded = (
        current_head_author_identity(model_comments, pr=pr_number, head=head)
        is not None
    )
    return contributors, head_recorded or author_recorded


def wrapper_recorded_contributors(pr_number: int, *, head: str) -> set[str]:
    """Return the wrapper's own exact-head contributor record, or an empty set.

    The contributor-repair path must not read the owner-writable reviewer stream:
    owner, member, and collaborator accounts include Cursor cloud agents that can
    post a plausible head-contributor marker, and minting a controller-bot author
    marker from one would let a spoofed comment supply exact-head author
    provenance. `record_contribution` writes through `GITHUB_TOKEN`, so the
    wrapper's own record is always on the controller-bot stream.

    Args:
        pr_number: Pull request number.
        head: Exact commit SHA being repaired.

    Returns:
        Worker ids the controller bot recorded against this exact head.
    """
    return current_head_contributors(
        model_comment_bodies(pr_number), pr=pr_number, head=head
    )


def roster_model_for_worker(worker: str) -> str | None:
    """Report the actually invoked model, never infer one from a worker ID."""
    del worker
    selected = os.environ.get("FACTORY_RUNTIME_MODEL", "").strip()
    return selected or None


def persist_author_model_marker(*, pr_number: int, head: str, worker: str) -> str | None:
    """Write the controller author-model marker for one exact head.

    Args:
        pr_number: Pull request number.
        head: Exact commit SHA just recorded.
        worker: Factory worker that pushed the head.

    Returns:
        Marker text when a roster model exists, otherwise ``None``.
    """
    model = roster_model_for_worker(worker)
    if not model:
        return None
    marker = agent_model_author_marker(
        pr=pr_number,
        head=head,
        model=model,
        agent=worker,
    )
    run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", marker])
    return marker


def head_commit_evidence(head: str) -> tuple[str | None, str | None, str] | None:
    """Return GitHub-attributed identities and message for one exact commit.

    Args:
        head: Exact commit SHA that must still match the fetched commit.

    Returns:
        ``(author_login, committer_login, message)`` when GitHub reports the
        requested SHA, otherwise ``None``. A ``None`` login means GitHub
        attributed no verified account to that half of the commit.
    """
    commit = json_object(gh_json(["api", f"repos/{REPO}/commits/{head}"]))
    if commit is None or str(commit.get("sha") or "") != head:
        return None
    author = json_object(commit.get("author"))
    committer = json_object(commit.get("committer"))
    metadata = json_object(commit.get("commit"))
    author_login = None
    if author is not None and author.get("login"):
        author_login = str(author["login"])
    committer_login = None
    if committer is not None and committer.get("login"):
        committer_login = str(committer["login"])
    message = str(metadata.get("message") or "") if metadata is not None else ""
    return author_login, committer_login, message


MAX_BASE_MERGE_CHAIN = _review_exclusion.MAX_BASE_MERGE_CHAIN


def repo_fetch(path: str) -> object:
    """Read one repository-relative REST path, the reader the exclusion module takes."""
    return gh_json(["api", f"repos/{REPO}/{path}"])


def _safe_fetch(path: str) -> object:
    try:
        return repo_fetch(path)
    except (RuntimeError, OSError, ValueError):
        return None


def clean_base_merge_parent(head: str, *, base_branch: str) -> str | None:
    """The PR-side parent when ``head`` only merged the default branch in, else ``None``."""
    return _review_exclusion.clean_base_merge_parent(repo_fetch, head, base_branch=base_branch)


def inherited_base_merge_identity(
    pr_number: int, head: str, *, base_branch: str, comments: list[str]
) -> tuple[str, str] | None:
    """The attested author of the code under a chain of clean default-branch merges."""
    current = head
    for _ in range(MAX_BASE_MERGE_CHAIN):
        parent = clean_base_merge_parent(current, base_branch=base_branch)
        if parent is None:
            return None
        identity = current_head_author_identity(comments, pr=pr_number, head=parent)
        if identity is not None:
            return identity
        current = parent
    return None


def attest_exact_head_author(
    *,
    pr_number: int,
    head: str,
    pr: dict[str, Any],
    model_comments: list[str] | None = None,
) -> tuple[str, str] | None:
    """Write the missing controller author attestation for one exact head.

    A head created by hand or by a local agent has no wrapper
    ``record-contribution`` marker, so the cross-model gate cannot establish its
    author and the pull request can never become ready. This is the single
    repair path for that case, and every branch of it is controller-authored and
    bound to the exact head:

    1. the controller bot's own exact-head head-contributor record names the
       numbered worker that pushed it, so the missing author marker is repaired
       from that worker's roster pin. Only the controller-bot stream is trusted
       here: contributor markers on the owner stream are attacker-controlled and
       must never be laundered into a bot author attestation;
    2. a head that only merged the default branch into an attested head (GitHub's
       "Update branch", an operator sync) keeps that head's author, proven by
       :func:`clean_base_merge_parent`;
    3. otherwise a human head is attested from the pull request's verified
       GitHub author and the head commit's ``Model:`` trailer, or ``human``
       when absent; contributor commits must match the verified PR author;
    4. anything else, including conflicting records or a foreign commit
       identity, fails closed with ``None``.

    The command ``reconcile-provenance`` exposes this explicitly for a head that
    will not receive another review pass; ordinary reviews call it directly, so a
    hand-made or local-agent head is reviewable exactly like a wrapper-pushed
    one.

    Args:
        pr_number: Pull request number.
        head: Exact current head being attested.
        pr: Authoritative PR payload from :func:`pr_json`.

    Returns:
        ``(model_family, agent)`` when a marker was written, else ``None``.
    """
    if "factory" not in labels_of(pr):
        return None
    comments = model_comment_bodies(pr_number) if model_comments is None else model_comments
    if current_head_author_identity(comments, pr=pr_number, head=head) is not None:
        return None
    contributors = current_head_contributors(comments, pr=pr_number, head=head)
    if len(contributors) == 1:
        worker = next(iter(contributors))
        try:
            model = roster_model_for_worker(worker)
        except (ImportError, OSError, ValueError):
            # A missing or unreadable roster is an infrastructure fault. Fail
            # closed instead of aborting the review that could still attest the
            # head through the owner path.
            return None
        if not model:
            return None
        marker = agent_model_author_marker(
            pr=pr_number, head=head, model=model, agent=worker
        )
        run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", marker])
        return normalize_model_family(model), marker_model_token(worker)
    if len(contributors) > 1:
        return None
    # A merge that only brought the default branch in keeps the PR's author.
    inherited = inherited_base_merge_identity(
        pr_number,
        head,
        base_branch=str(pr.get("baseRefName") or ""),
        comments=comments,
    )
    if inherited is not None:
        model, agent = inherited
        marker = agent_model_author_marker(pr=pr_number, head=head, model=model, agent=agent)
        run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", marker])
        return model, agent
    evidence = head_commit_evidence(head)
    if evidence is None:
        return None
    commit_author, commit_committer, message = evidence
    author = json_object(pr.get("author"))
    owner = REPO.split("/", 1)[0]
    pr_author_login = str(author.get("login") or "") if author is not None else ""
    # A contributor head has the same provenance rule as a local human head,
    # anchored to GitHub's actual PR and commit identities. Unlinked commit
    # emails use the verified submitter, as for owner-authored local heads;
    # known foreign identities cannot inherit the submitter's attribution.
    if pr_author_login != owner:
        if (
            not pr_author_login
            or pr_author_login.endswith("[bot]")
            or commit_author not in {None, pr_author_login}
            or commit_committer not in {None, pr_author_login, "web-flow"}
        ):
            return None
    identity = owner_attested_head_identity(
        pr_author_login=pr_author_login,
        owner_login=pr_author_login,
        commit_author_login=commit_author,
        commit_committer_login=commit_committer,
        commit_message=message,
        trusted_logins=("web-flow",) if pr_author_login != owner else _review_policy.TRUSTED_AUTOMATION_LOGINS,
    )
    if identity is None:
        return None
    model, agent = identity
    marker = agent_model_author_marker(
        pr=pr_number, head=head, model=model, agent=agent
    )
    run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", marker])
    return model, agent


RECONCILIATION_MARKER_PREFIX = f"{MARKER_PREFIX}-factory-provenance-reconciliation-v1"


def reconciliation_marker(*, pr: int, head: str, model: str, agent: str) -> str:
    """Build the durable audit marker for one explicit provenance reconciliation.

    The marker is informational: it records which head a maintainer reconciled
    and the identity that was attested, so a later auditor can see that the
    attribution was an explicit reconciliation rather than a wrapper push.
    """
    return (
        f"<!-- {RECONCILIATION_MARKER_PREFIX}:"
        f"pr-{pr}:head-{head}:model-{model}:agent-{agent} -->"
    )


def reconcile_provenance(
    pr_number: int, expected_head: str | None = None
) -> dict[str, Any]:
    """Explicitly reconcile exact-head provenance for a wrapper-less head.

    A head advanced outside the numbered-worker wrapper - an owner-pushed merge
    or rebase, or trusted repository automation - has no controller-authored
    author marker, so the exact-head cross-model gate fails closed forever and
    the PR is parked in ``factory:blocked``. This command establishes that
    provenance from GitHub-authoritative evidence without inventing a worker
    identity, then releases the head back to review so any approvals already
    recorded for it and the new author marker can complete the merge gate.

    Args:
        pr_number: Pull request number to reconcile.
        expected_head: Optional exact head the caller believes is current. A
            mismatch fails closed so a moved head is never attested blindly.

    Returns:
        JSON-serializable result describing the reconciliation status.
    """
    pr = pr_json(pr_number)
    if str(pr.get("state")) != "OPEN":
        return {"pr": pr_number, "status": "not-open"}
    if "factory" not in labels_of(pr):
        return {"pr": pr_number, "status": "not-factory"}
    head = str(pr.get("headRefOid") or "")
    if not HEAD_RE.fullmatch(head):
        return {"pr": pr_number, "status": "invalid-head"}
    if expected_head is not None and expected_head != head:
        return {
            "pr": pr_number,
            "status": "stale-head",
            "head": head,
            "expected": expected_head,
        }
    if current_head_author_identity(
        model_comment_bodies(pr_number), pr=pr_number, head=head
    ) is not None:
        replace_factory_labels(pr_number, "factory:unowned", "factory:review")
        return {"pr": pr_number, "status": "already-attested", "head": head}
    identity = attest_exact_head_author(pr_number=pr_number, head=head, pr=pr)
    if identity is None:
        # Nothing is invented; an unattributable head stays honestly unknown (warning only).
        replace_factory_labels(pr_number, "factory:unowned", "factory:review")
        return {
            "pr": pr_number,
            "status": "released-unattested",
            "head": head,
            "reason": (
                "no trusted exact-head author identity (the pull-request author, "
                "the head commit identity, or the Model trailer is untrusted); "
                "released to review unattributable: any recorded approval counts by "
                "reviewer attestation; attesting the author or a 'Model:' trailer is preferred"
            ),
        }
    model, agent = identity
    run_gh(
        [
            "issue",
            "comment",
            str(pr_number),
            "--repo",
            REPO,
            "--body",
            reconciliation_marker(pr=pr_number, head=head, model=model, agent=agent),
        ]
    )
    replace_factory_labels(pr_number, "factory:unowned", "factory:review")
    return {
        "pr": pr_number,
        "status": "attested",
        "head": head,
        "model": model,
        "agent": agent,
    }


def model_for_trusted_review_session(reviewer: str) -> str | None:
    """Bind reviewer provenance to the executed route, not the coding roster.

    The runtime/source/model triplet comes from the trusted factory Entry job,
    not from the PR body or agent's prose. Ordinary sessions and local/manual
    controller invocations retain the existing roster-based behavior.
    """
    runtime = os.environ.get("FACTORY_RUNTIME_MODEL", "")
    source = os.environ.get("FACTORY_SOURCE", "")
    selected = os.environ.get("FACTORY_MODEL", "")
    if runtime == "openrouter/free" or selected == "openrouter/free":
        if (source, selected, runtime) != (
            "openrouter-free", "openrouter/free", "openrouter/free"
        ):
            raise RuntimeError("inconsistent dedicated semantic review runtime provenance")
        return "openrouter/free"
    return roster_model_for_worker(reviewer)


def persist_cross_model_review_marker(
    *,
    pr_number: int,
    head: str,
    reviewer: str,
) -> str | None:
    """Record which model the trusted runtime executed for one approval.

    The record is written for every approval whose executed model is known,
    including one that turns out to be self-review, so the gate can tell known
    self-review apart from a missing record. The reviewer cannot declare its
    own model: it comes from the trusted Entry job's runtime selection.

    Args:
        pr_number: Pull request number.
        head: Exact commit SHA under review.
        reviewer: Factory worker the controller launched for this review.

    Returns:
        Marker text when the executed reviewer model is known.
    """
    reviewer_model = model_for_trusted_review_session(reviewer)
    if not reviewer_model:
        return None
    marker = reviewer_model_marker(
        pr=pr_number, head=head, reviewer_model=reviewer_model, reviewer_agent=reviewer
    )
    run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", marker])
    return marker


def review_eligibility(
    pr_number: int,
    head: str,
    *,
    approvers: set[str] | list[str] | tuple[str, ...],
    model_comments: list[str] | None = None,
) -> Any:
    """The owner's review rule for one exact head; every promoter calls this one function.

    The shared resolver supplies the excluded models (a sync head carries its
    author; the owner's allow-self-review label lifts the exclusion).
    """
    comments = model_comments if model_comments is not None else model_comment_bodies(pr_number)
    pull = json_object(_safe_fetch(f"pulls/{pr_number}")) or {}
    base = str((json_object(pull.get("base")) or {}).get("ref") or "")
    found = _review_exclusion.resolve(
        repo_fetch, pr=pr_number, head=head, base_branch=base, comments=comments, pull=pull
    )
    verdict = evaluate_review_eligibility(
        comments, pr=pr_number, head=head, approvers=approvers, excluded=found.excluded,
        author_unresolved=found.source in ("unattributable", "unrecorded-worker") and not found.allowed_by)
    return _review_exclusion.allowance.noted(verdict, found.allowed_by)


# The module remains the sole owner of the formatting rules; keep the controller
# API available to existing external review adapters and tests.
redact_review_text = line_gate.redact_review_text
AUTHORITATIVE_DIFF_EVIDENCE = _review_policy.AUTHORITATIVE_DIFF_EVIDENCE


def semantic_review_excerpt(text: str) -> str:
    return line_gate.semantic_review_excerpt(text, marker_text=AUTHORITATIVE_DIFF_EVIDENCE)


def trusted_review_log(path: str | None, *, worker: str) -> str:
    """Read only a validated worker log, retaining the full review evidence."""
    if not path:
        return ""
    expected = {
        Path(f"/tmp/opencode-factory-{worker}.log"),
        Path(f"/tmp/opencode-factory-{worker}.sanitized.log"),
    }
    candidate = Path(path)
    if candidate not in expected or candidate.is_symlink():
        return ""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(candidate, flags)
        with os.fdopen(descriptor, "r", encoding="utf-8", errors="replace") as stream:
            text = stream.read()
    except OSError:
        return ""
    return text


def review_excerpt(path: str | None, *, worker: str) -> str:
    """Expose only the bounded, redacted prose excerpt in GitHub comments."""
    return semantic_review_excerpt(trusted_review_log(path, worker=worker))


def review_acceptance_report(path: str | None, *, worker: str) -> Mapping[str, Any] | None:
    """Parse complete acceptance JSON before any 7K excerpt truncation."""
    return issue_acceptance.report_from_text(trusted_review_log(path, worker=worker))


# Shared with the Rotisserie CLI, which explains PRs stuck on such verdicts.
NON_FINDING_LINE = _review_policy.NON_FINDING_LINE
has_actionable_review_findings = _review_policy.has_actionable_review_findings


def post_review_comment(
    *,
    pr_number: int,
    marker: str | None,
    reviewer: str,
    verdict: str,
    excerpt: str,
    note: str,
    acceptance_marker: str | None = None,
) -> None:
    """Persist semantic findings and controller audit metadata."""
    body = _review_lease.review_comment_body(marker=marker, reviewer=reviewer, verdict=verdict,
                                            excerpt=excerpt, note=note, acceptance_marker=acceptance_marker)
    run_gh(["issue", "comment", str(pr_number), "--repo", REPO, "--body", body])


def formal_head_approval(pr_number: int, head: str) -> bool:
    """Sole merge-approval signal: formal APPROVED on exact head, reviewer != author."""
    return factory_approval.formal_head_approval(REPO, pr_number, head, repo_fetch)


def set_review_approval_visibility(pr_number: int, head: str) -> None:
    """Strip the legacy ``factory:approved`` label; never set it (labels never grant approval)."""
    live = pr_json(pr_number)
    if live.get("state") != "OPEN" or live.get("headRefOid") != head:
        return
    labels = labels_of(live)
    if "factory:approved" not in labels:
        return
    run_gh(["api", "--method", "DELETE",
            f"repos/{REPO}/issues/{pr_number}/labels/factory:approved", "--silent"])


def advisory_check_names() -> set[str]:
    """Check names the adopter declares advisory (comma-separated FACTORY_ADVISORY_CHECKS).

    Empty by default: every reported check gates the merge unless the adopter
    explicitly says otherwise.
    """
    raw = os.environ.get("FACTORY_ADVISORY_CHECKS", "")
    return {name.strip() for name in raw.split(",") if name.strip()}


def _checks_payload(
    args: list[str],
) -> tuple[bool, object | None, subprocess.CompletedProcess[str]]:
    """Run a `gh pr checks` query; returns (valid_json, payload, process)."""
    proc = run_gh(args, check=False)
    if not proc.stdout.strip():
        return True, None, proc
    try:
        return True, json.loads(proc.stdout), proc
    except json.JSONDecodeError:
        return False, None, proc


def required_checks_gate(pr_number: int) -> GateResult:
    """Required checks must pass, and no other reported check may be red or pending."""
    valid, checks, proc = _checks_payload(
        ["pr", "checks", str(pr_number), "--repo", REPO, "--required", "--json", "name,state"]
    )
    if not valid:
        return gate_result("retry", "required checks returned invalid JSON")
    required = interpret_required_checks(checks, command_status=proc.returncode, stderr=proc.stderr)
    return settle_full_run(
        required, FULL_RUN_OWED_REASONS,
        lambda: _checks_payload(["pr", "checks", str(pr_number), "--repo", REPO, "--json", "name,state"]),
        lambda rows: interpret_reported_checks(rows, advisory=advisory_check_names()),
        lambda: factory_quick_checks.dispatched_full_state(repo_fetch, pr_number),
    )


def list_ci_pr_numbers() -> list[int]:
    """List open CI/review-stage factory PRs for deterministic reconciliation.

    Uses paginated search so enumeration beyond --limit does not starve
    oldest CI PRs. Falls back to a high-limit pr list on transient search
    failures.
    """
    try:
        pages = gh_json(
            [
                "api",
                "--paginate",
                "--slurp",
                f"search/issues?per_page=100&q=repo:{REPO}+type:pr+state:open+label:factory:ci,factory:review,factory:ready",
            ]
        )
        flat = flatten_pages(pages)
        # Search API returns objects with `items`; pulls API returns flat lists.
        numbers: list[int] = []
        for page in cast(list[object], flat):
            rows: object = [page]
            if isinstance(page, list):
                rows = page
            elif isinstance(page, dict) and isinstance(page.get("items"), list):
                rows = page["items"]
            for item in cast(list[object], rows):
                if isinstance(item, dict) and item.get("number") is not None:
                    try:
                        numbers.append(int(item["number"]))
                    except (TypeError, ValueError):
                        continue
        if numbers:
            return sorted(set(numbers))
        # If search returned no items but succeeded, treat as empty rather than fallback.
        if isinstance(pages, list) and flat == []:
            # Check whether pages was an empty search result (total_count 0)
            # vs actual failure; empty success should return []
            for pg in pages if isinstance(pages, list) else []:
                if isinstance(pg, dict) and "total_count" in pg:
                    return []
    except (RuntimeError, json.JSONDecodeError, ValueError):
        pass
    # Fallback: high-limit pr list (handles pagination internally) for resilience.
    rows = gh_json(["pr", "list", "--repo", REPO, "--state", "open",
                    "--search", "label:factory:ci,factory:review,factory:ready", "--limit", "1000", "--json", "number"])
    if not isinstance(rows, list):
        raise RuntimeError("factory:ci PR listing was unavailable")
    return [int(row["number"]) for row in rows if isinstance(row, dict) and row.get("number")]


def active_factory_owner(labels: set[str]) -> str | None:
    """Return an active owner, ignoring the explicit unowned marker."""
    owners = {label for label in labels if OWNER_RE.fullmatch(label)}
    active = owners - {"factory:unowned"}
    return sorted(active)[0] if active else None


def persist_repair_handoff(
    *,
    pr_number: int,
    findings: str,
    reviewer: str,
    note: str,
    marker: str | None = None,
    branch: str | None = None,
    worker: str | None = None,
) -> None:
    """Persist validated repair findings before releasing a PR for changes."""
    excerpt = redact_review_text(findings)[-7000:]
    if not has_actionable_review_findings(excerpt):
        raise RuntimeError("repair handoff requires durable actionable review findings")
    post_review_comment(
        pr_number=pr_number,
        marker=marker,
        reviewer=reviewer,
        verdict="repair",
        excerpt=excerpt,
        note=note,
    )
    if branch is not None and worker is not None:
        transition_pr_and_linked_issue(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            pr_stage="factory:changes-requested",
        )
    else:
        replace_factory_labels(pr_number, "factory:unowned", "factory:changes-requested")


@comment_snapshot
def outside_claim(pr_number: int, pr: Mapping[str, Any]) -> str | None:
    """Describe any active authoritative target lease; unreadable claims hold closed."""
    try:
        ledger = importlib.import_module("factory_state_ledger")
        if not ledger.enabled():
            required = os.environ.get("FACTORY_STATE_REQUIRED")
            if required == "true":
                return "outside-agent claims could not be read (factory store required, not connected)"
            if required is None and os.environ.get("GITHUB_ACTIONS") == "true":
                # A workflow step that never says whether the store is required
                # cannot tell "no claim store" from "store unreachable".
                return "outside-agent claims could not be read (FACTORY_STATE_REQUIRED unset)"
            return None
        numbers = [pr_number]
        linked = linked_issue_for_pr(pr_number, str(pr.get("headRefName") or ""))
        if linked is not None and linked != pr_number:
            numbers.append(int(linked))
        for number in numbers:
            holder = ledger.target_lease(REPO, number)
            if holder and holder.get("active") is not False:
                return _review_lease.target_holder_reason(number, holder)
    except Exception as exc:  # noqa: BLE001 - unknown claim state must not merge
        return f"outside-agent claims could not be read ({type(exc).__name__})"
    return None


def start_full_ci(pr_number: int, head: str) -> tuple[str, str] | None:
    """Start the full CI run an eligible head still owes, if its picked checks are green."""
    dispatch = factory_quick_checks.workflow_dispatcher(run_gh, REPO)
    return factory_quick_checks.start_full_run(repo_fetch, dispatch, repo=REPO, pr=pr_number, head=head)


def reconcile_ci_pr_under_operation(pr_number: int, expected_head: str, *, expected_repo: str) -> dict[str, Any]:
    """Explicit trusted self-host entrypoint; no caller-supplied lease token."""
    if expected_repo != REPO:
        raise ValueError("controller repository differs from expected repository")
    def read():
        current = pr_json(pr_number)
        labels = labels_of(current)
        branch = str(current.get("headRefName") or "")
        body = str(current.get("body") or "")
        linked = linked_issue_mode_for_pr(pr_number, branch, body=body)[0]
        manual = eligibility.is_manual_only(body)
        if linked is not None and linked != pr_number:
            issue = target_json(linked)
            labels |= labels_of(issue)
            manual |= eligibility.is_manual_only(str(issue.get("body") or ""))
        return _operation.Snapshot(str(current.get("headRefOid") or ""), branch, linked,
            current.get("state") == "OPEN", factory_self_heal.label_holder(labels) is None,
            manual or bool(factory_merge_guard.hold_labels(labels)))
    try:
        ledger = importlib.import_module("factory_state_ledger")
    except ImportError:
        return {"pr": pr_number, "status": "owned", "reason": "required store module unavailable"}
    return _operation.run(repo=REPO, pr=pr_number, expected_head=expected_head,
        read=read, ledger=ledger, reconcile=reconcile_ci_pr)


def reconcile_ci_pr(pr_number: int) -> dict[str, Any]:
    """Reconcile one CI PR using exact-head controller authorities."""
    pr = pr_json(pr_number)
    labels = labels_of(pr)
    # A ready PR with no formal approval (promoted by label only) still owes one.
    owed = "factory:ready" in labels and not formal_head_approval(pr_number, str(pr.get("headRefOid") or ""))
    if str(pr.get("state")) != "OPEN" or not (owed or labels & {"factory:ci", "factory:review"}):
        return {"pr": pr_number, "status": "skipped"}
    held = _operation.reason(REPO, pr_number, lambda: outside_claim(pr_number, pr))
    if held is not None:
        return {"pr": pr_number, "status": "owned", "reason": held}

    owner = active_factory_owner(labels)
    checks = required_checks_gate(pr_number)
    if owner is not None:
        if "factory:ci" not in labels or checks["decision"] != "deny":
            return {"pr": pr_number, "status": "owned"}
        persist_repair_handoff(
            pr_number=pr_number,
            findings=str(checks["reason"]),
            reviewer="controller",
            note=(
                f"Required checks failed during CI reconciliation while {owner} still held "
                "the lease; terminal CI failure overrides that lease and requires repair."
            ),
        )
        return {"pr": pr_number, "status": "changes-requested", "reason": checks["reason"]}

    head = str(pr.get("headRefOid") or "")
    if not HEAD_RE.fullmatch(head):
        return {"pr": pr_number, "status": "retry-ci", "reason": "current head unavailable"}
    if checks["reason"] in FULL_RUN_OWED_REASONS and not pr.get("isDraft") and pr.get("mergeable") != "CONFLICTING":
        if full := start_full_ci(pr_number, head):
            return {"pr": pr_number, "status": full[0], "head": head, "reason": full[1]}
    if checks["decision"] != "pass":
        repair = checks["decision"] == "deny"
        if repair:
            persist_repair_handoff(pr_number=pr_number, findings=str(checks["reason"]),
                reviewer="controller", note="Required checks failed during CI reconciliation; repair is required.")
        return {"pr": pr_number, "status": "changes-requested" if repair else "retry-ci", "reason": checks["reason"]}
    in_review = "factory:ci" not in labels  # board-reviewed PRs stay at review
    # Approved PRs never re-enter source review for a moved head (#886/#887).
    approval_state = factory_approval.formal_pr_approval(REPO, pr_number, repo_fetch)
    if approval_state and approval_state.get("approved"):
        return _serial.approved_reconcile(
            pr_number, head, mechanical_merge_gate=mechanical_merge_gate,
            pr_json=pr_json, replace_factory_labels=replace_factory_labels,
            persist_repair_handoff=persist_repair_handoff)
    producer = producer_worker_from_pr(
        branch=str(pr.get("headRefName") or ""), body=str(pr.get("body") or "")
    )
    try:
        comments = review_comment_bodies(pr_number)
        model_comments = model_comment_bodies(pr_number)
        approvers, strict_comments = _carry.approval(comments, pr=pr_number, head=head, repo=REPO)
        contributors, provenance_complete = exact_head_provenance(
            reviewer_comments=strict_comments if strict_comments is not None else comments,
            model_comments=model_comments,
            pr_number=pr_number,
            head=head,
            producer=producer,
        )
    except (RuntimeError, json.JSONDecodeError) as exc:
        return {
            "pr": pr_number,
            "status": "retry-ci",
            "reason": f"semantic authorization could not be determined: {exc}",
        }
    # CI reconciliation is also a ready-promoter, not just the review callback.
    # Both enforce the same rule: the current head's author model cannot
    # approve it. Anything short of an eligible approval returns to review for
    # another model; it never parks the PR in factory:blocked.
    review_gate = review_eligibility(
        pr_number, head, approvers=approvers, model_comments=model_comments
    )
    authorized = head_has_authorized_approval(contributors=contributors, approvers=approvers,
        provenance_complete=provenance_complete, model_cleared=review_gate.cleared_agents)
    authorized, approvers, review_gate = _serial.board_approval(
        _outside_approval, REPO, pr_number, head, repo_fetch, authorized, approvers, review_gate,
        approval_state)
    if in_review and not (authorized and review_gate.eligible):
        return {"pr": pr_number, "status": "skipped"}
    if not authorized:
        replace_factory_labels(pr_number, "factory:unowned", "factory:review")
        return {"pr": pr_number, "status": "review", "head": head}
    if not review_gate.eligible:
        replace_factory_labels(pr_number, "factory:unowned", "factory:review")
        return {
            "pr": pr_number,
            "status": review_gate.status,
            "head": head,
            "reason": review_gate.reason,
        }

    mechanical = mechanical_merge_gate(pr_number, head)
    current_head = str(pr_json(pr_number).get("headRefOid") or "")
    if current_head != head:
        return {"pr": pr_number, "status": "retry-ci", "head": current_head}

    status = classify_ci_reconciliation(
        checks_decision=checks["decision"],
        authorized=True,
        mechanical_decision=mechanical["decision"],
    )
    if status == "ready" and not factory_formal_post.ensure(SimpleNamespace(**globals()), pr_number, head, approvers):
        status = "approved-awaiting-formal"
    elif status == "ready":
        replace_factory_labels(pr_number, "factory:unowned", "factory:ready")
        try:
            set_review_approval_visibility(pr_number, head)
        except RuntimeError as exc:
            print(f"PR #{pr_number}: approved label sync unavailable: {exc}", file=sys.stderr)
    elif status == "changes-requested":
        persist_repair_handoff(
            pr_number=pr_number,
            findings=str(mechanical["reason"]),
            reviewer="controller",
            note=f"Exact-head mechanical gates failed for {head}; repair is required.",
        )
    return {
        "pr": pr_number,
        "status": status,
        "head": head,
        "reason": mechanical["reason"],
    }


def reconcile_ci() -> list[dict[str, Any]]:
    """Reconcile open CI PRs and review PRs that may still owe CI."""
    results: list[dict[str, Any]] = []
    for pr_number in list_ci_pr_numbers():
        try:
            result = reconcile_ci_pr(pr_number)
        except (RuntimeError, json.JSONDecodeError) as exc:
            result = {"pr": pr_number, "status": "retry-ci", "reason": str(exc)}
            print(json.dumps(result, sort_keys=True), file=sys.stderr)
            raise
        results.append(result)
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
    return results


def _gate_deps():
    return SimpleNamespace(**globals())


def interpret_review_threads(
    nodes: object | None,
    *,
    head: str,
    has_next_page: bool = False,
) -> GateResult:
    return _factory_review_merge_gates.interpret_review_threads(_gate_deps(), nodes, head=head, has_next_page=has_next_page)


def review_thread_query_required(comments: object | None, *, head: str) -> GateResult | None:
    return _factory_review_merge_gates.review_thread_query_required(_gate_deps(), comments, head=head)


def current_head_review_gate(pr_number: int, head: str) -> GateResult:
    return _factory_review_merge_gates.current_head_review_gate(_gate_deps(), pr_number, head)


def poll_mergeable_gate(
    pr_number: int,
    expected_head: str,
    *,
    poll_attempts: int = MERGEABLE_POLL_ATTEMPTS,
    poll_interval: float = MERGEABLE_POLL_INTERVAL_SECONDS,
) -> GateResult:
    return _factory_review_merge_gates.poll_mergeable_gate(_gate_deps(), pr_number, expected_head, poll_attempts=poll_attempts, poll_interval=poll_interval)


def implementation_delivery_gate(
    pr_number: int, expected_head: str, issue_body: str
) -> GateResult:
    return _factory_review_merge_gates.implementation_delivery_gate(_gate_deps(), pr_number, expected_head, issue_body)


def issue_acceptance_gate(pr_number: int, expected_head: str) -> GateResult:
    return _factory_review_merge_gates.issue_acceptance_gate(_gate_deps(), pr_number, expected_head)


def open_native_blockers(issue_number: int) -> list[int]:
    return _factory_review_merge_gates.open_native_blockers(_gate_deps(), issue_number)


def dependency_block_marker(pr_number: int, issue_number: int, blockers: list[int]) -> str:
    return _factory_review_merge_gates.dependency_block_marker(_gate_deps(), pr_number, issue_number, blockers)


def record_dependency_block(
    pr_number: int, issue_number: int, blockers: list[int]
) -> None:
    return _factory_review_merge_gates.record_dependency_block(_gate_deps(), pr_number, issue_number, blockers)


def declared_dependency_gate(pr_number: int) -> GateResult:
    return _factory_review_merge_gates.declared_dependency_gate(_gate_deps(), pr_number)


def mechanical_merge_gate(
    pr_number: int, expected_head: str, *, skip_checks: bool = False
) -> GateResult:
    return _factory_review_merge_gates.mechanical_merge_gate(_gate_deps(), pr_number, expected_head, skip_checks=skip_checks)


def target_owned_by_worker(number: int, worker: str) -> bool:
    return _factory_review_merge_gates.target_owned_by_worker(_gate_deps(), number, worker)


def transition_pr_and_linked_issue(
    *,
    pr_number: int,
    branch: str,
    worker: str,
    pr_stage: str,
    issue_stage: str | None = None,
) -> None:
    return _factory_review_merge_gates.transition_pr_and_linked_issue(_gate_deps(), pr_number=pr_number, branch=branch, worker=worker, pr_stage=pr_stage, issue_stage=issue_stage)


def validate_review_lease(
    pr_number: int, worker: str, pr: dict[str, Any]
) -> dict[str, Any] | None:
    """Authorize the verdict against the worker's live target lease."""
    return _review_lease.validate_review_lease(
        pr_number,
        worker,
        pr,
        labels_of=labels_of,
        is_owned=target_owned_by_worker,
    )


def return_to_review(
    *,
    pr_number: int,
    branch: str,
    worker: str,
    reviewer: str,
    verdict: str,
    excerpt: str,
    note: str,
    status: str,
    head: str,
    producer: str | None,
    marker: str | None = None,
    acceptance_marker: str | None = None,
    stage: str = "factory:review",
    receipt_head: str | None = None,
) -> dict[str, Any]:
    """Record a non-authoritative result and safely release its lease."""
    try:
        post_review_comment(
            pr_number=pr_number,
            marker=marker,
            reviewer=reviewer,
            verdict=verdict,
            excerpt=excerpt,
            note=_review_lease.blocked_note(pr=pr_number, head=receipt_head or head,
                                            reviewer=reviewer, verdict=verdict, status=status, note=note),
            acceptance_marker=acceptance_marker,
        )
    except Exception:
        # Best-effort diagnostic: a failed comment write must not prevent the blocked transition.
        pass
    transition_pr_and_linked_issue(
        pr_number=pr_number,
        branch=branch,
        worker=worker,
        pr_stage=stage,
    )
    return {"status": status, "head": head, "producer": producer}


@comment_snapshot
def handle_review(
    *,
    worker: str,
    pr_number: int,
    verdict: str,
    reviewed_head: str,
    review_log: str | None,
) -> dict[str, Any]:
    """Interpret model review output under controller-owned repository authority."""
    if not FIXED_WORKER_RE.fullmatch(worker):
        raise RuntimeError(f"unsupported fixed-model reviewer: {worker}")
    if verdict not in {"approve", "repair", "reject", "obsolete", "duplicate", "superseded", "delivered"}:
        raise RuntimeError(f"unsupported semantic verdict: {verdict}")
    if not HEAD_RE.fullmatch(reviewed_head):
        raise RuntimeError("reviewed head must be a full lowercase Git SHA")

    pr = pr_json(pr_number)
    lease_result = validate_review_lease(pr_number, worker, pr)
    if lease_result is not None:
        return lease_result
    branch = str(pr.get("headRefName") or "")
    current_head = str(pr.get("headRefOid") or "")
    if not HEAD_RE.fullmatch(current_head):
        raise RuntimeError(f"PR #{pr_number} has an invalid current head")

    producer = producer_worker_from_pr(branch=branch, body=str(pr.get("body") or ""))
    excerpt = review_excerpt(review_log, worker=worker)

    if current_head != reviewed_head:
        approval_state = factory_approval.formal_pr_approval(REPO, pr_number, repo_fetch)
        return _serial.stale_head(
            pr_number=pr_number, branch=branch, worker=worker, excerpt=excerpt,
            current_head=current_head, reviewed_head=reviewed_head,
            producer=producer, return_to_review=return_to_review,
            approved=bool(approval_state and approval_state.get("approved")))
    # Check for self-review first (takes precedence). The declared producer
    # authored every head of its own branch, so the producer is part of the
    # trusted contributor set for this exact head.
    head_comments = review_comment_bodies(pr_number)
    contributors, _ = head_contributor_provenance(
        head_comments, pr=pr_number, head=reviewed_head, producer=producer
    )
    if verdict in {"approve", "reject"}:
        if producer is not None and producer == worker:
            return return_to_review(
                pr_number=pr_number,
                branch=branch,
                worker=worker,
                reviewer=worker,
                verdict="not-ready",
                excerpt=excerpt,
                note=(
                    "Verdict ignored because the reviewer is the producing factory. "
                    "A different factory must independently review this exact head."
                ),
                status="self-review-blocked",
                head=reviewed_head,
                producer=producer,
            )
        if worker in contributors:
            return return_to_review(
                pr_number=pr_number,
                branch=branch,
                worker=worker,
                reviewer=worker,
                verdict="not-ready",
                excerpt=excerpt,
                note=(
                    "Verdict ignored because this worker contributed to the exact head under "
                    "review, so it cannot attest its own code. A worker that authored none of "
                    f"this head must review it; current contributors: {sorted(contributors)}."
                ),
                status="self-review-blocked",
                head=reviewed_head,
                producer=producer,
            )

    # The reviewer's findings decide approve versus repair; its prose never does.
    line = None
    if verdict in line_gate.LINE_VERDICTS:
        line = line_gate.run(SimpleNamespace(**globals()), pr=pr_number, head=reviewed_head,
                             worker=worker, verdict=verdict, review_log=review_log)
        if line.verdict == "failed":
            return return_to_review(
                pr_number=pr_number, branch=branch, worker=worker, reviewer=worker,
                verdict="not-ready", excerpt="", note=line.note, status=line.status,
                head=reviewed_head, producer=producer,
            )
        verdict = line.verdict
        if line.review.blocking or line.review.blockers:
            excerpt = redact_review_text(line.handoff)

    # For approval, require evidence of diff / PR inspection. Failed attempts must
    # not render as APPROVE: that false signal stalls promotion while looking done.
    if verdict == "approve":
        if not DIFF_INSPECTION_RE.search(excerpt):
            return return_to_review(
                pr_number=pr_number,
                branch=branch,
                worker=worker,
                reviewer=worker,
                verdict="not-ready",
                excerpt=excerpt,
                note=(
                    "Approval rejected: no evidence of diff inspection "
                    "(e.g., `gh pr diff`, `git diff`/`git show`, or `gh pr view`). "
                    "The reviewed head must be inspected before a durable approve marker is written."
                ),
                status="diff-inspection-required",
                head=reviewed_head,
                producer=producer,
            )

    # A semantic APPROVE must independently account for every issue criterion.
    # The review log is untrusted; only this controller may attest it, and
    # only for the exact issue revision + PR head it verified.
    accepted_contract_marker: str | None = None
    if verdict == "approve" and not owner_pr_exempt(pr_number, pr):
        issue_number, non_closing = linked_issue_mode_for_pr(
            pr_number, branch, body=str(pr.get("body") or "")
        )
        if issue_number is None:
            return return_to_review(
                pr_number=pr_number, branch=branch, worker=worker,
                reviewer=worker, verdict="not-ready", excerpt=excerpt,
                note="Approval rejected: no authoritative linked issue could be found.",
                status="acceptance-issue-missing", head=reviewed_head, producer=producer,
            )
        issue_object = target_json(issue_number)
        if issue_object.get("state") not in {"open", "closed"}:
            raise RuntimeError("linked issue state unavailable")
        body = issue_object.get("body")
        if not isinstance(body, str):
            raise RuntimeError("linked issue body unavailable")
        implementation = implementation_delivery_gate(
            pr_number, reviewed_head, body
        )
        if implementation["decision"] == "deny" and __import__("factory_approval_guards").approve_deny_should_preserve(pr_number, reviewed_head, formal_head_approval, current_head_review_gate):  # 7448
            return {"status": "approved-delivery-deny-preserved", "head": reviewed_head, "producer": producer, "reason": str(implementation["reason"])}
        if implementation["decision"] != "pass":
            return return_to_review(pr_number=pr_number, branch=branch, worker=worker, reviewer=worker, verdict="not-ready", excerpt=excerpt, note="Approval rejected: " + str(implementation["reason"]), status="implementation-evidence-required", stage=("factory:changes-requested" if implementation["decision"] == "deny" else "factory:review"), head=reviewed_head, producer=producer)
        changed = run_gh(
            ["pr", "diff", str(pr_number), "--repo", REPO, "--name-only"]
        ).stdout.splitlines()
        failures = issue_acceptance.validate(
            review_acceptance_report(review_log, worker=worker),
            issue_number, reviewed_head, body, changed,
            non_closing=non_closing,
        )
        if failures:
            escalate = acceptance_escalation.flag(run_gh, REPO, pr_number, labels_of(pr), True) and acceptance_escalation.escalate(model_comment_bodies(pr_number), pr=pr_number, head=reviewed_head)
            return return_to_review(
                pr_number=pr_number, branch=branch, worker=worker, reviewer=worker, verdict="repair" if escalate else "not-ready",
                excerpt=acceptance_escalation.findings(failures, body) if escalate else excerpt,
                note="Approval rejected: issue acceptance evidence incomplete: " + issue_acceptance.failure_summary(failures),
                marker=acceptance_escalation.marker(pr=pr_number, head=reviewed_head), stage="factory:changes-requested" if escalate else "factory:review",
                status="acceptance-evidence-required", head=reviewed_head, producer=producer)
        accepted_contract_marker = issue_acceptance.marker(issue_number, reviewed_head, body)
        acceptance_escalation.flag(run_gh, REPO, pr_number, labels_of(pr), False)

    if verdict in {"repair", "reject"} and not has_actionable_review_findings(excerpt):
        return return_to_review(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            reviewer=worker,
            verdict="not-ready",
            excerpt="",
            note=(
                "Semantic REPAIR/REJECT did not include an actionable prose diagnosis. "
                "Raw diffs, source code, inspection proof and terminal markers are not "
                "durable repair findings; a fresh independent review is required."
            ),
            status="insufficient-review-findings",
            head=reviewed_head,
            producer=producer,
        )

    marker = review_marker(
        pr=pr_number,
        head=reviewed_head,
        reviewer=worker,
        producer=producer,
        verdict=verdict,
    )

    if verdict == "repair":
        prior_repair_heads = semantic_repair_heads(
            review_comment_bodies(pr_number),
            pr=pr_number,
        )
        if len(prior_repair_heads | {reviewed_head}) > FACTORY_REPAIR_CYCLE_LIMIT:
            # Unattributed PRs are not safe to cancel and recreate, but must
            # not bypass the same repair budget as factory implementations.
            post_review_comment(
                pr_number=pr_number,
                marker=marker,
                reviewer=worker,
                verdict="repair",
                excerpt=excerpt,
                note=(
                    "Semantic repair budget exhausted; PR retained and blocked for "
                    "resolution of the underlying blocker, not another blind repair."
                    if producer is None
                    else "Fourth distinct semantic repair cycle reached. This implementation attempt "
                    "is cancelled; the linked issue is returned for a clean implementation."
                ),
            )
            issue = linked_issue_from_branch(branch)
            if producer is not None and issue is not None:
                strike_marker = (
                    f"<!-- {STRIKE_RESET_MARKER}:issue-{issue}:pr-{pr_number}:"
                    f"excluded-producer-{producer} -->"
                )
                run_gh(["issue", "comment", str(issue), "--repo", REPO, "--body", strike_marker])
            transition_pr_and_linked_issue(
                pr_number=pr_number,
                branch=branch,
                worker=worker,
                pr_stage="factory:blocked",
                issue_stage="factory:blocked" if producer is None else "factory:building",
            )
            if producer is not None:
                run_gh(["pr", "close", str(pr_number), "--repo", REPO])
            return {
                "status": "strike-limit-cancelled" if producer is not None else "strike-limit-blocked",
                "head": reviewed_head,
                "producer": producer,
                "repair_cycles": len(prior_repair_heads | {reviewed_head}),
            }
        persist_repair_handoff(
            pr_number=pr_number,
            findings=excerpt,
            marker=marker,
            reviewer=worker,
            note=(
                f"Semantic blockers remain. Repair cycle "
                f"{len(prior_repair_heads | {reviewed_head})}/{FACTORY_REPAIR_CYCLE_LIMIT}; "
                "the PR is returning to repair."
            ),
            branch=branch,
            worker=worker,
        )
        return {
            "status": "repair",
            "head": reviewed_head,
            "producer": producer,
            "repair_cycles": len(prior_repair_heads | {reviewed_head}),
        }

    if verdict == "reject":
        if not has_actionable_review_findings(excerpt):
            raise RuntimeError("semantic rejection requires durable actionable review findings")
        post_review_comment(
            pr_number=pr_number,
            marker=marker,
            reviewer=worker,
            verdict=verdict,
            excerpt=excerpt,
            note=(
                "The independent reviewer classified this factory PR as unsalvageable. "
                "The linked issue remains available for a clean implementation."
            ),
        )
        transition_pr_and_linked_issue(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            pr_stage="factory:blocked",
            issue_stage="factory:building",
        )
        run_gh(["pr", "close", str(pr_number), "--repo", REPO])
        return {"status": "rejected", "head": reviewed_head, "producer": producer}

    if verdict in {"obsolete", "duplicate", "superseded", "delivered"}:
        if not has_actionable_review_findings(excerpt):
            raise RuntimeError(f"semantic {verdict} requires durable actionable review findings")
        reason_messages = {
            "obsolete": "This PR is obsolete and no longer needed",
            "duplicate": "This PR is a duplicate of other work",
            "superseded": "This PR has been superseded by other changes",
            "delivered": "The changes targeted by this PR are already delivered on main"
        }
        post_review_comment(
            pr_number=pr_number,
            marker=marker,
            reviewer=worker,
            verdict=verdict,
            excerpt=excerpt,
            note=(
                f"The independent reviewer classified this factory PR as {verdict}. "
                f"{reason_messages[verdict]}. "
                "The linked issue remains available for a clean implementation."
            ),
        )
        run_gh(["pr", "close", str(pr_number), "--repo", REPO])
        # Terminal reason marker for future reconciliation.
        terminal_marker = (
            f"<!-- {MARKER_PREFIX}-factory-terminal-state-v1:"
            f"pr-{pr_number}:head-{reviewed_head}:"
            f"verdict-{verdict}:reason-{reason_messages[verdict]} -->"
        )
        target = str(linked_issue_from_branch(branch) or pr_number)
        run_gh(["issue", "comment", target, "--repo", REPO, "--body", terminal_marker])
        return {"status": f"terminal-{verdict}", "head": reviewed_head, "producer": producer,
                "reason": reason_messages[verdict]}

    # A head created by hand or by a local agent has no numbered wrapper
    # contribution record, so establish its exact-head author attestation here
    # from trusted evidence instead of stranding it. This is what makes such a
    # head reviewable exactly like a wrapper-pushed one.
    operation = "attest_exact_head_author"
    try:
        attest_exact_head_author(pr_number=pr_number, head=reviewed_head, pr=pr)
        operation = "persist_cross_model_review_marker"
        persist_cross_model_review_marker(
            pr_number=pr_number,
            head=reviewed_head,
            reviewer=worker,
        )
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        # A staged dependency or provenance-write failure is controller
        # infrastructure work, not a reason to run another model against the
        # same approved head. Preserve the approval, fail closed, and leave
        # enough redacted evidence to repair the trusted bundle/write path.
        exc_name = type(exc).__name__
        redacted = redact_review_text(str(exc))
        # Keep exception name and operation outside the limit; retain the
        # tail of the message which has the specific failure details.
        detail_suffix = redacted[-480:] if len(redacted) > 480 else redacted
        detail = f"{exc_name} in {operation}: {detail_suffix}"
        return return_to_review(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            reviewer=worker,
            verdict="not-ready",
            excerpt="",
            note=(
                "Blocked: trusted controller provenance could not be recorded. "
                f"operation={operation}. {detail}. Repair the trusted "
                "controller/roster bundle or GitHub provenance-write access, "
                "then reconcile this exact head. "
                "Do not re-review this unchanged head while the infrastructure "
                "failure remains."
            ),
            status="provenance-infrastructure-blocked",
            head=reviewed_head,
            producer=producer,
            stage="factory:blocked",
        )
    # A semantic approval alone cannot make this head mergeable: the model that
    # authored the current head must not approve it. An unresolved author is
    # only a warning (2026-12-15): recorded approvals count by attestation. A
    # wrong reviewer never strands the PR; it returns to review for another model.
    review_gate = review_eligibility(
        pr_number,
        reviewed_head,
        # This verdict is the approval under evaluation; promotion below
        # re-reads the comment stream for the full approver set.
        approvers={worker},
    )
    if not review_gate.eligible:
        return return_to_review(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            reviewer=worker,
            verdict="not-ready",
            excerpt="",
            note=(
                f"{review_gate.reason} The unchanged head returns to review for an "
                "eligible model; no code change is needed."
            ),
            status=review_gate.status,
            head=reviewed_head,
            producer=producer,
            stage="factory:review",
        )
    if accepted_contract_marker is not None:
        run_gh([
            "issue", "comment", str(pr_number), "--repo", REPO, "--body",
            accepted_contract_marker,
        ])
    mechanical = mechanical_merge_gate(pr_number, reviewed_head)
    latest = pr_json(pr_number)
    latest_head = str(latest.get("headRefOid") or "")
    promoted_comments = review_comment_bodies(pr_number)
    prior_approvers = current_head_approvers(
        promoted_comments,
        pr=pr_number,
        head=reviewed_head,
    )
    contributors, provenance_complete = exact_head_provenance(
        reviewer_comments=promoted_comments,
        model_comments=model_comment_bodies(pr_number),
        pr_number=pr_number,
        head=reviewed_head,
        producer=producer,
    )
    independent = latest_head == reviewed_head and approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        model_cleared=review_gate.cleared_agents,
        reviewer=worker,
        reviewed_head=reviewed_head,
        current_head=latest_head,
        verdict=verdict,
        mechanical_gates_passed=True,
        prior_approvers=prior_approvers,
    )
    if not independent:
        return return_to_review(
            pr_number=pr_number,
            branch=branch,
            worker=worker,
            reviewer=worker,
            verdict="not-ready",
            excerpt="",
            note="No approval of this head is independent of its contributors yet.",
            status="approved-not-ready",
            head=latest_head or reviewed_head,
            receipt_head=reviewed_head,
            producer=producer,
        )
    # Park at factory:ci (semantic approval preserved) when mechanical gates
    # are undecidable or the formal approval has not posted; deny goes to repair.
    defer_status, defer_note, defer_excerpt = "", "", excerpt
    if mechanical["decision"] == "retry":
        defer_status = "approved-deferred"
        defer_excerpt = ""
        defer_note = f"Mechanical gates not yet decidable: {mechanical['reason']}."
    elif mechanical["decision"] != "pass":
        persist_repair_handoff(
            pr_number=pr_number, findings=str(mechanical["reason"]), branch=branch,
            worker=worker, reviewer=worker,
            note="Semantic approval recorded, but exact-head mechanical gates failed. "
                 "The PR is returning to repair.",
        )
        return {"status": "approved-mechanical-failure",
                "head": latest_head or reviewed_head, "producer": producer,
                "mechanical": mechanical}
    elif not formal_head_approval(pr_number, reviewed_head):
        defer_status = "approved-awaiting-formal"
        defer_note = "No formal APPROVED review on this head yet; parked at factory:ci."
    if defer_status:
        result = return_to_review(
            pr_number=pr_number, branch=branch, worker=worker, reviewer=worker,
            verdict=verdict, excerpt=defer_excerpt, note=defer_note,
            status=defer_status, head=latest_head or reviewed_head,
            producer=producer, marker=marker,
            acceptance_marker=accepted_contract_marker, stage="factory:ci",
        )
        result["mechanical"] = mechanical
        return result
    post_review_comment(
        pr_number=pr_number,
        marker=marker,
        reviewer=worker,
        verdict=verdict,
        excerpt=excerpt,
        note="Semantic approval is scoped to this exact reviewed PR head and linked issue revision."
        + (issue_acceptance.deferred_note(body) if accepted_contract_marker else ""),
        acceptance_marker=accepted_contract_marker,
    )
    transition_pr_and_linked_issue(
        pr_number=pr_number,
        branch=branch,
        worker=worker,
        pr_stage="factory:ready",
    )
    # Validated above; strip any legacy approved label (never set one).
    try:
        set_review_approval_visibility(pr_number, reviewed_head)
    except RuntimeError as exc:
        print(f"PR #{pr_number}: approved label sync unavailable: {exc}",
              file=sys.stderr)
    return {
        "status": "ready",
        "head": reviewed_head,
        "producer": producer,
        "mechanical": mechanical,
    }


def _terminal_deps():
    return SimpleNamespace(**globals())


def demote_ready(pr_number: int) -> dict[str, Any]:
    return _factory_review_terminal.demote_ready(_terminal_deps(), pr_number)


def reconcile_terminal_pr(pr_number: int) -> dict[str, Any]:
    return _factory_review_terminal.reconcile_terminal_pr(_terminal_deps(), pr_number)


def authorize_ready(
    pr_number: int,
    expected_head: str | None = None,
    *,
    skip_checks: bool = False,
    demote: bool = True,
) -> dict[str, Any]:
    return _factory_review_terminal.authorize_ready(_terminal_deps(), pr_number, expected_head, skip_checks=skip_checks, demote=demote)


def record_contribution(*, worker: str, pr_number: int, head: str) -> dict[str, Any]:
    return _factory_review_terminal.record_contribution(_terminal_deps(), worker=worker, pr_number=pr_number, head=head)


@comment_snapshot


def main() -> int:
    """Run semantic review controller commands."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    review = subparsers.add_parser("review")
    review.add_argument("--worker", required=True)
    review.add_argument("--pr", type=int, required=True)
    review.add_argument("--reviewed-head", required=True)
    review.add_argument(
        "--verdict",
        choices=("approve", "repair", "reject"),
        required=True,
    )
    review.add_argument("--review-log")

    authorized = subparsers.add_parser("authorized")
    authorized.add_argument("--pr", type=int, required=True)
    authorized.add_argument("--expected-head")
    authorized.add_argument("--skip-checks", action="store_true")
    authorized.add_argument("--no-demote", action="store_true")

    demote = subparsers.add_parser("demote-ready")
    demote.add_argument("--pr", type=int, required=True)

    gates = subparsers.add_parser("gates")
    gates.add_argument("--pr", type=int, required=True)
    gates.add_argument("--expected-head", required=True)

    record = subparsers.add_parser("record-contribution")
    record.add_argument("--worker", required=True)
    record.add_argument("--pr", type=int, required=True)
    record.add_argument("--head", required=True)

    reconcile_provenance_parser = subparsers.add_parser("reconcile-provenance")
    reconcile_provenance_parser.add_argument("--pr", type=int, required=True)
    reconcile_provenance_parser.add_argument("--head")

    subparsers.add_parser("reconcile-ci")
    subparsers.add_parser("reconcile-terminal")

    args = parser.parse_args()
    if args.command == "review":
        result = handle_review(
            worker=args.worker,
            pr_number=args.pr,
            verdict=args.verdict,
            reviewed_head=args.reviewed_head,
            review_log=args.review_log,
        )
    elif args.command == "authorized":
        if args.expected_head is not None and not HEAD_RE.fullmatch(args.expected_head):
            raise RuntimeError("expected head must be a full lowercase Git SHA")
        result = authorize_ready(
            args.pr,
            args.expected_head,
            skip_checks=args.skip_checks,
            demote=not args.no_demote,
        )
    elif args.command == "demote-ready":
        result = demote_ready(args.pr)
    elif args.command == "record-contribution":
        result = record_contribution(
            worker=args.worker,
            pr_number=args.pr,
            head=args.head,
        )
    elif args.command == "reconcile-provenance":
        if args.head is not None and not HEAD_RE.fullmatch(args.head):
            raise RuntimeError("head must be a full lowercase Git SHA")
        result = reconcile_provenance(args.pr, args.head)
    elif args.command == "reconcile-ci":
        result = {"results": reconcile_ci()}
    elif args.command == "reconcile-terminal":
        result = {"results": [reconcile_terminal_pr(args.pr)]}
    else:
        if not HEAD_RE.fullmatch(args.expected_head):
            raise RuntimeError("expected head must be a full lowercase Git SHA")
        result = factory_merge_authority.without_internal(
            factory_merge_authority.evaluate(
                globals(), args.pr, args.expected_head, require_ready=False
            )
        )
    print(json.dumps(result, sort_keys=True))
    return 3 if result.get("status") in line_gate.FAILURE_STATUSES else 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
