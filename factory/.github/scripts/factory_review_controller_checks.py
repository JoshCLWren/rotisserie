"""Pure review-controller interpretation of inspected check evidence."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from typing import Any, Literal, TypedDict

from factory_quick_checks import FULL_CHECK, QUICK_CHECK, full_run_missing

PASSING_CHECK_STATES = {"SUCCESS", "SKIPPED", "NEUTRAL"}
RETRY_CHECK_STATES = {
    "ACTION_REQUIRED",
    "EXPECTED",
    "IN_PROGRESS",
    "PENDING",
    "QUEUED",
    "REQUESTED",
    "WAITING",
}
FAILING_CHECK_STATES = {
    "CANCELLED",
    "ERROR",
    "FAILURE",
    "STALE",
    "STARTUP_FAILURE",
    "TIMED_OUT",
}
NO_REQUIRED_CHECKS_RE = re.compile(r"no checks reported|no required checks", re.IGNORECASE)
NO_REQUIRED_CHECKS_REASON = (
    "no required checks reported at this head; merge is blocked until CI runs and passes"
)

# Reusable factory workflows report on the change's head as
# ``rotisserie / <job>`` (for example the merge drain,
# ``rotisserie / merge-ready``): GitHub names a reusable-workflow job
# ``<caller job> / <called job>``, with spaces around the slash.
# Those are the factory's own jobs, not the change's CI: a drain that fails or
# is still running must never count as the change's failing or pending check,
# or the guard demotes an approved, green change for the drain's own failure.
FACTORY_JOB_CHECK_PREFIX = "rotisserie / "


def is_factory_job_check(name: str) -> bool:
    """Whether a reported check is one of the factory's own reusable-workflow jobs."""
    return name.startswith(FACTORY_JOB_CHECK_PREFIX)


FULL_RUN_ABSENT_REASON = f"{QUICK_CHECK} ran but {FULL_CHECK} has not"
# Only these waits can mean "the picked checks ran, the full run is still owed".
FULL_RUN_OWED_REASONS = frozenset({NO_REQUIRED_CHECKS_REASON, FULL_RUN_ABSENT_REASON})

GateDecision = Literal["pass", "retry", "deny"]


class GateResult(TypedDict):
    decision: GateDecision
    reason: str


def gate_result(decision: GateDecision, reason: str) -> GateResult:
    return {"decision": decision, "reason": reason}


def interpret_required_checks(
    checks: object | None,
    *,
    command_status: int,
    stderr: str,
) -> GateResult:
    """Pure interpretation of `gh pr checks --required --json name,state` output.

    Fail-closed: a head with no reported required checks has not been
    validated, so it can never satisfy the merge gates. Rows are still
    validated, but a factory job (``rotisserie / <job>``) never counts: when a
    name is present it is excluded, and a head whose only required rows are
    factory jobs has no product CI evidence, so it retries like no checks.
    """
    del command_status
    if checks is None:
        if NO_REQUIRED_CHECKS_RE.search(stderr):
            return gate_result("retry", NO_REQUIRED_CHECKS_REASON)
        return gate_result("retry", "required checks could not be determined")
    if not isinstance(checks, list):
        return gate_result("retry", "required check payload was not a list")
    if not checks:
        return gate_result("retry", NO_REQUIRED_CHECKS_REASON)

    states: list[str] = []
    for check in checks:
        if not isinstance(check, dict):
            return gate_result("retry", "required check payload contained an invalid row")
        state = str(check.get("state") or "").upper()
        if not state:
            return gate_result("retry", "required check state was missing")
        if is_factory_job_check(str(check.get("name") or "").strip()):
            continue
        states.append(state)
    if not states:
        return gate_result("retry", NO_REQUIRED_CHECKS_REASON)

    failing = sorted(set(states) & FAILING_CHECK_STATES)
    if failing:
        return gate_result("deny", f"required checks failed: {', '.join(failing)}")
    waiting = sorted(set(states) & RETRY_CHECK_STATES)
    if waiting:
        return gate_result("retry", f"required checks are not terminal: {', '.join(waiting)}")
    unknown = sorted(set(states) - PASSING_CHECK_STATES)
    if unknown:
        return gate_result("retry", f"unknown required check states: {', '.join(unknown)}")
    return gate_result("pass", "all required checks are successful")


def interpret_reported_checks(checks: object | None, *, advisory: set[str]) -> GateResult:
    """Pure interpretation of `gh pr checks --json name,state` (every reported check).

    Branch rules often require one aggregate check while path-filtered
    workflows (for example a Rust build that only runs when Rust files change)
    report beside it without being required. A red non-required check is still
    a real failure at this head, so it denies the merge unless the adopter
    declared that check advisory. A pending one waits. Factory jobs
    (``rotisserie / <job>``) are neither: their rows are validated, then
    excluded from failing and waiting, since the factory's own drain or
    review job on this head is not evidence about the change.
    """
    if not isinstance(checks, list):
        return gate_result("retry", "reported checks could not be determined")
    failing: set[str] = set()
    waiting: set[str] = set()
    names: set[str] = set()
    for check in checks:
        if not isinstance(check, dict):
            return gate_result("retry", "reported check payload contained an invalid row")
        name = str(check.get("name") or "").strip()
        state = str(check.get("state") or "").upper()
        if not name or not state:
            return gate_result("retry", "reported check row was missing its name or state")
        if is_factory_job_check(name):
            continue
        names.add(name)
        if name in advisory or state in PASSING_CHECK_STATES:
            continue
        if state in FAILING_CHECK_STATES:
            failing.add(name)
        else:
            waiting.add(name if state in RETRY_CHECK_STATES else f"{name} ({state})")
    if failing:
        return gate_result("deny", f"checks failed at this head: {', '.join(sorted(failing))}")
    if waiting:
        return gate_result("retry", f"checks are not terminal: {', '.join(sorted(waiting))}")
    if full_run_missing(names):
        # Another required check may be green while only the picked tests ran.
        return gate_result("retry", FULL_RUN_ABSENT_REASON)
    return gate_result("pass", "all reported checks are successful")


def settle_full_run(
    required: GateResult,
    owed: Collection[str],
    read_reported: Callable[[], tuple[bool, Any, object]],
    judge: Callable[[Any], GateResult],
    read_full: Callable[[], str | None],
) -> GateResult:
    """Finish the merge gate, reading a dispatched full run that ``gh`` does not list.

    ``owed`` holds the gate reasons that mean the full run has not reported.
    """
    passed = required["decision"] == "pass"
    if not passed and required["reason"] not in owed:
        return required
    valid, reported, _ = read_reported()
    if not valid:
        return gate_result("retry", "reported checks returned invalid JSON") if passed else required
    gate = judge(reported) if passed else required
    if gate["reason"] not in owed:
        return gate
    full = read_full()
    if full == "SUCCESS":
        return judge([*(reported or []), {"name": FULL_CHECK, "state": full}])
    if full == "FAILURE":
        return gate_result("deny", "required checks failed: CI Summary at the current head")
    return gate_result("retry", "CI Summary is not finished at the current head") if full else gate
