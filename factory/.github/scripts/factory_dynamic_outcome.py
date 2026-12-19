#!/usr/bin/env python3
"""Classify live provider-derived worker sessions with the canonical legacy rules.

The model roster was removed in #5213; the trusted Actions collector now sees
a dynamic slot marker rather than the historical "Factory N locked" marker.
This adapter restores the equivalent metadata before calling the existing
classifier. Only executed provider rejection text can refine its outcome.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

_CLASSIFIER = Path(__file__).with_name("classify-fixed-model-run.py")
_SLOT = re.compile(
    r"Factory (?P<worker>\d+) assigned dynamic provider slot: "
    r"source=(?P<source>\S+) configured=(?P<configured>true|false)", re.I
)
_MODEL = re.compile(
    r"\[factory:(?P<worker>\d+)\]\[source:(?P<source>[^\]\n]+)\]"
    r"\[model:(?P<model>[^\]\n]+)\]"
)
_COOLING = re.compile(
    r"factory catalog: [^\n]+: catalog contained no eligible candidates outside cooldown", re.I
)
_STAMP = r"^(?:\d{4}-\d{2}-\d{2}T\S+Z )?(?:##\[error\])?"
# Executed lines only: the echoed run: script quotes the same text indented.
_CAPACITY = re.compile(
    _STAMP + r"(?P<reason>(?:Kilo catalog: Kilo CLI reported no eligible catalog candidates"
    r"|OpenCode Go unavailable: No zero-cost Go coding models outside cooldown"
    r"|factory catalog: \S+: no eligible catalog candidates available"
    r"|factory failover exhausted: no eligible provider/model combination remains"
    r"|Every available model authored this PR|No reviewer model:"
    # A pinned model the worker's exclusions refuse: no slot broke, the pick was cooling.
    r"|Exact requested model could not be selected"
    # factory_quota_reset.capacity_sentence: an account quota ended same-run failover.
    r"|[A-Za-z][\w.-]* (?:daily|monthly) (?:free allowance|quota) used up; resets at)[^\n]*)$",
    re.M,
)
# The worker's own line after the last candidate: the source's account quota
# is used up and no other eligible provider remained for this run.
_ACCOUNT_EXHAUSTED = (
    r"(?m)^\d{{4}}-\d{{2}}-\d{{2}}T\S+Z \[factory:{worker}\]\[source:{source}\]\[model:[^\]\n]+\] "
    r"FACTORY_CAPACITY_EXHAUSTED: account={source} kind=[a-z_]+ earliest_retry_at=\d+\s*$"
)
_FLEET_FALLBACK = re.compile(_STAMP + r"Factory \d+ lane \S+: [^\n]*; selecting across the eligible fleet$", re.M)


def capacity_reason(log: str) -> str:
    """The last capacity exit, unless a fleet fallback found a model after it."""
    found = list(_CAPACITY.finditer(log))
    if not found or any(m.start() > found[-1].end() for m in _FLEET_FALLBACK.finditer(log)):
        return ""
    return found[-1]["reason"].strip()


_ACCOUNT_CREDITS = re.compile(
    r"add usage credits or subscribe|api key budget (?:limit )?exceeded|insufficient balance or no resource package|please recharge|"
    # Pollinations: OpenCode prints this refusal and still exits 0.
    r"(?:does(?:n't|n\u2019t| not)|do(?:n't|n\u2019t| not)) have enough credits",
    re.I,
)
_MODEL_ACCESS = re.compile(
    r"free tier users do not have access to this model|"
    # NVIDIA lists catalog entries (embedding, CLIP, safety, translation
    # NIMs) whose chat function is absent for this account.
    r"function id \S+ version \S+: specified function .*not found",
    re.I,
)
# A semantic review that ended without an authoritative verdict is the PR's
# work failure (so project_runtime applies the current-commit PR retry backoff),
# never a healthy idle model. The status names come from
# factory-semantic-verdict.sh.
_MISSING_VERDICT = re.compile(
    r"\]\s+semantic_review_(?:missing_verdict|recovery_failed|conflicting_verdict): "
    r"review model did not produce an authoritative terminal verdict for PR #(?P<pr>\d+)\b"
)
# GitHub Actions echoes each step's `env:`/`with:` block as indented
# `NAME: value` lines. They carry trusted history snapshots such as
# FACTORY_CANDIDATE_HEALTH whose stored outcome strings ("provider_throttle",
# "quota") describe earlier runs, never this run's provider response.
_STEP_METADATA = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\S+Z )?"
    r"(?:  +[A-Za-z_][A-Za-z0-9_-]*: [^\n]*|(?:env|with|shell):(?: [^\n]*)?)$"
)


_RETRY_OVERRIDABLE = frozenset({"work_failure", "unknown_failure"})
_PROSE_PROVIDER_CLASSES = frozenset({"provider_throttle", "provider_quota", "model_unavailable"})
_EXIT = re.compile(r"\[factory:(?P<worker>\d+)\](?:\[[^\]\n]+\])*\s+agent exit status (?P<status>\d+) for ")
_ZERO_EXIT_REFUSAL = "agent exited 0 after a provider account refusal"


def _clean_final_exit(execution_log: str, worker: str) -> bool:
    """True when this worker's last agent session exited 0 and was not refused."""
    exits = [m for m in _EXIT.finditer(execution_log) if m["worker"] == worker]
    if not exits or exits[-1]["status"] != "0":
        return False
    return _ZERO_EXIT_REFUSAL not in execution_log[exits[-1].end():]


_OVERRIDABLE_BY_WORKER = frozenset({"work_failure", "no_work", "unknown_failure"})
_WORKER_LABELS = {"success": "HEALTHY / PRODUCTIVE", "no_work": "NO WORK",
                  "work_failure": "WORK FAILURE"}
_FAST_CHECK_NAMES = re.compile(r"(?m)^(?:\S+Z )?factory fast checks failed: (?P<names>.+?) \(log: ")
_SCOPE_REJECTED = re.compile(r"rejecting out-of-scope (?:issue|pr) #\d+ diff before push \((?P<reason>[^)]+)\)")
# Legacy logs predate FACTORY_TERMINAL_OUTCOME; these are the worker's own
# decision lines for the same record_terminal_outcome calls.
_WORKER_DECISIONS = (
    (re.compile(r"^FACTORY_TERMINAL_OUTCOME: class=(?P<cls>[a-z_0-9]+) detail=(?P<detail>.*)$"), "", ""),
    (re.compile(r"^factory_work_result_merged: "), "success", "PR merged at the reviewed head during the review"),
    (re.compile(r"^semantic_review_(?:approved|blocked): submitting (?P<verdict>\w+) semantic verdict"),
     "success", "semantic review submitted its {verdict} verdict"),
    (re.compile(r"^semantic_review_(?:missing_verdict|recovery_failed): review model did not produce"),
     "work_failure", "semantic review ended without an authoritative terminal verdict"),
    (re.compile(r"emitted contradictory semantic markers$"), "work_failure",
     "semantic review emitted contradictory terminal markers"),
    (re.compile(r"^fast checks (?:still )?failed for (?:pr|issue) #\d+"), "work_failure",
     "validation failed before push"),
    (re.compile(r"(?:produced|found|required) no persisted change"), "no_work",
     "the target received no persisted change"),
)


def worker_terminal(execution_log: str, worker: str) -> tuple[str, str] | None:
    """The worker's own last terminal decision, from its [factory:W] lines."""
    line_re = re.compile(
        r"(?m)^(?:\d{4}-\d{2}-\d{2}T\S+Z )?\[factory:" + re.escape(worker)
        + r"\](?:\[[^\]\n]+\])*\s+(?P<msg>[^\n]*)$")
    lines = [m["msg"].rstrip() for m in line_re.finditer(execution_log)]
    for index in range(len(lines) - 1, -1, -1):
        for pattern, cls, detail in _WORKER_DECISIONS:
            match = pattern.search(lines[index])
            if match is None:
                continue
            if not cls:
                return match["cls"], match["detail"]
            if "verdict" in pattern.groupindex:
                if not any(line.startswith("assignment complete") for line in lines[index:]):
                    continue
                detail = detail.format(verdict=match["verdict"])
            reasons = [m["reason"] for line in lines[:index] for m in [_SCOPE_REJECTED.search(line)] if m]
            if cls == "no_work" and reasons:
                return "work_failure", f"the model's diff was rejected before push ({reasons[-1]})"
            recovery = [line.split(": ", 1)[1] for line in lines[:index]
                        if line.startswith("semantic_review_recovery_failed: ")]
            if cls == "work_failure" and recovery:
                detail = f"{detail}; recovery: {recovery[-1]}"
            if pattern.pattern.startswith("^fast checks"):
                names = list(_FAST_CHECK_NAMES.finditer(execution_log))
                if names:
                    detail = f"validation failed: {names[-1]['names']}"
            return cls, detail
    return None


def strip_step_metadata(log: str) -> str:
    """Drop echoed step metadata lines before any evidence matching."""
    return "\n".join(
        line for line in log.splitlines() if not _STEP_METADATA.match(line)
    ) + ("\n" if log.endswith("\n") else "")


def _canonical() -> Any:
    spec = importlib.util.spec_from_file_location("factory_canonical_log_classifier", _CLASSIFIER)
    if spec is None or spec.loader is None:
        raise RuntimeError("canonical factory log classifier unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def classify(log: str) -> dict[str, Any]:
    canonical = _canonical()
    # The runtime model is recovered from the raw log; evidence never is.
    runtime_env = re.search(r"(?m)^.*\bFACTORY_RUNTIME_MODEL:\s*(\S+)", log)
    log = strip_step_metadata(log)
    # The old marker still exists for historical and explicitly pinned jobs.
    if canonical.LOCK_RE.search(log):
        return asdict(canonical.classify(log))
    match = _SLOT.search(log)
    if match is None:
        return asdict(canonical.classify(log))
    worker, source = match["worker"], match["source"]
    configured = match["configured"].lower() == "true"
    # A trusted worker can rotate sources inside one lease. Its terminal
    # classification belongs to the last executed provider/model, never the
    # dispatch-time source or an earlier candidate's log.
    boundary = log.rfind("FACTORY_EXECUTION_CANDIDATE: source=")
    execution_log = log[boundary:] if boundary >= 0 else log
    # The worker logs "checked out <kind> #N" once, *before* the first
    # FACTORY_EXECUTION_CANDIDATE marker. Without it the canonical classifier
    # loses the target: exact-model proof, delivered-PR detection and the
    # per-PR current-commit retry backoff all silently disappear (#5275 regression).
    if boundary >= 0 and not canonical.TARGET_RE.search(execution_log):
        marker = f"[factory:{worker}]"
        target_line = next(
            (line for line in reversed(log[:boundary].splitlines())
             if marker in line and canonical.TARGET_RE.search(line)),
            "",
        )
        if target_line:
            execution_log = target_line + "\n" + execution_log
    model_event = next(
        (event for event in reversed(list(_MODEL.finditer(execution_log)))
         if event["worker"] == worker),
        None,
    )
    if model_event is None:
        if reason := capacity_reason(log):
            return asdict(canonical.Result(
                worker=worker, source=source, configured=configured,
                outcome="NO CAPACITY", outcome_class="no_capacity", detail=reason,
            ))
        if _COOLING.search(log):
            return asdict(canonical.Result(
                worker=worker, source=source, configured=configured,
                outcome="HEALTHY / IDLE", outcome_class="no_work",
                detail="provider catalog has no candidates outside existing cooldown",
            ))
        return asdict(canonical.Result(
            worker=worker, source=source, configured=configured,
            outcome="CONTROL PLANE FAILURE", outcome_class="control_plane_failure",
            detail="dynamic provider slot failed before selecting a model",
        ))
    model = model_event["model"]
    source = model_event["source"]
    runtime_match = re.search(r"FACTORY_EXECUTION_CANDIDATE: source=\S+ model=\S+ runtime=(\S+)", execution_log)
    if runtime_match is None:
        runtime_match = runtime_env
    runtime = runtime_match[1] if runtime_match else f"{source}/{model}"
    lock = (
        f"Factory {worker} locked: source={source} model={model} "
        f"runtime={runtime} minute=:00 scheduler=dynamic configured={str(configured).lower()}\n"
    )
    result = canonical.classify(lock + execution_log)
    clean_exit = _clean_final_exit(execution_log, worker)
    if result.outcome_class in _PROSE_PROVIDER_CLASSES and clean_exit:
        # The final model session exited 0, so it was served. Quota, throttle
        # or missing-model words in its plain-text output are what the agent
        # read or wrote (docs mention quotas and HTTP 429), not a provider
        # response. Classify from the remaining evidence instead of cooling a
        # working model (run 44093346708: a completed review became a throttle).
        filtered = "\n".join(
            line for line in execution_log.splitlines()
            if not any(regex.search(line) for regex in (
                canonical.QUOTA_RE, canonical.RATE_LIMIT_RE, canonical.MODEL_MISSING_RE))
        )
        result = canonical.classify(lock + filtered)
    if result.outcome_class in _OVERRIDABLE_BY_WORKER:
        terminal = worker_terminal(execution_log, worker)
        if terminal and terminal[0] in _WORKER_LABELS:
            result = replace(result, outcome=_WORKER_LABELS[terminal[0]],
                             outcome_class=terminal[0], detail=terminal[1])
    # Account-wide refusal is different from one inaccessible model. Do not
    # turn a failed model into a provider-wide outage or rate limit.
    executed_lines = "\n".join(
        line for line in execution_log.splitlines() if "\x1b[36;1m" not in line
    )
    provider_log = canonical.provider_error_evidence(executed_lines)
    # Historical OpenCode sessions could exit zero on this exact provider refusal.
    legacy_zero_refusal = (
        "the account behind this api key " in provider_log.lower()
        and bool(_MISSING_VERDICT.search(executed_lines))
    )
    if _ACCOUNT_CREDITS.search(provider_log) and (not clean_exit or legacy_zero_refusal):
        result = replace(result, outcome="PROVIDER QUOTA", outcome_class="provider_quota",
                         detail="provider account usage credits or key budget exhausted")
    elif not clean_exit and _MODEL_ACCESS.search(provider_log):
        result = replace(result, outcome="MODEL MISSING", outcome_class="model_unavailable",
                         detail="provider account tier denied this model; other models remain eligible")
    elif (
        result.outcome_class in {"no_work", "unknown_failure"}
        and result.selected_kind == "pr"
        and result.delivery_outcome == "none"
        and any(
            m["pr"] == result.selected_number and f"[factory:{worker}]" in
            executed_lines[executed_lines.rfind("\n", 0, m.start()) + 1:m.start()]
            for m in _MISSING_VERDICT.finditer(executed_lines)
        )
    ):
        result = replace(result, outcome="WORK FAILURE", outcome_class="work_failure",
                         detail="semantic review ended without an authoritative terminal verdict")
    throttled = canonical.provider_retry_outcome(executed_lines)
    if (throttled and result.delivery_outcome == "none"
            and (result.outcome_class in _RETRY_OVERRIDABLE
                 or (result.outcome_class == "no_work" and not clean_exit))):
        result = replace(result, outcome="PROVIDER THROTTLE" if throttled == "provider_throttle"
                         else "PROVIDER QUOTA", outcome_class=throttled,
                         detail="the session's last provider retry was a rate-limit response")
    if (result.outcome_class in {"provider_quota", "provider_throttle"}
            and result.delivery_outcome == "none"
            and re.search(_ACCOUNT_EXHAUSTED.format(worker=worker, source=re.escape(source)),
                          executed_lines)):
        result = replace(result, outcome="NO CAPACITY", outcome_class="no_capacity",
                         detail=capacity_reason(executed_lines) or result.detail)
    return asdict(result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(classify(args.log.read_text(encoding="utf-8", errors="replace")),
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
