"""Reconcile uncertain dispatcher claim writes, never replay a stale label snapshot."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Literal

import factory_crash
import factory_gh_budget
from factory_work_policy import (BLOCKED_LABELS, FIXED_OWNER_RE, OWNER_RE, STAGE_LABELS,
                                 agent_hold, is_manual_only, item_is_unowned, normalize_target_state)


# Scope single-shot transport to the leased dispatcher assignment only; stale-label
# reconciliation, operator writes, and ordinary reads keep their existing policy.
_claim: ContextVar[tuple[str, int, str] | None] = ContextVar("claim_label_target", default=None)


def write(repo: str, number: int, owner: str, stage: str | None,
          replace: Callable[..., bool]) -> bool:
    ctx = _claim.set((repo, number, owner))
    try:
        return replace(number, owner, stage)
    finally:
        _claim.reset(ctx)


def claim_unavailable(repo: str, number: int, owner: str, target: dict[str, Any]) -> bool:
    """Respect a fresh hold/ownership change between the gate and the writer's own read."""
    if _claim.get() != (repo, number, owner):
        return False
    labels = {v["name"] for v in target.get("labels", [])}
    return (target.get("state", "open") != "open" or not item_is_unowned(labels)
            or bool(labels & (BLOCKED_LABELS | {"ralph-status:done"})))


class UncertainClaimPut(factory_crash.GitHubCallError):
    """A fixed-owner replacement was sent but its acknowledgement was lost."""

    def __init__(self, number: int, owner: str, expected: set[str]) -> None:
        super().__init__(f"unconfirmed GitHub claim label PUT on #{number} for {owner}")
        self.number, self.owner, self.expected = number, owner, frozenset(expected)


def _intent(command: list[str], body: object) -> UncertainClaimPut | None:
    claim = _claim.get()
    if claim is None:
        return None
    repo, number, owner = claim
    expected = ["gh", "api", "--method", "PUT", f"repos/{repo}/issues/{number}/labels", "--input", "-"]
    if command != expected or not isinstance(body, dict):
        return None
    values = body.get("labels")
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        return None
    owners = [v for v in values if OWNER_RE.fullmatch(v)]
    if owners != [owner] or not FIXED_OWNER_RE.fullmatch(owner):
        return None
    return UncertainClaimPut(number, owner, set(values))


def invoke(command: list[str], call: Callable[[], subprocess.CompletedProcess[str]],
           body: object, stdin: str | None) -> subprocess.CompletedProcess[str]:
    """A replayed full-set PUT can erase a new hold or owner. Send claim PUTs once."""
    intent = _intent(command, body)
    if intent is None:
        return factory_crash.gh_with_retry(command, call, stdin=stdin)
    try:
        result = call()
    except subprocess.TimeoutExpired as exc:
        raise intent from exc
    if result.returncode and not factory_crash.GH_FATAL.search(result.stderr or ""):
        if factory_crash.GH_TRANSIENT.search(result.stderr or ""):
            raise intent from factory_crash.GitHubCallError((result.stderr or "").strip())
    return result


def readback(
    intent: UncertainClaimPut, number: int, owner: str,
    read: Callable[[int], dict[str, Any]], fence: Callable[[], bool],
) -> Literal["applied", "absent", "unknown"]:
    """GitHub acknowledges only an exact open target; an unreadable fence is never evidence."""
    if number != intent.number or owner != intent.owner:
        return "unknown"
    try:
        target = read(number)
    except (factory_crash.GitHubCallError, json.JSONDecodeError):
        return "unknown"
    if not isinstance(target, dict) or type(target.get("number")) is not int or target["number"] != number:
        return "unknown"
    labels = target.get("labels")
    if (not isinstance(labels, list)
            or any(not isinstance(v, dict) or not isinstance(v.get("name"), str)
                   or not v["name"] for v in labels)):
        return "unknown"
    if target.get("state") not in ("open", "closed") or "body" not in target:
        return "unknown"
    body = target["body"]
    if body is not None and not isinstance(body, str):
        return "unknown"
    try:
        if not fence():
            return "unknown"
    except (RuntimeError, OSError, ValueError, TypeError):
        return "unknown"
    names = {v["name"] for v in labels}
    if owner not in names:
        # A request still in flight can apply after this read. Only a completed
        # CLI parse failure may classify a non-applied first claim for release.
        cause = intent.__cause__
        if isinstance(cause, factory_crash.GitHubCallError) and str(cause).strip().lower() == "unexpected end of json input":
            return "absent"
        return "unknown"
    if (names == intent.expected and target["state"] == "open" and not agent_hold(names)
            and not names & BLOCKED_LABELS and not is_manual_only(body)):
        return "applied"
    return "unknown"


def replacement(current: list[str], owner: str, stage: str | None) -> list[str]:
    """Derive the full label set from the live target using the existing normalization policy."""
    normalized_owner, normalized_stage = normalize_target_state(set(current), owner)
    final_stage = stage if stage is not None else normalized_stage
    # Availability is only ever re-derived by the label doctor.
    labels = [name for name in current if not OWNER_RE.fullmatch(name) and name not in STAGE_LABELS
              and name not in ("factory", "factory:available")]
    labels.extend(["factory", normalized_owner])
    if final_stage:
        labels.append(final_stage)
    if "ralph-status:in-progress" in current and normalized_owner == "factory:unowned":
        labels.remove("ralph-status:in-progress")
        labels.append("ralph-status:pending")
    return sorted(set(labels))


def run(args: list[str], input_json: object, check: bool, timeout: int) -> str:
    command, stdin = ['gh', *args], None if input_json is None else json.dumps(input_json)
    # The shared guard refuses a bulk read before it spends anything; writes and
    # single-target reads always proceed, so a refused pass keeps its work.
    factory_gh_budget.guard().check(args)
    try:
        proc = invoke(command, lambda: subprocess.run(command, input=stdin, text=True, capture_output=True, check=False, timeout=timeout), input_json, stdin)
    except subprocess.TimeoutExpired as exc:
        factory_gh_budget.guard().record(args)
        raise factory_crash.GitHubCallError(f"{' '.join(command)} timed out") from exc
    factory_gh_budget.guard().record(args)
    if check and proc.returncode:
        # A spent installation quota is one explicit, non-fatal outcome with its
        # reset time. The rejected call did nothing, so no write is replayed.
        spent = factory_gh_budget.detect(proc.stderr)
        if spent is not None:
            raise spent
        raise factory_crash.GitHubCallError(f"{' '.join(command)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout
