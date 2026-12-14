#!/usr/bin/env python3
"""Reconcile GitHub auto-merge on factory PRs with the factory's own gates.

GitHub auto-merge fires on GitHub's own check state and ignores factory
labels, so an attached request is only left (or newly) armed for a piece
that already passes the cheap factory gates: exact-head approval,
mergeable, no hold labels, no active owner, the head contains current
main, and checks are pending (auto-merge waits for them) or cancelled
(the latest run is rerun first, then auto-merge waits). A piece whose
checks already succeed is not armed here: the drain lands it in the same
run under its full gates (serialized main claim, stale-base preview,
declared dependencies), and any attached request is disabled before that
landing. Held, failed, conflicting, unapproved, owner-held, and
stale-base pieces are disarmed with a per-piece reason in the summary.
``HOLD_LABELS`` is the one list of labels that mean "do not land this now".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence

HOLD_LABELS = frozenset(
    {
        "factory:blocked",
        "factory:migration-wait",
        "factory:changes-requested",
        "factory:parked",
        "needs-human",
        "do-not-merge",
        "security-review",
        "ralph-status:blocked",
    }
)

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
    """Why an attached auto-merge request must be disabled on labels alone.

    Label state alone disarms only held or not-ready pieces; a ready,
    unheld piece is decided by ``auto_merge_arm_decision`` from its checks,
    approval, and base state.
    """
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
    """The newest workflow run's id when that run was cancelled, else ``None``.

    Rows are ``(id, name, status, conclusion)`` newest-first, as the Actions
    runs API returns them.
    """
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
) -> dict[str, str]:
    """Arm, rerun+arm, drain-land, disarm, or leave one factory piece.

    Arming is for pieces the drain cannot land yet only because their
    checks have not finished: auto-merge then waits for those checks.
    """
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
    state = mergeable.upper()
    if state == "CONFLICTING":
        return {"action": "disarm", "reason": "pull request has merge conflicts"}
    if state != "MERGEABLE":
        return {"action": "leave", "reason": f"mergeable state is {state}; not arming"}
    if approved_at_head is False:
        return {"action": "disarm", "reason": "no exact-head approval"}
    if approved_at_head is None:
        reason = "exact-head approval could not be verified; not arming"
        return {"action": "leave", "reason": reason}
    if checks == "failed":
        return {"action": "disarm", "reason": "checks failed at this head"}
    if checks == "unknown":
        return {"action": "leave", "reason": "no checks reported at this head; not arming"}
    if base_contains is False:
        return {"action": "disarm", "reason": "head lacks main; drain merge preview required"}
    if base_contains is None:
        return {"action": "leave", "reason": "base containment could not be verified; not arming"}
    if checks == "cancelled":
        reason = "latest run cancelled; rerunning it and arming auto-merge to wait for checks"
        return {"action": "rerun_and_arm", "reason": reason}
    if checks == "success":
        return {"action": "drain", "reason": "checks succeed; the drain lands it under its gates"}
    reason = "eligible: approved, mergeable, no holds or owner, checks pending; auto waits"
    return {"action": "arm", "reason": reason}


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
    jq = (".[] | {number, node_id, head_ref: .head.ref, head_sha: .head.sha, "
          "labels: [.labels[].name], mergeable: (.mergeable // \"UNKNOWN\"), "
          "auto_merge: (.auto_merge != null)}")
    out = gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100", "--jq", jq])
    rows: list[dict[str, object]] = []
    for line in out.splitlines():
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("pull request row must be an object")
            rows.append(value)
    return rows


def _disable_auto_merge(node_id: str, gh=_gh) -> None:
    gh(["api", "graphql", "-f", f"query={DISABLE_AUTO_MERGE}", "-f", f"pullRequestId={node_id}"])


def _enable_auto_merge(node_id: str, merge_method: str, gh=_gh) -> None:
    args = ["api", "graphql", "-f", f"query={ENABLE_AUTO_MERGE}", "-f", f"pullRequestId={node_id}"]
    gh([*args, "-f", f"mergeMethod={merge_method.upper()}"])


def _try_disable(
    number: int, node_id: str, dry_run: bool, gh, errors: list[dict[str, object]]
) -> bool:
    """Disable unless dry-run; False means the caller must not record the piece."""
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
        reason = auto_merge_disarm_reason(
            [str(label) for label in labels] if isinstance(labels, list) else [],
            row.get("auto_merge"),
            str(row.get("head_ref") or ""),
        )
        if reason is None:
            continue
        number = int(str(row.get("number")))
        if _try_disable(number, str(row.get("node_id") or ""), False, gh, errors):
            disarmed.append({"pr": number, "reason": reason})
    return {"disarmed": disarmed, "errors": errors}


def _approved_at_head(repo: str, pr: int, head: str, gh=_gh) -> bool:
    args = ["api", "--paginate", f"repos/{repo}/pulls/{pr}/reviews?per_page=100", "--jq"]
    out = gh([*args, f'.[] | select(.state == "APPROVED" and .commit_id == "{head}") | .commit_id'])
    return head in out.split()


def _marker_approved_at_head(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """A trusted exact-head semantic approve marker among the PR comments.

    Only trusted commenters count (workflow bot or owner/member/
    collaborator, never an untrusted App), on the body's first line.
    """
    args = ["api", "--paginate", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--jq"]
    jq = '.[] | {login: .user.login, assoc: .author_association, '
    jq += 'app: (.performed_via_github_app.slug // ""), body: .body}'
    for line in gh([*args, jq]).splitlines():
        if not line.strip():
            continue
        comment = json.loads(line)
        if comment.get("app") not in {"", "github-actions"}:
            continue
        assoc = {"OWNER", "MEMBER", "COLLABORATOR"}
        trusted = comment.get("login") == "github-actions[bot]" or comment.get("assoc") in assoc
        body = str(comment.get("body") or "")
        first = body.strip().splitlines()[0] if body.strip() else ""
        if trusted and f"pr-{pr}:head-{head}:" in first and "verdict-approve" in first:
            return True
    return False


def _exact_head_approved(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """GitHub approval at this head, or the factory's own approval marker."""
    return (_approved_at_head(repo, pr, head, gh=gh)
            or _marker_approved_at_head(repo, pr, head, gh=gh))


def _check_run_rows(repo: str, head: str, gh=_gh) -> list[tuple[str, str]]:
    args = ["api", f"repos/{repo}/commits/{head}/check-runs?per_page=100", "--jq"]
    out = gh([*args, '.check_runs[] | [.status, (.conclusion // "")] | @tsv'])
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if parts and parts[0]:
            rows.append((parts[0], parts[1] if len(parts) > 1 else ""))
    return rows


def _workflow_run_rows(repo: str, head: str, gh=_gh) -> list[tuple[int, str, str, str]]:
    args = ["api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=20", "--jq"]
    out = gh([*args, '.workflow_runs[] | [.id, .name, .status, (.conclusion // "")] | @tsv'])
    rows: list[tuple[int, str, str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 4 and parts[0].isdecimal():
            rows.append((int(parts[0]), parts[1], parts[2], parts[3]))
    return rows


def _mergeable_state(repo: str, pr: int, gh=_gh) -> str:  # GraphQL computes mergeability
    out = gh(["pr", "view", str(pr), "--repo", repo, "--json", "mergeable", "--jq", ".mergeable"])
    value = out.strip().upper()
    return value if value not in {"", "NULL"} else "UNKNOWN"


def _summary_lines(result: dict[str, object]) -> list[str]:
    lines = ["", "## Factory auto-merge reconcile", ""]
    headings = (("armed", "Armed"), ("rerun_armed", "Rerun + armed"),
                ("drain_land", "Drain will land"), ("disarmed", "Disarmed"), ("skipped", "Skipped"))
    for key, title in headings:
        for row in result.get(key) or []:  # type: ignore[union-attr]
            if isinstance(row, dict):
                lines.append(f"- {title}: #{row.get('pr')} — {row.get('reason')}")
    for row in result.get("errors") or []:  # type: ignore[union-attr]
        if isinstance(row, dict):
            lines.append(f"- Error: #{row.get('pr')} — {row.get('error')}")
    return lines


def reconcile(
    repo: str,
    merge_method: str = "squash",
    *,
    dry_run: bool = False,
    summary_path: str | None = None,
    gh=_gh,
) -> dict[str, object]:
    """Arm eligible pieces, disarm held/failed ones, and report every piece."""
    if merge_method.lower() not in {"squash", "merge"}:
        raise ValueError(f"unsupported merge method: {merge_method}")
    armed: list[dict[str, object]] = []
    rerun_armed: list[dict[str, object]] = []
    disarmed: list[dict[str, object]] = []
    drain_land: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    main_sha: str | None = None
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
            ready_clean = "factory:ready" in names and not hold_labels(names)
            if decision["action"] == "leave" and ready_clean:
                # Label-clean and ready: read the gate facts this decision needs.
                approved = _exact_head_approved(repo, number, head, gh=gh) if head else None
                rows = _check_run_rows(repo, head, gh=gh) if head else []
                checks = interpret_check_runs(rows) if head else "unknown"
                mergeable = str(row.get("mergeable") or "UNKNOWN").upper()
                if mergeable not in {"MERGEABLE", "CONFLICTING"}:
                    mergeable = _mergeable_state(repo, number, gh=gh)
                base_contains: bool | None = None
                eligible_checks = checks in {"success", "pending", "cancelled"}
                if approved and mergeable.upper() == "MERGEABLE" and eligible_checks:
                    if main_sha is None:
                        main_sha = gh(["api", f"repos/{repo}/commits/main", "--jq", ".sha"]).strip()
                    base_contains = head_contains_main(repo, main_sha, head, gh=gh)
                decision = auto_merge_arm_decision(
                    names, attached, head_ref, mergeable=mergeable,
                    approved_at_head=approved, checks=checks, base_contains=base_contains,
                )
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
        else:  # arm / rerun_and_arm: auto-merge waits for the pending checks.
            entry: dict[str, object] = {"pr": number, "reason": reason, "was_armed": attached}
            try:
                if action == "rerun_and_arm":
                    runs = _workflow_run_rows(repo, head, gh=gh) if head else []
                    run_id = latest_cancelled_run_id(runs)
                    entry["run_id"] = run_id
                    if run_id is not None and not dry_run:
                        gh(["run", "rerun", str(run_id), "--repo", repo])
                if not attached and not dry_run:
                    if not node_id:
                        raise RuntimeError("pull request has no node id")
                    _enable_auto_merge(node_id, merge_method, gh=gh)
                (rerun_armed if action == "rerun_and_arm" else armed).append(entry)
            except RuntimeError as exc:
                errors.append({"pr": number, "error": str(exc)})
    result: dict[str, object] = {
        "armed": armed,
        "rerun_armed": rerun_armed,
        "disarmed": disarmed,
        "drain_land": drain_land,
        "skipped": skipped,
        "errors": errors,
        "dry_run": dry_run,
    }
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
    command = sub.add_parser("disarm")
    command.add_argument("--repo", required=True)
    rec = sub.add_parser("reconcile")
    rec.add_argument("--repo", required=True)
    rec.add_argument("--merge-method", default="squash", choices=("squash", "merge"))
    rec.add_argument("--dry-run", action="store_true")
    contains = sub.add_parser("base-contains")
    contains.add_argument("--repo", required=True)
    contains.add_argument("--main", required=True)
    contains.add_argument("--head", required=True)
    holds = sub.add_parser("holds")
    holds.add_argument("--repo", required=True)
    holds.add_argument("--pr", required=True, type=int)
    args = parser.parse_args(argv)
    if args.command == "disarm":
        result = disarm(args.repo)
        code = 1 if result.get("errors") else 0
    elif args.command == "reconcile":
        result = reconcile(
            args.repo,
            args.merge_method,
            dry_run=args.dry_run,
            summary_path=os.environ.get("GITHUB_STEP_SUMMARY") or None,
        )
        code = 1 if result.get("errors") else 0
    elif args.command == "base-contains":
        try:
            result = {"contains": head_contains_main(args.repo, args.main, args.head)}
            code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"contains": False, "error": str(exc)}
            code = 1
    elif args.command == "holds":
        try:
            result = hold_state(args.repo, args.pr)
            code = 0
        except (RuntimeError, ValueError) as exc:
            result = {"held": [], "error": str(exc)}
            code = 1
    else:  # pragma: no cover - argparse rejects unknown commands
        parser.error(f"unsupported command: {args.command}")
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
