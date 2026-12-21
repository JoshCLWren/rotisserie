"""Shared constants and validation helpers for the control-room contract."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

TARGET = re.compile(r"^(?:issue|pr):[1-9][0-9]*$")
PR = re.compile(r"^pr:[1-9][0-9]*$")
ISSUE = re.compile(r"^issue:[1-9][0-9]*$")
ATTEMPTS = re.compile(r"^[1-6]$")
PROVIDER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
MODEL = re.compile(r"^[a-zA-Z0-9_./:+-]{1,180}$")
SETTING = re.compile(r"^[A-Z][A-Z0-9_]{1,100}$")
INTEGER = re.compile(r"^[0-9]{1,7}$")
REASON = re.compile(r"^[A-Za-z0-9 _.,:;()'/+#-]{0,180}$")
CHECKS = re.compile(r"^(?:pr:[1-9][0-9]*|main)$")
RUN_ID = re.compile(r"^[1-9][0-9]{0,19}$")
RUN_STATUSES = frozenset(  # mirrors service.workflow_runs.STATUSES; loaded standalone
    "completed action_required cancelled failure neutral skipped stale "
    "success timed_out startup_failure in_progress queued requested waiting pending".split()
)
FINGERPRINT = re.compile(r"^[0-9a-f]{6,64}$")
AGENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,38}$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
ACTIONS = frozenset(
    ("advance", "implement", "review", "review-findings", "ci-repair", "merge-conflict")
)
LEVELS = frozenset(("critical", "high", "medium", "low", "none"))
READ_ONLY = frozenset(
    (
        "status",
        "recap",
        "scorecard",
        "burndown",
        "turning",
        "heal",
        "alerts",
        "attempts",
        "splits",
        "parks",
        "report",
        "failures",
        "stats",
        "settings",
        "providers",
        "models",
        "why",
        "outcomes",
        "doctor",
        "leases",
        "checks",
        "review",
        "conflicts",
        "unstick",
        "runs",
        "ci-stats",
        "follow",
        "history",
        "estimate",
        "incident",
        "limits",
        "backoffs",
        "db-usage",
        "migrations",
        "labels",
        "crashes",
        "ready",
        "board",
        "prs",
        "crash-trace",
        "store",
        "schema",
        "assigned",
        "outcome",
        "watch",
    )
)
# Served on GitHub Pages from the published snapshot without sign-in.
PUBLIC_READS = frozenset(("status", "report", "doctor", "outcomes", "db-usage", "crashes", "ready"))
# Need a live evaluation: the hosted page runs them in the read-only workflow.
LIVE_READS = READ_ONLY - PUBLIC_READS
# These live reads have a separately labeled published-history fallback.
HISTORY_FALLBACK_READS = frozenset(("providers", "models", "stats"))
WRITE_OPERATIONS = frozenset(
    (
        "run",
        "cancel",
        "prioritize",
        "sync",
        "unstick",
        "settings",
        "provider_switch",
        "model_switch",
        "incident_start",
        "incident_stop",
        "doctor_fix",
        "release_expired",
        "claim",
        "finish",
        "labels",
        "estimate_neon",
        "close",
        "reopen",
        "approve",
        "backoffs_reset",
        "allow_self_review",
        "store_selftest",
        "store_export",
        "store_migrate",
        "schema_apply",
        "assign",
        "health_reset",
    )
)
MAX_BODY = 4096
MAX_BATCH = 8


class InvalidRequest(ValueError):
    """The browser submitted a command outside the supported UI contract."""


def _string(data: Mapping[str, Any], name: str, *, required: bool = False) -> str:
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > 180:
        raise InvalidRequest(f"Invalid {name}")
    if required and not value:
        raise InvalidRequest(f"Missing {name}")
    return value


def _match(value: str, pattern: re.Pattern[str], name: str) -> str:
    if not pattern.fullmatch(value):
        raise InvalidRequest(f"Invalid {name}")
    return value


def _flag(data: Mapping[str, Any], name: str) -> bool:
    value = data.get(name, False)
    if not isinstance(value, bool):
        raise InvalidRequest(f"Invalid {name}")
    return value
