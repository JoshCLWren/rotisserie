"""Maintenance drain: turn off the workflows that start or record factory work.

``pause`` disables the adopter's dispatch, claim and state-writing workflows
and records why in the ``FACTORY_PAUSED`` repository variable and in the factory
store, where jobs on the operator's computer read it. ``resume``
turns back on only the workflows that ``pause`` turned off, so a workflow
the owner had disabled before stays off. Running work is never cancelled.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from types import ModuleType

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    items,
    obj,
    string,
)

VARIABLE = "FACTORY_PAUSED"
WORKFLOWS = {
    "fixed-model-factory-dispatch.yml": "dispatcher",
    "fixed-model-factory-dispatch-recovery.yml": "dispatch recovery",
    "free-model-factory-dispatch.yml": "compatibility dispatcher",
    "fixed-model-factory-roster-successor.yml": "roster successor",
    "rotisserie-label-claim.yml": "label claim",
    "rotisserie-external-claim.yml": "external claim",
    "fixed-model-runtime-observer.yml": "runtime observer",
    "factory-check-projection.yml": "check projection",
    "factory-status-pages.yml": "status pages",
    "rotisserie-board.yml": "factory board",
}
CREDENTIALS = (
    "Pausing needs your own GitHub CLI login with the workflow scope "
    "(run: gh auth refresh -s workflow). A GitHub Actions or App token cannot "
    f"turn workflows off and on or write the {VARIABLE} repository variable."
)


class _PauseResponseError(GitHubError):
    """A variable response did not include a text value."""


class PauseCredentialError(RuntimeError):
    """The current GitHub credential cannot pause or resume the factory."""


@dataclass(frozen=True)
class Workflow:
    file: str
    name: str
    workflow_id: int
    state: str


def _files(value: object) -> list[str]:
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def require_owner_login(github: GitHub) -> str:
    try:
        raw = github.gh("api", "-i", "user")
    except GitHubError as exc:
        raise PauseCredentialError(f"{CREDENTIALS} ({exc})") from None
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    scopes: set[str] = set()
    for line in head.splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-oauth-scopes":
            scopes = {scope.strip() for scope in value.split(",") if scope.strip()}
    if "workflow" not in scopes:
        raise PauseCredentialError(CREDENTIALS)
    try:
        return string(obj(json.loads(body)), "login")
    except ValueError:
        return ""


def workflows(github: GitHub) -> dict[str, Workflow]:
    found: dict[str, Workflow] = {}
    for page in range(1, 4):
        rows = items(github.repo_api(f"actions/workflows?per_page=100&page={page}"), "workflows")
        for row in rows:
            file = string(row, "path").rsplit("/", 1)[-1]
            workflow_id = row.get("id")
            if file in WORKFLOWS and isinstance(workflow_id, int):
                found[file] = Workflow(file, WORKFLOWS[file], workflow_id, string(row, "state"))
        if len(rows) < 100:
            break
    return found


def _read(github: GitHub, *, strict: bool = False) -> dict[str, object] | None:
    """Read the pause record; mutators require a valid record if one exists."""
    try:
        row = obj(github.repo_api(f"actions/variables/{VARIABLE}"))
    except GitHubNotFoundError:
        return None
    value = row.get("value")
    if not isinstance(value, str):
        if not strict:
            return None
        raise _PauseResponseError(f"{VARIABLE} contains invalid JSON; refusing to change workflows")
    try:
        data = json.loads(value)
    except ValueError:
        if not strict:
            return None
        raise GitHubError(
            f"{VARIABLE} contains invalid JSON; refusing to change workflows"
        ) from None
    if not isinstance(data, dict):
        if not strict:
            return None
        raise GitHubError(f"{VARIABLE} is not a pause record; refusing to change workflows")
    return data


def _validate_restore_record(found: dict[str, object]) -> None:
    """Validate the complete format written by pause, not just its targets."""
    since = found.get("since")
    operator = found.get("by")
    reason = found.get("reason")
    if not isinstance(operator, str) or not operator.strip() or not isinstance(reason, str):
        raise PauseCredentialError(
            f"{VARIABLE} has invalid pause metadata; refusing to change workflows"
        )
    try:
        timestamp = datetime.fromisoformat(since) if isinstance(since, str) else None
    except ValueError:
        timestamp = None
    if timestamp is None or timestamp.utcoffset() is None:
        raise PauseCredentialError(
            f"{VARIABLE} has an invalid pause timestamp; refusing to change workflows"
        )
    disabled = found.get("disabled")
    if not isinstance(disabled, list) or any(
        not isinstance(file, str) or file not in WORKFLOWS for file in disabled
    ):
        raise PauseCredentialError(
            f"{VARIABLE} has an invalid workflow list; refusing to change workflows"
        )


def _restore_record(github: GitHub) -> dict[str, object] | None:
    """Mutators require authoritative, valid restore evidence; never infer it."""
    try:
        found = _read(github, strict=True)
    except GitHubError as exc:
        raise PauseCredentialError(f"Cannot read {VARIABLE}: {exc}") from None
    if found is not None:
        _validate_restore_record(found)
    return found


def record(github: GitHub) -> dict[str, object] | None:
    try:
        return _read(github)
    except GitHubError:
        return None


def observe(github: GitHub) -> tuple[dict[str, object] | None, bool]:
    """Return display-only pause evidence and whether the state is uncertain."""
    try:
        found = _read(github, strict=True)
        if found is None:
            return None, False
        # Older status records carried only reason and time. Accept these for
        # display, never as authority for restoring workflow settings.
        if "by" in found or "disabled" in found:
            _validate_restore_record(found)
        else:
            since = found.get("since")
            reason = found.get("reason")
            timestamp = datetime.fromisoformat(since) if isinstance(since, str) else None
            if timestamp is None or timestamp.utcoffset() is None or not isinstance(reason, str):
                raise ValueError("incomplete display metadata")
        return found, False
    except _PauseResponseError:
        # A malformed response envelope proves no record contents. Report
        # uncertainty directly rather than adding another inventory request.
        return None, True
    except GitHubError, PauseCredentialError, ValueError:
        # A missing record is distinct from one we could not read or validate.
        pass
    try:
        dispatcher = workflows(github).get("fixed-model-factory-dispatch.yml")
    except GitHubError:
        return None, True
    if dispatcher is not None and dispatcher.state.startswith("disabled"):
        return (
            {"since": "", "reason": "the dispatcher workflow is turned off", "disabled": []},
            False,
        )
    return None, True


def state(github: GitHub) -> dict[str, object] | None:
    """Compatibility view: return only proven pause metadata."""
    return observe(github)[0]


def _store_problem(change: Callable[[ModuleType], object]) -> str:
    """Write the pause to the factory store, which jobs on this computer read."""
    try:
        change(runtime.module("factory_turso_cursors"))
    except Exception as exc:  # the caller must say so: local jobs would not see the change
        return f"{type(exc).__name__}: {exc}"
    return ""


def pause(github: GitHub, *, reason: str, now: datetime) -> dict[str, object]:
    login = require_owner_login(github)
    found = workflows(github)
    previous = _restore_record(github) or {}
    already = _files(previous.get("disabled"))
    active = [row for row in found.values() if row.state == "active"]
    disabled = sorted({*already, *(row.file for row in active)})
    value: dict[str, object] = {
        "since": previous.get("since") or now.isoformat(timespec="seconds"),
        "reason": reason or str(previous.get("reason") or ""),
        "by": login,
        "disabled": disabled,
    }
    _validate_restore_record(value)
    # The store goes first. If jobs on this computer cannot see the pause, change
    # nothing: a pause that stops only GitHub would let them start work.
    problem = _store_problem(
        lambda cursors: cursors.advance(github.repo, cursors.PAUSE, int(now.timestamp()), value)
    )
    if problem:
        return {
            **value,
            "turned_off": [],
            "left_off": [],
            "missing": [],
            "errors": {},
            "store_problem": problem,
            "status": "failed",
        }
    # Then the record: if a disable fails midway, resume still knows every target.
    github.gh("variable", "set", VARIABLE, "--repo", github.repo, "--body", json.dumps(value))
    turned_off: list[str] = []
    errors: dict[str, str] = {}
    for row in active:
        try:
            github.repo_api(f"actions/workflows/{row.workflow_id}/disable", method="PUT")
            turned_off.append(row.file)
        except GitHubError as exc:
            errors[row.file] = str(exc)
    return {
        **value,
        "turned_off": turned_off,
        "left_off": sorted(row.file for row in found.values() if row.file not in disabled),
        "missing": sorted(set(WORKFLOWS) - set(found)),
        "errors": errors,
        "store_problem": problem,
        "status": "partial" if errors else "paused",
    }


def resume(github: GitHub) -> dict[str, object]:
    require_owner_login(github)
    previous = _restore_record(github)
    if previous is None:
        problem = _store_problem(lambda c: c.clear(github.repo, c.PAUSE))
        return {
            "store_problem": problem,
            "recorded": False,
            "paused": {},
            "turned_on": [],
            "names": {},
            "errors": {},
            "status": "partial" if problem else "resumed",
        }
    found = workflows(github)
    targets = sorted(set(_files(previous.get("disabled"))))
    recorded = True
    turned_on: list[str] = []
    errors: dict[str, str] = {}
    for file in targets:
        row = found.get(file)
        if row is None:
            errors[file] = "not installed"
            continue
        if row.state == "active":
            turned_on.append(file)
            continue
        try:
            github.repo_api(f"actions/workflows/{row.workflow_id}/enable", method="PUT")
            turned_on.append(file)
        except GitHubError as exc:
            errors[file] = str(exc)
    problem = "" if errors else _store_problem(lambda c: c.clear(github.repo, c.PAUSE))
    # The record goes last: while jobs here still see a pause, resume can run again.
    if not errors and not problem:
        try:
            github.gh("variable", "delete", VARIABLE, "--repo", github.repo)
        except GitHubNotFoundError:
            pass
    return {
        "store_problem": problem,
        "recorded": recorded,
        "paused": previous or {},
        "turned_on": turned_on,
        "names": {file: WORKFLOWS.get(file, file) for file in turned_on},
        "errors": errors,
        "status": "partial" if errors or problem else "resumed",
    }
