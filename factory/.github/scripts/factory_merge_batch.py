#!/usr/bin/env python3
"""Batch-validate ready merge candidates against one combined main run.

The ready-merge drain used to land one PR per run, so N ready PRs took N
full main-CI cycles. This module instead applies the oldest ready
candidates (bounded) onto main as one synthetic tree, runs product CI once
on that combined tree, and lands candidates sequentially -- each under its
own exact-head CAS -- only while the validated prefix stays green. The
first red candidate stops the batch; nothing past it lands. The
single-candidate path is unchanged (legacy serialized gate, no probe).

Native merge queue evaluation (issue #525, recorded first per safeguards):
GitHub merge queue cannot express the factory gates: (1) admission is
GitHub requirements only -- no ``factory:ready`` filter, no controller
semantic authorization (producer != reviewer over the exact-head
contributor set), and anyone with write access can enqueue or auto-merge;
(2) ``expectedHeadOid`` pins only at enqueue, after which GitHub merges --
the per-merge CAS claim on the exact main SHA becomes unenforceable;
(3) a merge group never requires main itself green, and FIFO order has no
main-repair-lane priority; (4) on failing CI the queue removes the failing
PR and merges later PRs without it (documented), violating stop-on-red;
(5) enabling needs an admin-only protection change plus ``merge_group``
triggers on adopter CI (verified tonight on the adopter: no classic
protection on main, one ruleset requiring only ``CI Summary``, no queue
rule). Native therefore contradicts the binding safeguards; this minimal
custom batch is the fallback they allow.

Preserved verbatim: green-main gate, per-merge exact-head CAS, red-main
routing only to the main-repair lane, per-candidate approval semantics.
Evidence is the CI runs on the exact synthetic SHA; synthetic-tree effects
live in ``factory_merge_probe``, re-exported here for the drain CLI.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import factory_main_health as mh
from factory_merge_probe import (
    Built,
    Candidate,
    ProbeResult,
    _preview_ref,
    batch_step,
    build_synthetic,
    delete_branch,
    dispatch_validation,
    probe_prefix,
    refresh_claim,
)

__all__ = [
    "Built",
    "Candidate",
    "ProbeResult",
    "batch_step",
    "build_synthetic",
    "delete_branch",
    "dispatch_validation",
    "probe_prefix",
    "refresh_claim",
]

REPAIR_LABEL = "main-breakage"
DEFAULT_BATCH_SIZE = 5
MAX_BATCH_SIZE = 10
DEFAULT_TIMEOUT_SECONDS = 3600
MIN_TIMEOUT_SECONDS = 120
MAX_TIMEOUT_SECONDS = 21600
DEFAULT_POLL_SECONDS = 30
DEFAULT_REPAIR_PROBE_LIMIT = 3
MAX_REPAIR_PROBE_LIMIT = 10
TRANSIENT_STATES = frozenset({"pending", "unverified", "timeout", "error"})
VALID_STATES = TRANSIENT_STATES | {"green", "red", "conflict"}


@dataclass(frozen=True)
class BatchPlan:
    batch: list[Candidate]
    reason: str


@dataclass(frozen=True)
class Action:
    kind: Literal["probe", "land"]
    prefix_len: int = 0
    landed_len: int = 0
    stopped_at_pr: int | None = None
    reason: str = ""


# --- pure planning -----------------------------------------------------------


def parse_batch_size(raw: str | None) -> int:
    """Bounded batch size; an unparsable operator value fails closed."""
    if raw is None or not str(raw).strip():
        return DEFAULT_BATCH_SIZE
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValueError(f"invalid FACTORY_DRAIN_BATCH_SIZE: {raw!r}") from None
    if value < 1:
        raise ValueError(f"FACTORY_DRAIN_BATCH_SIZE must be >= 1: {raw!r}")
    return min(value, MAX_BATCH_SIZE)


def parse_timeout(raw: str | None) -> int:
    """Bounded validation poll timeout in seconds (clamped, never unbounded)."""
    if raw is None or not str(raw).strip():
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return max(MIN_TIMEOUT_SECONDS, min(value, MAX_TIMEOUT_SECONDS))


def parse_repair_probe_limit(raw: str | None) -> int:
    """Per-run bound on non-green red-main repair preview probes.

    Unset or invalid values fall back to the default; explicit values are
    clamped so one run can never probe an unbounded ready queue.
    """
    if raw is None or not str(raw).strip():
        return DEFAULT_REPAIR_PROBE_LIMIT
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_REPAIR_PROBE_LIMIT
    return max(1, min(value, MAX_REPAIR_PROBE_LIMIT))


def form_batch(candidates: Sequence[Candidate], main_state: str, batch_size: int) -> BatchPlan:
    """Oldest-ready batch for this main state; input order is never changed.

    A red main admits only the main-repair lane, verbatim. Pending or
    unverified main admits nothing. Green admits every ready candidate.
    """
    ready = list(candidates)
    if main_state == "red":
        ready = [c for c in ready if REPAIR_LABEL in c.labels]
        reason = "red main admits only the main-repair lane"
    elif main_state == "green":
        reason = "green main admits ready candidates"
    else:
        return BatchPlan(batch=[], reason=f"main is {main_state}; merges wait")
    return BatchPlan(batch=ready[:batch_size], reason=reason)


def _read_retained_refs(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """One time-bounded, read-only ref inventory; no Actions lookups."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args], capture_output=True, text=True,
            check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise mh.GitHubError("retained preview ref inventory unavailable") from exc
    if proc.returncode:
        raise mh.GitHubError("retained preview ref inventory failed")
    return proc


def retained_prefix(
    repo_dir: Path, base_sha: str, batch: Sequence[Candidate], *,
    git_fn: Callable[..., subprocess.CompletedProcess[str]] = _read_retained_refs,
) -> int | None:
    """Prefer the oldest exact retained proper prefix without querying Actions.

    A remote ref is only a scheduling hint. probe_prefix still reconstructs
    the exact tree, compares the immutable ref SHA, validates the lease, and
    reads CI on that SHA before any landing. Never trust this inventory as CI.
    """
    if len(batch) < 2:
        return None
    if len(batch) > MAX_BATCH_SIZE:
        raise ValueError("retained prefix inventory exceeds batch limit")
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise ValueError("invalid base SHA")
    if any(not re.fullmatch(r"[0-9a-f]{40}", c.head) for c in batch):
        raise ValueError("invalid candidate head")
    refs = {f"refs/heads/{_preview_ref(base_sha, batch[:n])}": n
            for n in range(1, len(batch))}
    raw = git_fn(repo_dir, "ls-remote", "--heads", "origin", *refs).stdout
    matches: dict[str, int] = {}
    for line in raw.splitlines():
        columns = line.split()
        if (len(columns) != 2 or not re.fullmatch(r"[0-9a-f]{40}", columns[0])
                or columns[1] not in refs or columns[1] in matches):
            raise mh.GitHubError("retained preview ref inventory is malformed")
        matches[columns[1]] = refs[columns[1]]
    return min(matches.values(), default=None)


def next_action(batch: Sequence[Candidate], results: Mapping[int, str], *,
                resume_prefix: int | None = None) -> Action:
    """Next probe or landing decision from the validation results so far.

    A retained proper prefix is probed before widening. Otherwise the full
    combined tree is probed first (the one-validation success path). Only a
    red/conflicting tree falls back to smaller prefix probes. After genuine
    red, land the first verified green prefix without widening. A transient
    verdict lands only the prefix already proven green.
    """
    if resume_prefix is not None:
        if not 1 <= resume_prefix < len(batch):
            raise ValueError("retained prefix must be a proper nonempty prefix")
        # Freeze this drain to the previously started prefix. In particular,
        # a one-PR resumed prefix must be probed even though the normal
        # single-candidate planner delegates CI to the legacy caller.
        batch = batch[:resume_prefix]
    count = len(batch)
    if count == 0:
        return Action("land", landed_len=0, reason="empty batch")
    if count == 1 and resume_prefix is None:
        return Action("land", landed_len=1, reason="single candidate uses the legacy path")
    known = {p: s for p, s in results.items() if 1 <= p <= count and s in VALID_STATES}
    if not known:
        return Action("probe", prefix_len=count)
    full = known.get(count)
    if full == "green":
        reason = ("retained prefix validated green" if resume_prefix is not None
                  else "combined batch validated green")
        return Action("land", landed_len=count, reason=reason)
    if full in TRANSIENT_STATES:
        return Action(
            "land",
            landed_len=0,
            stopped_at_pr=batch[0].pr,
            reason=f"combined validation inconclusive ({full}); retry next drain",
        )
    conflict_at = min((p for p, s in known.items() if s == "conflict"), default=None)
    if conflict_at is not None and known.get(conflict_at - 1) == "green":
        landed = conflict_at - 1
        return Action(
            "land",
            landed_len=landed,
            stopped_at_pr=batch[landed].pr,
            reason=f"candidate #{batch[landed].pr} conflicts with the validated prefix",
        )
    if conflict_at == 1:
        return Action(
            "land",
            landed_len=0,
            stopped_at_pr=batch[0].pr,
            reason=f"candidate #{batch[0].pr} conflicts with main",
        )
    confirmed = 0
    while True:
        nxt = confirmed + 1
        if nxt >= count:
            return Action(
                "land",
                landed_len=count - 1,
                stopped_at_pr=batch[count - 1].pr,
                reason="combined tree is red at the full batch",
            )
        state = known.get(nxt)
        if state is None:
            if conflict_at is not None and conflict_at - 1 > nxt and (conflict_at - 1) not in known:
                return Action("probe", prefix_len=conflict_at - 1)
            return Action("probe", prefix_len=nxt)
        if state == "green":
            if full == "red":
                return Action(
                    "land", landed_len=nxt, stopped_at_pr=batch[nxt].pr,
                    reason="oldest prefix validated green; defer wider batch",
                )
            confirmed = nxt
            continue
        return Action(
            "land",
            landed_len=confirmed,
            stopped_at_pr=batch[confirmed].pr,
            reason=f"prefix validation {state} at candidate #{batch[confirmed].pr}",
        )


# --- CLI (the drain step drives effects; planning decisions stay pure) -------


def _read_candidates(path: Path) -> list[Candidate]:
    text = path.read_text(encoding="utf-8")
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        data = json.loads(stripped)
        rows = data.get("batch", data) if isinstance(data, Mapping) else data
        return [
            Candidate(
                pr=int(row["pr"]),
                head=str(row["head"]),
                labels=tuple(str(x) for x in row.get("labels", [])),
            )
            for row in rows
        ]
    candidates: list[Candidate] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            raise ValueError(f"candidate line needs pr<TAB>head: {line!r}")
        labels = tuple(x for x in parts[2].split(",") if x) if len(parts) > 2 else ()
        candidates.append(Candidate(pr=int(parts[0]), head=parts[1], labels=labels))
    return candidates


def _read_results(path: Path) -> dict[int, str]:
    data = json.loads(path.read_text(encoding="utf-8") or "[]")
    rows = data if isinstance(data, list) else []
    return {
        int(r["prefix_len"]): str(r["state"])
        for r in rows
        if isinstance(r, Mapping) and "prefix_len" in r and "state" in r
    }


def _append_result(path: Path, result: ProbeResult) -> None:
    rows: list[object] = []
    if path.exists() and path.read_text(encoding="utf-8").strip():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        rows = loaded if isinstance(loaded, list) else []
    rows.append({
        "prefix_len": result.prefix_len, "state": result.state, "sha": result.sha,
        "repairable_red": result.repairable_red,
    })
    path.write_text(json.dumps(rows), encoding="utf-8")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--candidates", required=True, type=Path)
    plan.add_argument("--main-state", required=True)
    plan.add_argument("--batch-size", default=None)
    nxt = sub.add_parser("next")
    nxt.add_argument("--batch", required=True, type=Path)
    nxt.add_argument("--results", required=True, type=Path)
    nxt.add_argument("--resume-prefix", type=int, default=None)
    resume = sub.add_parser("retained-prefix")
    resume.add_argument("--dir", required=True, type=Path)
    resume.add_argument("--base", required=True)
    resume.add_argument("--candidates", required=True, type=Path)
    probe = sub.add_parser("probe")
    probe.add_argument("--repo", required=True)
    probe.add_argument("--dir", required=True, type=Path)
    probe.add_argument("--base", required=True)
    probe.add_argument("--candidates", required=True, type=Path)
    probe.add_argument("--prefix-len", required=True, type=int)
    for flag in ("--claim-sha", "--timeout"):
        probe.add_argument(flag, default=None)
    probe.add_argument("--claim-pr", type=int, default=0)
    probe.add_argument("--run-id", default="manual")
    probe.add_argument("--interval", type=float, default=DEFAULT_POLL_SECONDS)
    probe.add_argument("--results", required=True, type=Path)
    step = sub.add_parser("step")
    for flag in ("--repo", "--claim-sha", "--expected-main"):
        step.add_argument(flag, required=True)
    step.add_argument("--pr", type=int, required=True)
    refresh = sub.add_parser("refresh")
    refresh.add_argument("--repo", "--sha", required=True)
    refresh.add_argument("--pr", type=int, required=True)
    limit = sub.add_parser("repair-probe-limit")
    limit.add_argument("--value", default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "plan":
            plan = form_batch(
                _read_candidates(args.candidates),
                args.main_state,
                parse_batch_size(args.batch_size),
            )
            out: object = {
                "batch": [
                    {"pr": c.pr, "head": c.head, "labels": list(c.labels)} for c in plan.batch
                ],
                "reason": plan.reason,
            }
        elif args.command == "retained-prefix":
            out = {"resume_prefix": retained_prefix(
                args.dir, args.base, _read_candidates(args.candidates))}
        elif args.command == "next":
            action = next_action(_read_candidates(args.batch), _read_results(args.results),
                                 resume_prefix=args.resume_prefix)
            out = {
                "action": action.kind,
                "prefix_len": action.prefix_len,
                "landed_prefix_len": action.landed_len,
                "stopped_at_pr": action.stopped_at_pr,
                "reason": action.reason,
            }
        elif args.command == "probe":
            prefix = _read_candidates(args.candidates)[: args.prefix_len]
            try:
                result = probe_prefix(
                    args.dir,
                    args.repo,
                    args.base,
                    prefix,
                    args.run_id,
                    timeout=parse_timeout(args.timeout),
                    interval=args.interval,
                    claim_sha=args.claim_sha,
                    claim_pr=args.claim_pr,
                )
            except Exception as exc:  # fail closed: an errored probe never lands past it
                result = ProbeResult(prefix_len=args.prefix_len, state="error")
                print(f"batch probe failed: {exc}", file=sys.stderr)
            _append_result(args.results, result)
            out = {"prefix_len": result.prefix_len, "state": result.state, "sha": result.sha}
        elif args.command == "step":
            out = batch_step(args.repo, args.claim_sha, args.expected_main, args.pr)
        elif args.command == "repair-probe-limit":
            out = {"limit": parse_repair_probe_limit(args.value)}
        else:
            out = {"refreshed": refresh_claim(args.repo, args.sha, args.pr)}
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"invalid batch input: {exc}", file=sys.stderr)
        return 2
    except mh.GitHubError as exc:
        if args.command == "step":
            print(json.dumps({"allow": False, "reason": f"GitHub unavailable: {exc}"}))
            return 0
        print(f"GitHub unavailable: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
