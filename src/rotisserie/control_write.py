"""Write-operation builders for the shared control-room contract.

Split from ``control_contract`` (which re-exports ``write_command``) so each
module stays under the file-size cap; imports come from ``control_shared``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rotisserie.control_shared import (
    ACTIONS,
    AGENT,
    ATTEMPTS,
    INTEGER,
    ISSUE,
    LEVELS,
    MAX_BODY,
    MODEL,
    PR,
    PROVIDER,
    REASON,
    SETTING,
    TARGET,
    WRITE_OPERATIONS,
    InvalidRequest,
    _flag,
    _match,
    _string,
)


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
