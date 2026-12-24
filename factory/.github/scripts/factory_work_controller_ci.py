"""Required-CI evidence phase shared by the work controller's live candidate checks.

Callers supply repository-scoped reads. This module classifies their evidence;
it cannot reserve a worker, alter a label, dispatch a job or merge a change.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from factory_quick_checks import REVIEW_READY
from factory_work_policy import REQUIRED_CHECK_FAILURE_STATES

# Required CI is the scheduler's signal, not work for a model to watch.
# A completed failure takes precedence only after all required checks settle.
REQUIRED_CHECK_PASSING_STATES = frozenset({'SUCCESS', 'NEUTRAL', 'SKIPPED'})


def required_checks_outcome(
    read_checks: Callable[[], str],
    quick_checks_ready: Callable[[], bool] = lambda: False,
    dispatched_full_state: Callable[[], str | None] = lambda: None,
) -> str:
    """Classify required checks on the current PR head: waiting, failed, passed.

    ``dispatched_full_state`` and ``quick_checks_ready`` are asked only when no required check is reported. A
    head whose picked checks alone are green is ``review-ready``: a reviewer
    may take it, and nothing may read it as passed.

    Treat missing, unparseable and unknown evidence as waiting. Never turn a
    partial failure into a model assignment while another required check runs.
    The trusted CI reconciler handles green/failed transitions without models.
    """
    try:
        output = read_checks()
        checks = json.loads(output) if output.strip() else None
    except (RuntimeError, json.JSONDecodeError):
        return 'waiting'
    if checks is None or checks == []:
        full = dispatched_full_state()
        if full:
            return {'SUCCESS': 'passed', 'FAILURE': 'failed'}.get(full, 'waiting')
        return REVIEW_READY if quick_checks_ready() else 'waiting'
    if not isinstance(checks, list):
        return 'waiting'
    states: list[str] = []
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get('state'), str):
            return 'waiting'
        states.append(check['state'].upper())
    terminal = REQUIRED_CHECK_FAILURE_STATES | REQUIRED_CHECK_PASSING_STATES
    if any(state not in terminal for state in states):
        return 'waiting'
    if any(state in REQUIRED_CHECK_FAILURE_STATES for state in states):
        return 'failed'
    return 'passed'


def conflicted_head_without_published_ci(
    read_pr: Callable[[], dict[str, Any]],
    read_runs: Callable[[str], object | None],
) -> bool:
    """Verify a conflict head has no CI still running, rather than hiding running checks.

    GitHub reports no required checks on a conflicted PR, and gh can emit a
    non-JSON 'no checks reported' error, so gh pr checks alone cannot tell
    settled CI from unknown evidence. Only the authoritative check-runs
    endpoint for the current head can make this narrow exception safe. CI that
    already ran (a published CI Summary) settles nothing a merge conflict
    waits on, so only a still-running check holds the repair (#182). This
    does not authorize merging.
    """
    try:
        live = read_pr()
        head = str((live.get('head') or {}).get('sha') or '')
        if (
            str(live.get('state') or '').lower() != 'open'
            or not re.fullmatch(r'[0-9a-f]{40}', head)
            or not (
                live.get('mergeable') is False
                or str(live.get('mergeable_state') or '').upper() == 'DIRTY'
            )
        ):
            return False
        response = read_runs(head)
    except (RuntimeError, ValueError, TypeError, KeyError):
        return False
    if not isinstance(response, dict):
        return False
    runs = response.get('check_runs')
    total = response.get('total_count')
    if (
        not isinstance(runs, list)
        or not isinstance(total, int)
        or total != len(runs)
        or any(not isinstance(run, dict) for run in runs)
    ):
        # Pagination, malformed data or an unavailable read is not evidence
        # that required CI is absent.
        return False
    if any(str(run.get('status') or '').lower() != 'completed' for run in runs):
        # A still-running head check must finish first.
        return False
    return True
