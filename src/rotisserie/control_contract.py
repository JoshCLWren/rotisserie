"""The one command contract shared by the local and hosted control rooms.

The local web server, the GitHub operator workflows and the hosted page build
all read these tables, so their allowlists cannot drift. Requests are strict,
bounded command specifications, never shell input. Standard library only: the
Pages build loads this file by path without installing Rotisserie.
"""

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
_READ_PARAMETERS = {
    "models": {"provider"},
    "why": {"target"},
    "labels": {"target"},
    "checks": {"target"},
    "review": {"target"},
    "conflicts": {"target"},
    "runs": {"target", "since", "status", "limit", "workflow"},
    "ci-stats": {"since", "limit", "workflow"},
    "history": {"target"},
    "estimate": {"target", "sample", "run"},
    "follow": {"target"},
    "report": {"since"},
    "prs": {"since"},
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
        if target:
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
    ):
        defaults = {
            "failures": "10h",
            "heal": "24h",
            "crashes": "6h",
            "attempts": "24h",
            "prs": "24h",
            "scorecard": "24h",
        }
        default = {**defaults, "splits": "3d"}.get(name, "12h")
        since = _string(query, "since") or default
        args.extend(("--since", _match(since, re.compile(r"^[0-9]{1,3}[hd]$"), "since")))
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


def _run(data: Mapping[str, Any]) -> list[str]:
    provider = _match(_string(data, "provider", required=True), PROVIDER, "provider")
    model = _match(_string(data, "model") or "auto", MODEL, "model")
    args = ["run", provider, model, "--no-wait", "--yes"]
    target = _string(data, "target")
    action = _string(data, "action") or "advance"
    if action not in ACTIONS:
        raise InvalidRequest("Invalid action")
    if target:
        args.extend(("--target", _match(target, TARGET, "target")))
    if action != "advance":
        if not target or not target.startswith("pr:"):
            raise InvalidRequest("A specific pull request is required for this action")
        args.extend(("--action", action))
    if _flag(data, "force"):
        args.append("--force")
    if _flag(data, "exact"):
        if model == "auto":
            raise InvalidRequest("An exact pin needs a model, not auto")
        args.append("--exact")
    if _flag(data, "take_over"):
        if not target:
            raise InvalidRequest("Takeover requires an issue or pull request")
        args.append("--take-over")
    slot = data.get("slot")
    if slot not in (None, ""):
        if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= 1000:
            raise InvalidRequest("Invalid worker slot")
        args.extend(("--slot", str(slot)))
    return args


def _switch(name: str, data: Mapping[str, Any]) -> list[str]:
    words = ["enable" if _flag(data, "enabled") else "disable"]
    words.append(_match(_string(data, "provider", required=True), PROVIDER, "provider"))
    if name == "model_switch":
        words.append(_match(_string(data, "model", required=True), MODEL, "model"))
    reason = _match(_string(data, "reason"), REASON, "reason")
    if words[0] == "disable" and not reason.strip():
        raise InvalidRequest("Turning off needs a reason")
    command = "providers" if name == "provider_switch" else "models"
    return [command, *words, f"--reason={reason}"]


def _incident(name: str, data: Mapping[str, Any]) -> list[str]:
    issue = _match(_string(data, "issue", required=True), ISSUE, "issue")
    if name == "incident_stop":
        return ["incident", "stop", issue]
    args = [
        "incident",
        "start",
        issue,
        f"--reason={_match(_string(data, 'reason'), REASON, 'reason')}",
    ]
    attempts = _string(data, "attempts")
    if attempts:
        args.append(f"--attempts={_match(attempts, ATTEMPTS, 'attempts')}")
    return args


def _labels(data: Mapping[str, Any]) -> list[str]:
    mode = _string(data, "mode") or "dry-run"
    flags = {
        "dry-run": [],
        "repair": ["--repair"],
        "delete-legacy": ["--repair", "--delete-legacy"],
    }
    if mode not in flags:
        raise InvalidRequest("Invalid label doctor mode")
    return ["labels", *flags[mode], "--via", "github", "--no-wait"]


def _close(data: Mapping[str, Any]) -> list[str]:
    target = _match(_string(data, "target", required=True), PR, "target")
    reason = _match(_string(data, "reason", required=True), REASON, "reason")
    if not reason.strip():
        raise InvalidRequest("Closing needs a reason")
    args = ["close", target, f"--reason={reason}", "--yes"]
    if _flag(data, "keep_issue"):
        args.append("--keep-issue")
    return args


def _reopen(data: Mapping[str, Any]) -> list[str]:
    target = _match(_string(data, "target", required=True), PR, "target")
    return ["reopen", target, "--yes"]


def _approve(data: Mapping[str, Any]) -> list[str]:
    target = _match(_string(data, "target", required=True), PR, "target")
    model = _match(_string(data, "model", required=True), MODEL, "model")
    note = _string(data, "note") or ""
    if len(note) > MAX_BODY:
        raise InvalidRequest("Approval note is too long")
    args = ["approve", target, f"--model={model}"]
    if note.strip():
        args.append(f"--note={note.strip()}")
    return args


def _assign(data: Mapping[str, Any]) -> list[str]:
    target = _match(_string(data, "target", required=True), TARGET, "target")
    agent = _match(_string(data, "agent", required=True), AGENT, "agent")
    args = ["assign", target, "--agent", agent, "--no-wait"]
    kind = _string(data, "kind")
    if kind:
        if kind not in ACTIONS - {"advance"}:
            raise InvalidRequest("Invalid kind")
        args.append(f"--kind={kind}")
    task = _match(_string(data, "task"), REASON, "task").strip()
    if task:
        args.append(f"--task={task}")
    return args


def write_command(data: Mapping[str, Any]) -> list[str]:
    """Explicit operations map to CLI guards. No arbitrary arguments accepted."""
    name = _string(data, "operation", required=True)
    if name not in WRITE_OPERATIONS:
        raise InvalidRequest("Unknown write operation")
    if name == "run":
        return _run(data)
    if name == "cancel":
        return [
            "cancel",
            _match(_string(data, "target", required=True), TARGET, "target"),
            "--no-wait",
        ]
    if name == "prioritize":
        target = _match(_string(data, "target", required=True), TARGET, "target")
        level = _string(data, "level") or "critical"
        if level not in LEVELS:
            raise InvalidRequest("Invalid priority")
        return ["prioritize", target, "--level", level]
    if name in ("sync", "allow_self_review"):
        command = name.replace("_", "-")
        return [command, _match(_string(data, "target", required=True), PR, "target"), "--yes"]
    if name == "unstick":
        return ["unstick", "--yes"]
    if name == "settings":
        setting = _match(_string(data, "name", required=True), SETTING, "setting")
        return [
            "settings",
            setting,
            _match(_string(data, "value", required=True), INTEGER, "value"),
        ]
    if name in ("provider_switch", "model_switch"):
        return _switch(name, data)
    if name in ("incident_start", "incident_stop"):
        return _incident(name, data)
    if name == "doctor_fix":
        return ["doctor", "--fix"]
    if name == "release_expired":
        return ["leases", "--release-expired"]
    if name == "estimate_neon":
        target = _match(_string(data, "target", required=True), TARGET, "target")
        return ["estimate", target, "--via", "github", "--no-wait"]
    if name in ("claim", "finish"):
        return [name, _match(_string(data, "target", required=True), TARGET, "target"), "--no-wait"]
    if name == "close":
        return _close(data)
    if name == "reopen":
        return _reopen(data)
    if name == "approve":
        return _approve(data)
    if name == "schema_apply":
        return ["schema", "--apply", "--via", "github"]
    if name == "backoffs_reset":
        return ["backoffs", "reset", "--quota-only", "--yes", "--via", "github"]
    if name in ("store_selftest", "store_export"):
        return ["store", name.removeprefix("store_"), "--no-wait"]
    if name == "assign":
        return _assign(data)
    if name == "health_reset":
        model = _match(_string(data, "model", required=True), MODEL, "model")
        args = ["health", "reset", model, "--yes", "--via", "github"]
        source = _string(data, "source")
        if source:
            args.extend(("--source", _match(source, PROVIDER, "source")))
        return args
    if name == "store_migrate":
        dry_run = data.get("dry_run", True)
        if not isinstance(dry_run, bool):
            raise InvalidRequest("Invalid dry_run")
        return ["store", "migrate", "--no-wait", *(["--dry-run"] if dry_run else [])]
    return _labels(data)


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
