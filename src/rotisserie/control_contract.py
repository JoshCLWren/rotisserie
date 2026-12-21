"""The one command contract shared by the local and hosted control rooms.

The local web server, the GitHub operator workflows and the hosted page build
all read these tables, so their allowlists cannot drift. Requests are strict,
bounded command specifications, never shell input. Standard library only: the
Pages build loads this package module from the checkout without installing it.

Implementation split (file-size cap): shared constants/helpers live in
``control_shared`` and the write-operation builders in ``control_write``;
both are re-exported here so every importer sees identical names.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from rotisserie.control_shared import (
    ACTIONS,
    AGENT,
    ATTEMPTS,
    CHECKS,
    FINGERPRINT,
    HISTORY_FALLBACK_READS,
    INTEGER,
    ISSUE,
    LEVELS,
    LIVE_READS,
    MAX_BATCH,
    MAX_BODY,
    MODEL,
    PR,
    PROVIDER,
    PUBLIC_READS,
    READ_ONLY,
    REASON,
    REQUEST_ID,
    RUN_ID,
    RUN_STATUSES,
    SETTING,
    TARGET,
    WRITE_OPERATIONS,
    InvalidRequest,
    _match,
    _string,
)
from rotisserie.control_write import write_command

__all__ = [
    "ACTIONS",
    "AGENT",
    "ATTEMPTS",
    "CHECKS",
    "FINGERPRINT",
    "HISTORY_FALLBACK_READS",
    "INTEGER",
    "ISSUE",
    "LEVELS",
    "LIVE_READS",
    "MAX_BATCH",
    "MAX_BODY",
    "MODEL",
    "PR",
    "PROVIDER",
    "PUBLIC_READS",
    "READ_ONLY",
    "REASON",
    "REQUEST_ID",
    "RUN_ID",
    "RUN_STATUSES",
    "SETTING",
    "TARGET",
    "WRITE_OPERATIONS",
    "InvalidRequest",
    "read_batch",
    "read_command",
    "request_id",
    "write_command",
]

_READ_PARAMETERS = {
    "models": {"provider"},
    "why": {"target"},
    "labels": {"target", "projection"},
    "checks": {"target"},
    "review": {"target"},
    "conflicts": {"target"},
    "runs": {"target", "since", "status", "limit", "workflow"},
    "ci-stats": {"since", "limit", "workflow", "event", "branch"},
    "history": {"target"},
    "estimate": {"target", "sample", "run"},
    "follow": {"target"},
    "report": {"since"},
    "burndown": {"since"},
    "prs": {"since", "ready"},
    "recap": {"since"},
    "scorecard": {"since"},
    "heal": {"since"},
    "attempts": {"since"},
    "splits": {"since"},
    "failures": {"since"},
    "stats": {"window"},
    "store": {"mode", "run"},
    "outcome": {"run"},
    "watch": {"run"},
    "crashes": {"since"},
    "crash-trace": {"fingerprint"},
}


def read_command(name: str, query: Mapping[str, str], *, trusted: bool = False) -> list[str]:
    """Build only allowlisted, non-mutating factory commands.

    ``trusted`` is set only inside the read workflow, which holds the factory store
    connection; elsewhere store-only reads go through the trusted workflow.
    """
    if name not in READ_ONLY:
        raise InvalidRequest("Unknown read operation")
    if set(query) - _READ_PARAMETERS.get(name, set()):
        raise InvalidRequest("Unsupported query parameter")
    args = ["crashes"] if name == "crash-trace" else [name]
    if name == "crash-trace":
        fingerprint = _string(query, "fingerprint", required=True)
        args.extend(("--show", _match(fingerprint, FINGERPRINT, "fingerprint")))
    elif name == "models":
        args.append(_match(_string(query, "provider", required=True), PROVIDER, "provider"))
    elif name == "why":
        target = _string(query, "target")
        if target:
            args.append(_match(target, ISSUE, "target"))
    elif name == "labels":
        target = _string(query, "target")
        projection = _string(query, "projection")
        if projection:
            # Only the report is a read; enforce writes labels.
            if projection != "shadow" or target:
                raise InvalidRequest("Only projection=shadow without a target can be read")
            args.extend(("--projection", projection))
        elif target:
            args.append(_match(target, TARGET, "target"))
    elif name == "checks":
        args.append(_match(_string(query, "target", required=True), CHECKS, "target"))
    elif name in ("review", "conflicts"):
        args.append(_match(_string(query, "target", required=True), PR, "target"))
    elif name == "history":
        args.append(_match(_string(query, "target", required=True), TARGET, "target"))
    elif name == "runs":
        target = _string(query, "target")
        if target:
            if set(query) - {"target"}:
                raise InvalidRequest("Runs for one item take no other parameters")
            args.append(_match(target, TARGET, "target"))
        else:
            since = _string(query, "since") or "24h"
            args.extend(("--since", _match(since, re.compile(r"^[0-9]{1,3}[hdm]$"), "since")))
            for key in ("status", "limit", "workflow"):
                value = _string(query, key)
                if not value:
                    continue
                if key == "status" and value not in RUN_STATUSES:
                    raise InvalidRequest("Invalid status")
                if key == "limit" and not 1 <= int(_match(value, INTEGER, key)) <= 100:
                    raise InvalidRequest("Invalid limit")
                if key == "workflow":
                    value = _match(value, PROVIDER, key)
                args.extend((f"--{key}", value))
    elif name == "ci-stats":
        since = _string(query, "since")
        if since:
            args.extend(("--since", _match(since, re.compile(r"^[0-9]{1,3}[hdm]$"), "since")))
        limit = _string(query, "limit")
        if limit:
            if not 1 <= int(_match(limit, INTEGER, "limit")) <= 100:
                raise InvalidRequest("Invalid limit")
            args.extend(("--limit", limit))
        workflow = _string(query, "workflow")
        if workflow:
            args.extend(("--workflow", _match(workflow, PROVIDER, "workflow")))
        event = _string(query, "event")
        if event:
            args.extend(("--event", _match(event, re.compile(r"^[a-z][a-z0-9_]{0,49}$"), "event")))
        branch = _string(query, "branch")
        if branch:
            if ".." in branch:
                raise InvalidRequest("Invalid branch")
            args.extend(
                (
                    "--branch",
                    _match(branch, re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$"), "branch"),
                )
            )
    elif name == "estimate":
        args.append(_match(_string(query, "target", required=True), TARGET, "target"))
        sample = _string(query, "sample")
        if sample:
            args.extend(("--sample", _match(sample, re.compile(r"^[0-9]{2,3}$"), "sample")))
        run = _string(query, "run")
        if run:
            args.extend(("--run", _match(run, RUN_ID, "run")))
    elif name == "follow":
        args.extend((_match(_string(query, "target", required=True), TARGET, "target"), "--once"))
    elif name == "store":
        mode = _string(query, "mode", required=True)
        if mode not in ("selftest", "export", "migrate"):
            raise InvalidRequest("Invalid store mode")
        args.extend((mode, "--run", _match(_string(query, "run", required=True), RUN_ID, "run")))
    elif name in (
        "report",
        "failures",
        "recap",
        "heal",
        "crashes",
        "attempts",
        "splits",
        "prs",
        "scorecard",
        "burndown",
    ):
        defaults = {
            "failures": "10h",
            "heal": "24h",
            "crashes": "6h",
            "attempts": "24h",
            "prs": "24h",
            "scorecard": "24h",
            "burndown": "7d",
        }
        default = {**defaults, "splits": "3d"}.get(name, "12h")
        since = _string(query, "since") or default
        args.extend(("--since", _match(since, re.compile(r"^[0-9]{1,3}[hd]$"), "since")))
        if name == "prs" and _string(query, "ready"):
            if _string(query, "ready") not in ("true", "1"):
                raise InvalidRequest("Invalid ready")
            args.append("--ready")
    elif name == "outcomes":
        args.extend(("--since", "2h", "--limit", "40"))
    elif name == "stats":
        window = _string(query, "window") or "7d"
        if window not in ("24h", "7d"):
            raise InvalidRequest("Invalid window")
        args.extend(("--window", window))
    elif name == "watch":
        args.extend((_match(_string(query, "run", required=True), RUN_ID, "run"), "--decision"))
    elif name == "unstick":
        args.append("--dry-run")
    elif name == "outcome":
        args.append(_match(_string(query, "run", required=True), RUN_ID, "run"))
    elif name in ("backoffs", "leases", "schema") and not trusted:
        args.extend(("--via", "github"))
    return args


def request_id(data: Mapping[str, Any]) -> str:
    """The browser's correlation ID; optional so older callers keep working."""
    value = data.get("request_id", "")
    if value in ("", None):
        return ""
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value):
        raise InvalidRequest("Invalid request_id")
    return value


def read_batch(
    data: Mapping[str, Any], *, trusted: bool = False
) -> list[tuple[str, dict[str, str], list[str]]]:
    """Validate ``{"operation": "read", "reads": [{"name", "query"}, ...]}``."""
    if data.get("operation") != "read":
        raise InvalidRequest("Expected a read request")
    reads = data.get("reads")
    if not isinstance(reads, list) or not 1 <= len(reads) <= MAX_BATCH:
        raise InvalidRequest(f"A read request holds 1 to {MAX_BATCH} reads")
    found: list[tuple[str, dict[str, str], list[str]]] = []
    for item in reads:
        if not isinstance(item, dict):
            raise InvalidRequest("Invalid read")
        name = _string(item, "name", required=True)
        query = item.get("query") or {}
        if not isinstance(query, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in query.items()
        ):
            raise InvalidRequest("Invalid read query")
        found.append((name, dict(query), read_command(name, query, trusted=trusted)))
    return found
