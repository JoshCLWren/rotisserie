"""``baste drain``: arm every approved pull request for a safe unattended merge.

The ready-merge drain normally needs a worker per pull request: move it to
ready, wait for checks, merge. This service makes that decision once for the
whole open backlog, oldest first. A pull request is armable when its exact
current head is approved by an outside model that did not author it, no repair
verdict stands at that head, it has no merge conflict and no hold label, its
head contains the current base head (a stale base is never armed: auto-merge
would land an unvalidated tree), and its checks are green, waiting, or only
cancelled/missing (re-run first).

Dry run is the default; ``execute`` performs the writes. Reads and writes are
bounded per pull request: a call that does not answer becomes ``unknown`` and
that pull request is skipped with a reason instead of hanging the batch.

Everything here returns plain data: the CLI renders it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from types import ModuleType

from rotisserie.factory_console import runtime, work
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubTimeoutError,
    Obj,
    obj,
    string,
)
from rotisserie.factory_console.service import checks, pr_why, pull_backlog
from rotisserie.factory_console.service.checks import FAILED

ARM = "ARM"
RERUN = "RERUN+ARM"
SKIP = "SKIP"
# Labels that mean "do not land this now", matching the merge guard's holds.
HOLD_LABELS = (
    "factory:blocked",
    "factory:migration-wait",
    "factory:changes-requested",
    "factory:parked",
    "needs-human",
    "do-not-merge",
    "security-review",
    "ralph-status:blocked",
)
# A completed check with one of these conclusions did not really run.
RERUN_CONCLUSIONS = frozenset({"cancelled", "stale", "failure", "timed_out", "startup_failure"})
RUN_URL = re.compile(r"/actions/runs/(\d+)")
MAX_NAMED = 4
LIST_SECONDS = 30.0
PER_PR_SECONDS = 90.0
TOTAL_SECONDS = 120.0
EXECUTE_SECONDS = 120.0


@dataclass(frozen=True)
class CheckState:
    """The latest check run per name at one head, in the four buckets drain reads."""

    read: bool = False
    total: int = 0
    passed: int = 0
    pending: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    cancelled: tuple[str, ...] = ()
    unknown: str = ""
    rerun_ids: tuple[int, ...] = ()

    @property
    def missing(self) -> bool:
        """No check run ran at this head, so there is a latest run to miss."""
        return self.read and self.total == 0 and not self.unknown

    @property
    def rerun(self) -> bool:
        return not self.unknown and (self.missing or bool(self.cancelled))

    def bucket_text(self) -> str:
        if self.unknown:
            return "unknown"
        if not self.read:
            return "-"
        parts = [f"{self.passed} pass"]
        if self.pending:
            parts.append(f"{len(self.pending)} wait")
        if self.cancelled:
            parts.append(f"{len(self.cancelled)} cancel")
        if self.failed:
            parts.append(f"{len(self.failed)} fail")
        if self.missing:
            parts.append("no runs")
        return ", ".join(parts)

    def to_dict(self) -> dict[str, object]:
        return {
            "read": self.read,
            "total": self.total,
            "passed": self.passed,
            "pending": list(self.pending),
            "failed": list(self.failed),
            "cancelled": list(self.cancelled),
            "missing": self.missing,
            "unknown": self.unknown,
            "rerun_ids": list(self.rerun_ids),
            "bucket_text": self.bucket_text(),
        }


@dataclass(frozen=True)
class Candidate:
    """One open pull request and what drain would do with it."""

    pr: int
    title: str
    head: str
    age_hours: float
    labels: tuple[str, ...]
    mergeable: str
    verdict: str
    reason: str
    reason_code: str = ""
    checks: CheckState = CheckState()
    approval_model: str = ""

    @property
    def display(self) -> str:
        return self.verdict if self.verdict != SKIP else f"SKIP-{self.reason_code or 'unknown'}"

    def to_dict(self) -> dict[str, object]:
        return {
            "pr": self.pr,
            "title": self.title,
            "head": self.head,
            "age_hours": self.age_hours,
            "labels": list(self.labels),
            "mergeable": self.mergeable,
            "verdict": self.verdict,
            "verdict_text": self.display,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "checks": self.checks.to_dict(),
            "approval_model": self.approval_model,
        }


@dataclass(frozen=True)
class Plan:
    """Every open pull request with its verdict, plus what could not be read."""

    repo: str
    candidates: tuple[Candidate, ...] = ()
    degraded: tuple[str, ...] = ()
    truncated: bool = False

    @property
    def armable(self) -> tuple[Candidate, ...]:
        return tuple(row for row in self.candidates if row.verdict in (ARM, RERUN))

    def counts(self) -> dict[str, int]:
        return {
            "total": len(self.candidates),
            "arm": sum(1 for row in self.candidates if row.verdict == ARM),
            "rerun": sum(1 for row in self.candidates if row.verdict == RERUN),
            "skip": sum(1 for row in self.candidates if row.verdict == SKIP),
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "counts": self.counts(),
            "candidates": [row.to_dict() for row in self.candidates],
            "degraded": list(self.degraded),
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class Action:
    """One execute-mode result for one pull request."""

    pr: int
    ok: bool
    text: str
    rerun: str = ""
    armed: bool = False
    verified: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "pr": self.pr,
            "ok": self.ok,
            "text": self.text,
            "rerun": self.rerun,
            "armed": self.armed,
            "verified": self.verified,
        }


def _policy() -> ModuleType:
    return runtime.module("factory_work_policy_base")


def owner_of(labels: Iterable[str]) -> str:
    """The factory label holding this pull request: a worker number or local."""
    names = set(labels)
    for label in sorted(names):
        if label == "factory:local" or work.OWNER_LABEL.fullmatch(label):
            return label
    return ""


def hold_label(labels: Iterable[str]) -> str:
    """The first hold label present, in the merge guard's stable order."""
    names = set(labels)
    return next((label for label in HOLD_LABELS if label in names), "")


def armed_labels(labels: Iterable[str]) -> tuple[str, ...]:
    """What an armed pull request carries: factory, ready, unowned, and the rest.

    Stage and owner labels are replaced, never stacked: exactly one owner
    remains (``factory:unowned``). Every other label, including
    ``factory:duplicate``, is preserved.
    """
    policy = _policy()
    kept = {
        label
        for label in labels
        if not policy.OWNER_RE.fullmatch(label) and label not in policy.STAGE_LABELS
    }
    kept -= {"factory:available", "factory:approved"}
    return tuple(sorted(kept | {"factory", "factory:ready", "factory:unowned"}))


def _named(names: Iterable[str]) -> str:
    shown = sorted(names)
    head = ", ".join(shown[:MAX_NAMED])
    extra = len(shown) - MAX_NAMED
    return f"{head} and {extra} more" if extra > 0 else head


def _run_id(row: Obj) -> int:
    for key in ("details_url", "html_url"):
        found = RUN_URL.search(string(row, key))
        if found:
            return int(found.group(1))
    return 0


def check_state(runs: Iterable[Obj]) -> CheckState:
    """Bucket the latest check run per name: pass, wait, fail, cancel."""
    rows = list(runs)
    pending: list[str] = []
    failed: list[str] = []
    cancelled: list[str] = []
    rerun: set[int] = set()
    passed = 0
    for row in rows:
        name = string(row, "name")
        if string(row, "status") != "completed":
            pending.append(name)
            continue
        conclusion = string(row, "conclusion")
        if conclusion in FAILED:
            failed.append(name)
        elif conclusion in ("cancelled", "stale"):
            cancelled.append(name)
            if run := _run_id(row):
                rerun.add(run)
        else:
            passed += 1  # success, neutral and skipped do not hold a merge
    return CheckState(
        read=True,
        total=len(rows),
        passed=passed,
        pending=tuple(sorted(pending)),
        failed=tuple(sorted(failed)),
        cancelled=tuple(sorted(cancelled)),
        rerun_ids=tuple(sorted(rerun)),
    )


def _behind_base(github: GitHub, pull: pull_backlog.Pull) -> tuple[int | None, str]:
    """Commits the pull's base branch has that its head lacks; ``None`` if unreadable."""
    try:
        live = obj(github.repo_api(f"pulls/{pull.number}"))
        base = string(obj(live.get("base")), "ref")
        if not base:
            return None, ""
        behind = obj(github.repo_api(f"compare/{base}...{pull.head}")).get("behind_by")
    except GitHubError:
        return None, ""
    if not isinstance(behind, int) or isinstance(behind, bool):
        return None, base
    return behind, base


def read_checks(github: GitHub, head: str) -> CheckState:
    """The check buckets at ``head``; an unreadable list is ``unknown``, not empty."""
    try:
        return check_state(checks.latest_runs(github, head))
    except GitHubError as exc:
        return CheckState(unknown=f"checks: unknown ({exc})")


def _skip(
    pull: pull_backlog.Pull,
    code: str,
    reason: str,
    *,
    checks_now: CheckState = CheckState(),
    approval_model: str = "",
) -> Candidate:
    return Candidate(
        pr=pull.number,
        title=pull.title,
        head=pull.head,
        age_hours=pull.age_hours,
        labels=pull.labels,
        mergeable=pull.mergeable,
        verdict=SKIP,
        reason=reason,
        reason_code=code,
        checks=checks_now,
        approval_model=approval_model,
    )


def _classify(github: GitHub, pull: pull_backlog.Pull, *, include_owned: bool) -> Candidate:
    """Decide one pull request. Every uncertainty skips with a reason."""
    held = owner_of(pull.labels)
    if held and not include_owned:
        return _skip(
            pull,
            "owned",
            f"{held} holds it; a factory worker owns it (--include-owned arms it anyway)",
        )
    hold = hold_label(pull.labels)
    if hold:
        code = "blocked" if hold in ("factory:blocked", "factory:migration-wait") else "held"
        return _skip(pull, code, f"{hold} holds it; clear the hold first")
    if pull.draft:
        return _skip(pull, "draft", "it is a draft; mark it ready for review")
    if pull.mergeable != "MERGEABLE":
        if pull.mergeable == "CONFLICTING":
            return _skip(pull, "conflict", "it conflicts with its base; merge the base in")
        return _skip(
            pull,
            "mergeable-unknown",
            "GitHub has not said whether it is mergeable; try again shortly",
        )
    if not pull.head:
        return _skip(pull, "head-unknown", "its current head SHA could not be read")

    # Checks are one read; the approval is several. A red head is skipped
    # before the expensive approval read, and the table still shows its checks.
    state = read_checks(github, pull.head)
    if state.unknown:
        return _skip(pull, "checks-unknown", state.unknown, checks_now=state)
    if state.failed:
        return _skip(
            pull,
            "checks-failed",
            f"failed checks: {_named(state.failed)}",
            checks_now=state,
        )

    approval = pr_why.approval_verdict(github, pull.number, carry=False)
    model = str(approval.get("model") or "")
    if approval.get("approved") is not True:
        reason = str(approval.get("reason") or "no approval at this head")
        if "repair" in reason or "changes" in reason:
            code = "repair-verdict"
        elif "authored" in reason:
            code = "self-review"
        else:
            code = "no-approval"
        return _skip(
            pull,
            code,
            f"no approval on the current commit: {reason}",
            checks_now=state,
            approval_model=model,
        )
    # Containment is checked only for approved heads (the reads above already
    # skipped everything else): an armed stale base would land a tree CI never
    # validated, which is how main keeps breaking.
    behind, base = _behind_base(github, pull)
    if behind is None:
        return _skip(
            pull,
            "base-unknown",
            "could not read whether this head contains its base; not arming",
            checks_now=state,
            approval_model=model,
        )
    if behind:
        return _skip(
            pull,
            "behind-main",
            f"head is {behind} commit(s) behind {base}; merge the base in and re-review",
            checks_now=state,
            approval_model=model,
        )
    if state.rerun:
        what = "no check ran" if state.missing else f"{len(state.cancelled)} cancelled check(s)"
        return Candidate(
            pr=pull.number,
            title=pull.title,
            head=pull.head,
            age_hours=pull.age_hours,
            labels=pull.labels,
            mergeable=pull.mergeable,
            verdict=RERUN,
            reason=f"{what} at this head; re-run, then arm (auto-merge waits)",
            checks=state,
            approval_model=model,
        )
    waiting = bool(state.pending)
    return Candidate(
        pr=pull.number,
        title=pull.title,
        head=pull.head,
        age_hours=pull.age_hours,
        labels=pull.labels,
        mergeable=pull.mergeable,
        verdict=ARM,
        reason=(
            f"approved at this head; {len(state.pending)} check(s) still running"
            if waiting
            else "approved at this head; checks are green"
        ),
        checks=state,
        approval_model=model,
    )


def plan(github: GitHub, *, now: datetime, include_owned: bool = False, limit: int = 0) -> Plan:
    """Read every open pull request once, then decide each oldest first.

    ``limit`` above zero evaluates only that many, oldest first, so a big
    backlog stays a bounded read; the rest are left for the next pass.
    """
    try:
        with github.bounded(LIST_SECONDS):
            rows, truncated = pull_backlog.open_pulls(github)
    except GitHubError as exc:
        return Plan(github.repo, degraded=(f"pull requests: unknown ({exc})",))
    pulls = sorted(
        pull_backlog.classify_rows(rows, now=now),
        key=lambda pull: (-pull.age_hours, pull.number),
    )
    if limit > 0:
        pulls = pulls[:limit]
    found: list[Candidate] = []
    # One batch budget on top of the per-PR bound: once it is spent, the rest
    # are reported as skipped instead of stretching the read indefinitely.
    with github.bounded(TOTAL_SECONDS):
        for pull in pulls:
            try:
                with github.bounded(PER_PR_SECONDS):
                    found.append(_classify(github, pull, include_owned=include_owned))
            except GitHubTimeoutError as exc:
                found.append(_skip(pull, "timeout", f"timed out: {exc}"))
            except GitHubError as exc:
                found.append(_skip(pull, "unknown", f"unknown ({exc})"))
    return Plan(github.repo, tuple(found), truncated=truncated)
