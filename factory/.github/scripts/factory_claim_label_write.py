"""Reconcile uncertain dispatcher claim writes, never replay a stale label snapshot."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any, Literal

import factory_crash
import factory_gh_budget
import factory_recovery_fence as recovery_fence
from factory_adopter import MARKER_PREFIX
from factory_work_policy import (BLOCKED_LABELS, FIXED_OWNER_RE, OWNER_LABEL_RE, OWNER_RE,
                                 STAGE_LABELS, agent_hold, is_manual_only, item_is_unowned,
                                 labels_of, normalize_target_state, owner_of, stage_of)


# Scope single-shot transport to leased assignments and the fenced unstaged-PR
# projection; other stale-label repairs and ordinary reads retain their policy.
_claim: ContextVar[tuple[str, int, str] | None] = ContextVar("claim_label_target", default=None)
_projection: ContextVar[tuple[str, int, frozenset[str]] | None] = ContextVar("projection_label_target", default=None)


def project_once(repo: str, number: int, labels: list[str], send: Callable[[], str]) -> str:
    """Do not replay a full-set projection fenced by a controller operation lease."""
    ctx = _projection.set((repo, number, frozenset(labels)))
    try:
        return send()
    finally:
        _projection.reset(ctx)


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
    """A fenced label-set replacement was sent but its acknowledgement was lost."""

    def __init__(self, number: int, owner: str, expected: set[str]) -> None:
        super().__init__(f"unconfirmed GitHub claim label PUT on #{number} for {owner}")
        self.number, self.owner, self.expected = number, owner, frozenset(expected)


def _intent(command: list[str], body: object) -> UncertainClaimPut | None:
    projection = _projection.get()
    if projection is not None:
        repo, number, names = projection
        expected = ["gh", "api", "--method", "PUT", f"repos/{repo}/issues/{number}/labels", "--input", "-"]
        if command == expected:
            if body != {"labels": sorted(names)}:
                raise ValueError("fenced projection label payload changed")
            return UncertainClaimPut(number, "factory:unowned", set(names))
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
    """A replayed full-set PUT can erase a new hold or owner. Send fenced PUTs once."""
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


def exact_label_names(target: Any, number: int) -> set[str] | None:
    """Validate identity and complete, unambiguous label evidence."""
    if not isinstance(target, dict) or type(target.get("number")) is not int or target["number"] != number:
        return None
    labels = target.get("labels")
    if (not isinstance(labels, list)
            or any(not isinstance(v, dict) or not isinstance(v.get("name"), str)
                   or not v["name"].strip() for v in labels)):
        return None
    names = {v["name"] for v in labels}
    return names if len(names) == len(labels) else None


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
    names = exact_label_names(target, number)
    if names is None:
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


def rollback_once(
    repo: str, number: int, target: dict[str, Any], expected_owner: str | None,
    labels: list[str], read: Callable[[int], dict[str, Any]], fence: Callable[[], bool],
    send: Callable[[], str],
) -> dict[str, Any] | None:
    """Attempt one paired rollback only while the same active claim is proved."""
    names = exact_label_names(target, number)
    if (names is None or expected_owner is None or target.get("state") != "open"
            or {name for name in names if OWNER_LABEL_RE.fullmatch(name)} != {expected_owner}
            or "body" not in target
            or (target["body"] is not None and not isinstance(target["body"], str))
            or agent_hold(names) or is_manual_only(target["body"]) or not fence()):
        return None
    # The live claim cannot provide a cross-service CAS; never replay the
    # full-set PUT, and keep custody on any unknown acknowledgement.
    project_once(repo, number, labels, send)
    observed = read(number)
    if (exact_label_names(observed, number) != set(labels) or observed.get("state") != "open"
            or "body" not in observed or observed["body"] != target["body"] or not fence()):
        return None
    return observed


def project_owner_stage(current: list[str], owner: str, stage: str | None) -> list[str]:
    """Replace only factory owner, stage and availability from the live label set.

    Every other label is carried through verbatim. ``via:`` labels are owned by
    worker assignment and checkpoint publication, which replace older ones with
    the latest assigned provider/model; a transition does not add or normalize them.
    """
    # Availability is only ever re-derived by the label doctor. Every owner is
    # replaced atomically, including factory:claimed: leaving it beside the new
    # owner would make one item look both held and takeable.
    labels = [name for name in current if not OWNER_LABEL_RE.fullmatch(name)
              and name not in STAGE_LABELS and name not in ("factory", "factory:available")]
    labels.extend(["factory", owner])
    if stage:
        labels.append(stage)
    return sorted(set(labels))


def replacement(current: list[str], owner: str, stage: str | None) -> list[str]:
    """Derive the full label set from the live target using the existing normalization policy."""
    normalized_owner, normalized_stage = normalize_target_state(set(current), owner)
    final_stage = stage if stage is not None else normalized_stage
    labels = project_owner_stage(current, normalized_owner, final_stage)
    if "ralph-status:in-progress" in current and normalized_owner == "factory:unowned":
        labels.remove("ralph-status:in-progress")
        labels.append("ralph-status:pending")
    return sorted(set(labels))


BLOCKED_STAGE = "factory:blocked"
# Holds that are never ours to project away: the ralph/terminal blocked labels
# plus the human/security checkpoint holds. A needs-human comment marker is
# checked separately at removal time (see reconcile_blocked_labels).
OTHER_HOLDS = frozenset((BLOCKED_LABELS - {BLOCKED_STAGE}) | {"needs-human", "do-not-merge", "security-review"})
_NEEDS_HUMAN_RE = re.compile(rf"{MARKER_PREFIX}-factory-needs-human-v\d+:")
_GH_TIMEOUT_SECONDS = 120


def blocked_label_projection(
    labels: Collection[str], *, dep_held: bool, manual_only: bool = False
) -> list[str] | None:
    """Exact label set with ``factory:blocked`` projected from dependency state.

    Returns None when the label set must stay untouched: manual-only or
    outside-agent holds, any active owner, any other human/security/terminal
    hold label, or the label already agrees with the dependency state. When
    adding, an existing workflow stage is never clobbered. Every other label
    is preserved exactly.
    """
    current = set(labels)
    if manual_only or agent_hold(current):
        return None
    if owner_of(current) not in (None, "factory:unowned"):
        return None
    if current & OTHER_HOLDS:
        return None
    if dep_held:
        if BLOCKED_STAGE in current or stage_of(current) is not None:
            return None
        return sorted(current | {BLOCKED_STAGE})
    if BLOCKED_STAGE not in current:
        return None
    return sorted(current - {BLOCKED_STAGE})


def _target_bodies(repo: str, number: int) -> dict[str, Any]:
    out = run(["api", f"repos/{repo}/issues/{number}"], None, True, _GH_TIMEOUT_SECONDS)
    parsed = json.loads(out or "{}")
    return parsed if isinstance(parsed, dict) else {}


def _comment_bodies(repo: str, number: int) -> list[str]:
    out = run(
        ["api", "--paginate", "--slurp", f"repos/{repo}/issues/{number}/comments?per_page=100"],
        None, True, _GH_TIMEOUT_SECONDS,
    )
    pages = json.loads(out or "[]")
    comments: list[Any] = pages if isinstance(pages, list) else []
    if comments and isinstance(comments[0], list):  # --slurp wraps each page
        comments = [comment for page in comments if isinstance(page, list) for comment in page]
    return [str(c.get("body") or "") for c in comments if isinstance(c, dict)]


def reconcile_blocked_labels(
    repo: str,
    issues: Iterable[Any],
    graph: Any,
    *,
    fetch_target: Callable[[int], dict[str, Any]] | None = None,
    fetch_comment_bodies: Callable[[int], Iterable[str]] | None = None,
    put_labels: Callable[[int, list[str]], None] | None = None,
    refresh: Callable[[int, dict[str, Any]], None] | None = None,
) -> dict[str, list[int]]:
    """Project ``factory:blocked`` from post-reconcile dependency state.

    ``graph`` is the reconciled ``factory_deps.Graph`` over the same issue
    rows. Only unowned issues are projected, and every candidate is
    re-decided against its live labels/body before any write, through the
    same ``run`` choke point and crash-isolated write wrapper the label
    repair path uses. A removal additionally requires no needs-human
    comment marker (the visibility reconciler's human gate, whose only
    Python-visible trace is the label this projection would remove).
    Returns ``{"released": [...], "applied": [...]}`` issue numbers.

    Freshness invariant: target (label/body) reads stay just-in-time --
    candidate i's target is fetched immediately before its decision and
    any PUT, after candidate i-1's write, exactly as sequential -- so no
    PUT ever replays a prefetched target snapshot, and the fetch-to-PUT
    gap is never longer than sequential's (the only wait inside it, for
    prefetched comments, ends no later than a just-in-time comment read
    would). Only comment reads overlap: they are read-only, never form
    a write payload, and are consumed in issue order; their snapshots
    may predate the decision by the remaining prefetch queue, so a
    needs-human marker posted in that window can be missed -- the one
    freshness delta vs sequential, confined to the removal gate.
    """
    fetch_target = fetch_target or (lambda number: _target_bodies(repo, number))
    fetch_comment_bodies = fetch_comment_bodies or (lambda number: _comment_bodies(repo, number))

    def default_put(number: int, labels: list[str]) -> None:
        run(["api", "--method", "PUT", f"repos/{repo}/issues/{number}/labels", "--input", "-"],
            {"labels": labels}, True, _GH_TIMEOUT_SECONDS)

    injected_writer = put_labels is not None
    put_labels = put_labels or default_put
    # Snapshot screen first (pure). Then, in issue order: just-in-time
    # target read, live re-decision, write. Only comment reads for
    # removal candidates are prefetched (bounded pool, consumed in
    # order); an abort cancels outstanding prefetches instead of
    # draining the pool, so abort latency matches sequential.
    candidates: list[tuple[int, bool]] = []
    for item in issues:
        if not isinstance(item, dict) or type(item.get("number")) is not int:
            continue
        number = int(item["number"])
        dep_held = bool(graph.held(number))
        snapshot = labels_of(item)
        if blocked_label_projection(
            snapshot, dep_held=dep_held, manual_only=is_manual_only(item.get("body"))
        ) is None:
            continue
        candidates.append((number, dep_held))
    released: list[int] = []
    applied: list[int] = []
    if not candidates:
        return {"released": released, "applied": applied}
    removals = sum(1 for _number, dep_held in candidates if not dep_held)
    pool = ThreadPoolExecutor(max_workers=min(6, removals)) if removals else None
    try:
        comment_bodies = (
            {
                index: pool.submit(fetch_comment_bodies, number)
                for index, (number, dep_held) in enumerate(candidates)
                if not dep_held
            }
            if pool is not None
            else {}
        )
        for index, (number, dep_held) in enumerate(candidates):
            target = fetch_target(number)
            live = labels_of(target)
            projected = blocked_label_projection(
                live, dep_held=dep_held, manual_only=is_manual_only(target.get("body")))
            if projected is None:
                continue
            if not dep_held and any(
                _NEEDS_HUMAN_RE.search(b) for b in comment_bodies[index].result()
            ):
                continue

            def write(n=number, names=projected, live_target=target) -> bool:
                if injected_writer:
                    put_labels(n, names)
                else:
                    with recovery_fence.reserve(repo, n) as owns:
                        if not owns() or fetch_target(n) != live_target or not owns():
                            return False
                        put_labels(n, names)
                if refresh is not None:
                    refresh(n, {**live_target, "labels": [{"name": name} for name in names]})
                return True

            if factory_crash.item(f"blocked label #{number}", write) is not True:
                continue
            (applied if dep_held else released).append(number)
            outcome = (
                "applied (dependency held)"
                if dep_held
                else "released (no dependency obligation)"
            )
            print(
                f"[factory-controller] projected {BLOCKED_STAGE} on #{number}: {outcome}",
                file=sys.stderr,
            )
    except BaseException:
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        raise
    if pool is not None:
        pool.shutdown(wait=True)
    return {"released": released, "applied": applied}


def run_result(args: list[str], input_json: object, timeout: int) -> subprocess.CompletedProcess[str]:
    """Keep transport status and stderr for readers that distinguish absence from error."""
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
    return proc


def run(args: list[str], input_json: object, check: bool, timeout: int) -> str:
    proc = run_result(args, input_json, timeout)
    if check and proc.returncode:
        # A spent installation quota is one explicit, non-fatal outcome with its
        # reset time. The rejected call did nothing, so no write is replayed.
        spent = factory_gh_budget.detect(proc.stderr)
        if spent is not None:
            raise spent
        raise factory_crash.GitHubCallError(f"{' '.join(['gh', *args])} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    """Project one owner/stage transition from a live label set for a workflow."""
    parser = argparse.ArgumentParser(description=project_owner_stage.__doc__)
    parser.add_argument("--labels-json", required=True, help="live label names as a JSON array")
    parser.add_argument("--owner", required=True, help="factory owner label to set")
    parser.add_argument("--stage", help="factory stage label to set")
    args = parser.parse_args(argv)
    try:
        current = json.loads(args.labels_json)
    except json.JSONDecodeError as exc:
        parser.error(f"--labels-json is not JSON: {exc}")
    if not isinstance(current, list) or not all(isinstance(name, str) for name in current):
        parser.error("--labels-json must be a JSON array of label names")
    print(json.dumps({"labels": project_owner_stage(current, args.owner, args.stage)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(factory_crash.run(main))
