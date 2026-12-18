#!/usr/bin/env python3
"""Reconcile factory PR auto-merge with factory gates (labels, approval, CI, base).

Arms eligible approved+ready pieces (including unknown checks when required checks
are enforced); disarms/blocks held/failed/conflicting/stale pieces with durable
PR comments. Idempotent under concurrent runs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence

from factory_approval import exact_head_approved as _exact_head_approved
from factory_deploy_dispatch import factory_dispatch_production_deploy

HOLD_LABELS = frozenset({
    "factory:blocked", "factory:migration-wait", "factory:changes-requested", "factory:parked",
    "needs-human", "do-not-merge", "security-review", "ralph-status:blocked",
})

DISABLE_AUTO_MERGE = (
    "mutation($pullRequestId: ID!) {"
    " disablePullRequestAutoMerge(input: {pullRequestId: $pullRequestId})"
    " { clientMutationId } }"
)
ENABLE_AUTO_MERGE = (
    "mutation($pullRequestId: ID!, $mergeMethod: PullRequestMergeMethod!) {"
    " enablePullRequestAutoMerge(input: {pullRequestId: $pullRequestId, mergeMethod: $mergeMethod})"
    " { clientMutationId } }"
)
ACTIVE_OWNER_RE = re.compile(r"^factory:(?:local|[1-9][0-9]*)$")
FAILING_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "error", "stale"})
PASSING_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})

def hold_labels(labels: Iterable[str]) -> list[str]:
    """The hold labels present, sorted for a stable reason string."""
    return sorted(set(labels) & HOLD_LABELS)

def is_factory_pr(labels: Iterable[str], head_ref: str = "") -> bool:
    """Whether this PR belongs to the factory (label or canonical branch)."""
    names = set(labels)
    return (
        "factory" in names
        or any(name.startswith("factory:") for name in names)
        or head_ref.startswith("factory/")
    )

def active_owner_labels(labels: Iterable[str]) -> list[str]:
    """The active owner labels present (a numeric worker or local session)."""
    return sorted(label for label in labels if ACTIVE_OWNER_RE.fullmatch(label))

def auto_merge_disarm_reason(
    labels: Iterable[str], auto_merge: object, head_ref: str = ""
) -> str | None:
    """Why an attached request must be disabled on labels alone (held/not-ready)."""
    if not auto_merge:
        return None
    names = set(labels)
    if not is_factory_pr(names, head_ref):
        return None
    held = hold_labels(names)
    if held:
        return "hold labels present: " + ", ".join(held)
    if "factory:ready" not in names:
        return "factory:ready is not present"
    return None

def interpret_check_runs(rows: Iterable[tuple[str, str]]) -> str:
    """Fold ``(status, conclusion)`` check-run rows into one checks state."""
    runs = list(rows)
    if not runs:
        return "unknown"
    if any(conclusion in FAILING_CONCLUSIONS for _, conclusion in runs):
        return "failed"
    if any(conclusion == "cancelled" for _, conclusion in runs):
        return "cancelled"
    if any(status != "completed" for status, _ in runs):
        return "pending"
    if any(conclusion not in PASSING_CONCLUSIONS for _, conclusion in runs):
        return "failed"
    return "success"

def latest_cancelled_run_id(rows: Iterable[tuple[int, str, str, str]]) -> int | None:
    """Newest workflow run's id when cancelled, else None (rows newest-first)."""
    runs = list(rows)
    return runs[0][0] if runs and runs[0][3] == "cancelled" else None

def auto_merge_arm_decision(
    labels: Iterable[str],
    auto_merge: object,
    head_ref: str = "",
    *,
    mergeable: str = "UNKNOWN",
    approved_at_head: bool | None = None,
    checks: str = "unknown",
    base_contains: bool | None = None,
    required_checks_enforced: bool | None = None,
) -> dict[str, str]:
    """Arm, rerun+arm, drain-land, disarm, or leave one factory piece."""
    del auto_merge
    names = set(labels)
    if not is_factory_pr(names, head_ref):
        return {"action": "leave", "reason": "not a factory pull request"}
    held = hold_labels(names)
    if held:
        return {"action": "disarm", "reason": "hold labels present: " + ", ".join(held)}
    if "factory:ready" not in names:
        return {"action": "disarm", "reason": "factory:ready is not present"}
    owners = active_owner_labels(names)
    if owners:
        return {"action": "disarm", "reason": "active owner label present: " + ", ".join(owners)}
    if "factory:ready" in names and "factory:duplicate" in names:
        return {"action": "disarm", "reason": "contradictory labels: factory:ready and factory:duplicate both present"}
    state = mergeable.upper()
    if state == "CONFLICTING":
        return {"action": "disarm", "reason": "pull request has merge conflicts"}
    if state != "MERGEABLE":
        return {"action": "leave", "reason": f"mergeable state is {state}; not arming"}
    if approved_at_head is False:
        return {"action": "disarm", "reason": "no exact-head approval"}
    if approved_at_head is None:
        return {"action": "leave", "reason": "exact-head approval could not be verified; not arming"}
    if checks == "failed":
        return {"action": "disarm", "reason": "checks failed at this head"}
    if base_contains is False:
        return {"action": "disarm", "reason": "head lacks main; drain merge preview required"}
    if checks == "unknown":
        if required_checks_enforced is True and base_contains is True:
            return {"action": "arm", "reason": "no checks reported yet; required checks enforced; auto waits"}
        if required_checks_enforced is False:
            return {"action": "disarm", "reason": "no checks reported and required checks not enforced"}
        return {"action": "leave", "reason": "no checks reported at this head; not arming"}
    if base_contains is None:
        return {"action": "leave", "reason": "base containment could not be verified; not arming"}
    if checks == "cancelled":
        return {"action": "rerun_and_arm", "reason": "latest run cancelled; rerunning it and arming auto-merge to wait for checks"}
    if checks == "success":
        return {"action": "arm", "reason": "checks succeed; arming auto-merge at the approved head"}
    return {"action": "arm", "reason": "eligible: approved, mergeable, no holds or owner, checks pending; auto waits"}

def _gh(args: Sequence[str]) -> str:
    proc = subprocess.run(["gh", *args], text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return proc.stdout

def compare_contains_base(status: object) -> bool:
    """Whether a compare status proves the base is inside the head.

    ``ahead``/``identical`` contain the base; ``behind``/``diverged`` lack it.
    """
    if status not in {"ahead", "behind", "diverged", "identical"}:
        raise ValueError(f"unexpected compare status: {status!r}")
    return status in {"ahead", "identical"}

def head_contains_main(repo: str, main: str, head: str, gh=_gh) -> bool:
    """Whether the PR head already contains current main."""
    out = gh(["api", f"repos/{repo}/compare/{main}...{head}"])
    payload = json.loads(out) if out.strip() else None
    if not isinstance(payload, dict):
        raise ValueError("compare response must be an object")
    return compare_contains_base(payload.get("status"))

def open_pulls(repo: str, gh=_gh) -> list[dict[str, object]]:
    """Open PRs with the fields the reconcile decision reads, bounded per page."""
    jq = (
        ".[] | {number, node_id, head_ref: .head.ref, head_sha: .head.sha, "
        "base_ref: .base.ref, "
        'labels: [.labels[].name], mergeable: (.mergeable // "UNKNOWN"), '
        "auto_merge: (.auto_merge != null)}"
    )
    out = gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100", "--jq", jq])
    rows: list[dict[str, object]] = []
    for line in out.splitlines():
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("pull request row must be an object")
            rows.append(value)
    return rows

def _disable_auto_merge(node_id: str, gh=_gh) -> bool:
    try:
        gh(["api", "graphql", "-f", f"query={DISABLE_AUTO_MERGE}", "-f", f"pullRequestId={node_id}"])
        return True
    except RuntimeError as exc:
        if re.fullmatch(r"(?:gh: (?:graphql: )?)?(?:pull request )?auto[- ]merge is (?:already disabled|not enabled)(?: for this pull request)?[.!]?(?: \(disablepullrequestautomerge\))?", str(exc).strip(), re.I):
            return False
        raise

def _enable_auto_merge(node_id: str, merge_method: str, gh=_gh) -> bool:
    args = ["api", "graphql", "-f", f"query={ENABLE_AUTO_MERGE}", "-f", f"pullRequestId={node_id}"]
    try:
        gh([*args, "-f", f"mergeMethod={merge_method.upper()}"])
        return True
    except RuntimeError as exc:
        if re.fullmatch(r"(?:gh: (?:graphql: )?)?(?:pull request is already in auto[- ]merge|auto[- ]merge is already enabled)[.!]?(?: \(enablepullrequestautomerge\))?", str(exc).strip(), re.I):
            return False
        raise

def _try_disable(number: int, node_id: str, dry_run: bool, gh, errors: list[dict[str, object]]) -> bool:
    """Disable unless dry-run; False means caller must not record the piece."""
    if dry_run:
        return True
    if not node_id:
        errors.append({"pr": number, "error": "pull request has no node id"})
        return False
    try:
        _disable_auto_merge(node_id, gh=gh)
    except RuntimeError as exc:
        errors.append({"pr": number, "error": str(exc)})
        return False
    return True

def disarm(repo: str, gh=_gh) -> dict[str, object]:
    """Disable attached auto-merge on held or not-ready open factory PRs."""
    disarmed: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    for row in open_pulls(repo, gh=gh):
        labels = row.get("labels")
        reason = auto_merge_disarm_reason([str(x) for x in labels] if isinstance(labels, list) else [],
            row.get("auto_merge"), str(row.get("head_ref") or ""))
        if reason is None:
            continue
        number = int(str(row.get("number")))
        if _try_disable(number, str(row.get("node_id") or ""), False, gh, errors):
            disarmed.append({"pr": number, "reason": reason})
    return {"disarmed": disarmed, "errors": errors}

def _check_run_rows(repo: str, head: str, gh=_gh) -> list[tuple[str, str]]:
    out = gh(["api", f"repos/{repo}/commits/{head}/check-runs?per_page=100", "--jq",
              '.check_runs[] | [.status, (.conclusion // "")] | @tsv'])
    return [(p[0], p[1] if len(p) > 1 else "") for line in out.splitlines() if (p := line.split("\t")) and p[0]]

def _workflow_run_rows(repo: str, head: str, gh=_gh) -> list[tuple[int, str, str, str]]:
    out = gh(["api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=20", "--jq",
              '.workflow_runs[] | [.id, .name, .status, (.conclusion // "")] | @tsv'])
    rows: list[tuple[int, str, str, str]] = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) == 4 and p[0].isdecimal():
            rows.append((int(p[0]), p[1], p[2], p[3]))
    return rows

def _mergeable_state(repo: str, pr: int, gh=_gh) -> str:  # GraphQL computes mergeability
    value = gh(["pr", "view", str(pr), "--repo", repo, "--json", "mergeable", "--jq", ".mergeable"]).strip().upper()
    return value if value not in {"", "NULL"} else "UNKNOWN"

def _summary_lines(result: dict[str, object]) -> list[str]:
    lines = ["", "## Factory auto-merge reconcile", ""]
    for key, title in (("armed", "Armed"), ("rerun_armed", "Rerun + armed"), ("drain_land", "Drain will land"),
                       ("disarmed", "Disarmed"), ("skipped", "Skipped")):
        for row in result.get(key) or []:  # type: ignore[union-attr]
            if isinstance(row, dict):
                lines.append(f"- {title}: #{row.get('pr')} — {row.get('reason')}")
    for row in result.get("errors") or []:  # type: ignore[union-attr]
        if isinstance(row, dict):
            lines.append(f"- Error: #{row.get('pr')} — {row.get('error')}")
    return lines

def _required_checks_enforced(repo: str, branch: str, gh=_gh) -> bool | None:
    """True when protections enforce required checks on *branch*; None if unknown."""
    try:
        out = gh(["api", f"repos/{repo}/branches/{branch}/protection/required_status_checks"])
        p = json.loads(out)
        if not isinstance(p, dict):
            return None
        contexts, checks = p.get("contexts", []), p.get("checks", [])
        if not isinstance(contexts, list) or not isinstance(checks, list): return None
        names = contexts + [c.get("context") if isinstance(c, dict) else None for c in checks]
        if not all(isinstance(n, str) and n.strip() for n in names): return None
        if names:
            return True
    except RuntimeError as exc:
        if "branch not protected" not in str(exc).lower() and "404" not in str(exc): return None
    except ValueError:
        return None
    try:
        rules = json.loads(gh(["api", f"repos/{repo}/rules/branches/{branch}"]))
        if not isinstance(rules, list):
            return None
        enforced = False
        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("type"): return None
            if rule["type"] != "required_status_checks":
                continue
            params = rule.get("parameters")
            checks = params.get("required_status_checks") if isinstance(params, dict) else None
            if not isinstance(checks, list):
                return None
            if not all(isinstance(c, dict) and isinstance(c.get("context"), str) and c["context"].strip() for c in checks):
                return None
            enforced |= bool(checks)
        return enforced
    except (RuntimeError, ValueError):
        return None

def _next_action(reason: str) -> str:
    r = reason.lower()
    for needle, action in [
        ("head lacks main", "Rebase/merge main into this branch (or let drain merge-preview land it) so head contains main, then rerun reconcile."),
        ("no exact-head approval", "Get an independent exact-head approval for this head SHA, then rerun reconcile."),
        ("checks failed", "Fix failing checks on this exact head, push a fix, and get fresh exact-head approval."),
        ("required checks not enforced", "Configure required status checks/rulesets on the base branch, or make checks report before arming."),
        ("no checks reported", "Ensure CI reports checks for this head or configure required-check protection, then rerun reconcile."),
        ("merge conflicts", "Resolve merge conflicts against base and push an updated head."),
        ("active owner label", "Wait for the active owner to finish/release, or clear a proven-stale owner label, then rerun reconcile."),
        ("base containment could not be verified", "Restore GitHub API access/health and rerun reconcile."),
        ("approval could not be verified", "Restore GitHub API access/health and rerun reconcile."),
        ("mergeable state is", "Wait for GitHub to compute mergeability (or fix conflicts), then rerun reconcile."),
        ("hold labels present", "Clear the blocking hold label(s) only when the underlying condition is resolved, then rerun reconcile."),
        ("factory:duplicate", "Do not merge. Remove factory:ready or clear duplicate only via evidence-backed reconciliation (#644 policy), then rerun reconcile."),
    ]:
        if needle in r:
            return action
    return "Resolve the blocker and rerun factory merge-guard reconcile."

def _blocker_marker(head: str, reason: str) -> str:
    rk = re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-")[:80]
    return f"<!-- factory-merge-guard:{head}:{rk} -->"

def _post_blocker_comment(repo: str, pr: int, head: str, reason: str, *, dry_run: bool, gh=_gh) -> bool:
    marker = _blocker_marker(head, reason)
    body = (f"{marker}\n## Factory merge guard: merge not armed\n\n"
            f"- Head: `{head}`\n- Blocker: {reason}\n- Next action: {_next_action(reason)}\n\n"
            "_Idempotent per head+reason; not reposted while unchanged._")
    try:
        out = gh(["api", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--jq", ".[].body"])
    except RuntimeError:
        out = ""
    if marker in out:
        return False
    if dry_run:
        return True
    gh(["pr", "comment", str(pr), "--repo", repo, "--body", body])
    return True
def _facts(repo, number, head, row, names, approved, checks, mergeable, base_contains, main_sha, gh):
    if approved is None and head:
        approved = _exact_head_approved(repo, number, head, gh=gh)
    if checks == "unknown" and head:
        checks = interpret_check_runs(_check_run_rows(repo, head, gh=gh))
    if mergeable not in {"MERGEABLE", "CONFLICTING"}:
        mergeable = _mergeable_state(repo, number, gh=gh)
    if approved and mergeable.upper() == "MERGEABLE" and checks in {"success", "pending", "cancelled", "unknown"} and base_contains is None:
        if main_sha[0] is None:
            main_sha[0] = gh(["api", f"repos/{repo}/commits/main", "--jq", ".sha"]).strip()
        base_contains = head_contains_main(repo, main_sha[0], head, gh=gh)
    enforced = None
    if checks == "unknown" and approved and mergeable.upper() == "MERGEABLE":
        enforced = _required_checks_enforced(repo, str(row.get("base_ref") or "main"), gh=gh)
    return approved, checks, mergeable.upper(), base_contains, enforced

def reconcile(repo: str, merge_method: str = "squash", *, dry_run: bool = False,
              summary_path: str | None = None, gh=_gh) -> dict[str, object]:
    """Arm eligible pieces, disarm held/failed ones, and report every piece."""
    if merge_method.lower() not in {"squash", "merge"}:
        raise ValueError(f"unsupported merge method: {merge_method}")
    armed: list[dict[str, object]] = []
    rerun_armed: list[dict[str, object]] = []
    disarmed: list[dict[str, object]] = []
    drain_land: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    comments: list[dict[str, object]] = []
    armed_now: list[int] = []
    main_sha: list[str | None] = [None]
    for row in open_pulls(repo, gh=gh):
        labels = row.get("labels")
        names = [str(label) for label in labels] if isinstance(labels, list) else []
        head_ref = str(row.get("head_ref") or "")
        if not is_factory_pr(names, head_ref):
            continue
        number = int(str(row.get("number")))
        node_id = str(row.get("node_id") or "")
        head = str(row.get("head_sha") or "")
        attached = bool(row.get("auto_merge"))
        try:
            decision = auto_merge_arm_decision(names, attached, head_ref)
            ready_clean = "factory:ready" in names and not hold_labels(names) and not active_owner_labels(names)
            approved = None
            checks = "unknown"
            mergeable = str(row.get("mergeable") or "UNKNOWN").upper()
            base_contains = None
            enforced = None
            needs_facts = decision["action"] == "leave" and "factory:ready" in names and not hold_labels(names)
            if needs_facts:
                approved, checks, mergeable, base_contains, enforced = _facts(
                    repo, number, head, row, names, approved, checks, mergeable, base_contains, main_sha, gh)
                decision = auto_merge_arm_decision(names, attached, head_ref, mergeable=mergeable,
                    approved_at_head=approved, checks=checks, base_contains=base_contains,
                    required_checks_enforced=enforced)
            if decision["action"] in {"disarm", "leave"} and ready_clean and approved is None and head:
                try:
                    approved = _exact_head_approved(repo, number, head, gh=gh)
                except (RuntimeError, ValueError):
                    approved = None
        except (RuntimeError, ValueError) as exc:
            errors.append({"pr": number, "error": str(exc)})
            continue
        action, reason = decision["action"], decision["reason"]
        if action == "leave":
            skipped.append({"pr": number, "reason": reason})
        elif action == "drain":
            if not attached or _try_disable(number, node_id, dry_run, gh, errors):
                drain_land.append({"pr": number, "reason": reason, "was_armed": attached})
        elif action == "disarm":
            if not attached:
                skipped.append({"pr": number, "reason": reason})
            elif _try_disable(number, node_id, dry_run, gh, errors):
                disarmed.append({"pr": number, "reason": reason})
        else:
            entry: dict[str, object] = {"pr": number, "reason": reason, "was_armed": attached}
            try:
                if action == "rerun_and_arm":
                    run_id = latest_cancelled_run_id(_workflow_run_rows(repo, head, gh=gh) if head else [])
                    entry["run_id"] = run_id
                    if run_id is not None and not dry_run:
                        gh(["run", "rerun", str(run_id), "--repo", repo])
                if not attached and not dry_run:
                    if not node_id:
                        raise RuntimeError("pull request has no node id")
                    if _enable_auto_merge(node_id, merge_method, gh=gh):
                        armed_now.append(number)
                    else:
                        entry["was_armed"] = "race-already-armed"
                (rerun_armed if action == "rerun_and_arm" else armed).append(entry)
            except RuntimeError as exc:
                errors.append({"pr": number, "error": str(exc)})
        if action in {"leave", "disarm"} and ready_clean and approved is True and head:
            try:
                if _post_blocker_comment(repo, number, head, reason, dry_run=dry_run, gh=gh):
                    comments.append({"pr": number, "head": head, "reason": reason})
            except RuntimeError as exc:
                errors.append({"pr": number, "error": f"comment: {exc}"})
    if armed_now and not dry_run:
        reason = f"Factory auto-merge armed PR(s): {', '.join(f'#{n}' for n in armed_now)}"
        factory_dispatch_production_deploy(repo, reason, gh=gh)
    result: dict[str, object] = {"armed": armed, "rerun_armed": rerun_armed, "disarmed": disarmed,
        "drain_land": drain_land, "skipped": skipped, "comments": comments, "errors": errors, "dry_run": dry_run}
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(_summary_lines(result)) + "\n")
    return result

def hold_state(repo: str, pr: int, gh=_gh) -> dict[str, object]:
    """The live hold labels of one PR, read at merge time (fail closed)."""
    out = gh(["api", f"repos/{repo}/pulls/{pr}", "--jq", "[.labels[].name]"])
    payload = json.loads(out) if out.strip() else None
    if not isinstance(payload, list):
        raise ValueError("pull request labels must be a list")
    return {"held": hold_labels(str(label) for label in payload)}

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("disarm"); c.add_argument("--repo", required=True)
    rec = sub.add_parser("reconcile"); rec.add_argument("--repo", required=True)
    rec.add_argument("--merge-method", default="squash", choices=("squash", "merge"))
    rec.add_argument("--dry-run", action="store_true")
    bc = sub.add_parser("base-contains"); bc.add_argument("--repo", required=True)
    bc.add_argument("--main", required=True); bc.add_argument("--head", required=True)
    h = sub.add_parser("holds"); h.add_argument("--repo", required=True); h.add_argument("--pr", required=True, type=int)
    args = parser.parse_args(argv)
    if args.command == "disarm":
        result = disarm(args.repo); code = 1 if result.get("errors") else 0
    elif args.command == "reconcile":
        result = reconcile(args.repo, args.merge_method, dry_run=args.dry_run,
                           summary_path=os.environ.get("GITHUB_STEP_SUMMARY") or None)
        code = 1 if result.get("errors") else 0
    elif args.command == "base-contains":
        try:
            contains = head_contains_main(args.repo, args.main, args.head)
            if not contains:
                # Only the serialized drain may substitute an integration proof.
                # Auto-merge above continues to require actual ancestry.
                from factory_serialized_integration import validated
                try:
                    contains = validated(args.repo, args.main, args.head)
                except (RuntimeError, ValueError):
                    contains = False  # retain the existing full integration probe
            result = {"contains": contains}; code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"contains": False, "error": str(exc)}; code = 1
    else:
        try:
            result = hold_state(args.repo, args.pr); code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"held": [], "error": str(exc)}; code = 1
    print(json.dumps(result, sort_keys=True))
    return code

if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError): __import__("factory_crash").install()
    sys.exit(main())
