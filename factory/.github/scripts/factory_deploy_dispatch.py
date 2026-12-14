#!/usr/bin/env python3
"""Dispatch Deploy Production after a factory auto-merge arming.

Python port of ``factory-dispatch-production-deploy.sh`` for merge paths
implemented in Python: a merge landing under a GITHUB_TOKEN request fires
no push event, so Deploy Production must be dispatched explicitly
(``workflow_dispatch`` is the one event GITHUB_TOKEN may raise). The bash
helper remains the single source for shell paths; this port mirrors its
contract: respect ``FACTORY_DEPLOY_DISPATCH=off``, never supersede a queued
manual redeploy, retry the dispatch three times, and stay non-fatal.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Sequence

GhFn = Callable[[Sequence[str]], str]

_PENDING_MANUAL_JQ = (
    '[.[] | select((.status == "queued" or .status == "pending"'
    ' or .status == "waiting" or .status == "requested")'
    ' and (.displayTitle | startswith("Deploy Production [source=manual]")))] | length'
)


def _default_gh(args: Sequence[str]) -> str:
    proc = subprocess.run(["gh", *args], text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return proc.stdout


def factory_dispatch_production_deploy(repo: str, reason: str, gh: GhFn | None = None) -> bool:
    """Dispatch Deploy Production on ``main`` once; True when dispatched.

    Returns False (without raising) when dispatch is disabled, a manual
    redeploy is already queued, or every attempt failed.
    """
    if os.environ.get("FACTORY_DEPLOY_DISPATCH", "on") == "off":
        return False
    run = gh or _default_gh
    try:
        pending = run(
            [
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                "deploy-production.yml",
                "--event",
                "workflow_dispatch",
                "--limit",
                "20",
                "--json",
                "status,displayTitle",
                "--jq",
                _PENDING_MANUAL_JQ,
            ]
        ).strip()
    except RuntimeError:
        pending = ""
    if pending.isdecimal() and int(pending) > 0:
        return False
    try:
        backoff = float(os.environ.get("FACTORY_DEPLOY_DISPATCH_RETRY_SLEEP", "3"))
    except ValueError:
        backoff = 3.0
    args = [
        "workflow",
        "run",
        "deploy-production.yml",
        "--repo",
        repo,
        "--ref",
        "main",
        "-f",
        "source=factory-merge",
        "-f",
        f"reason={reason}",
    ]
    for attempt in range(1, 4):
        try:
            run(args)
            return True
        except RuntimeError:
            if attempt < 3:
                time.sleep(attempt * backoff)
    return False
