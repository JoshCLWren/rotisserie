"""Validate a behind PR without rewriting it, only inside the claimed serialized drain."""

from __future__ import annotations

import os
import re

import factory_main_health as health

SHA = re.compile(r"[a-f0-9]{40}")


def eligible_rules(rules: object) -> bool:
    # The final non-admin merge still enforces classic protection and rulesets.
    # An unknown/malformed response never authorizes the detached-head path.
    if not isinstance(rules, list) or len(rules) >= 100:
        return False
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("type"), str):
            return False
        if rule["type"] == "merge_queue":
            return False
        if rule["type"] == "required_status_checks":
            params = rule.get("parameters")
            if not isinstance(params, dict) or params.get("strict_required_status_checks_policy") is not False:
                return False
    return True


def relaxed_classic(repo: str) -> bool:
    try:
        result = health._api(f"repos/{repo}/branches/main/protection/required_status_checks")
    except health.GitHubError as exc:
        msg = str(exc).lower()
        return "404" in msg and ("branch not protected" in msg or "required status checks not enabled" in msg)
    return isinstance(result, dict) and result.get("strict") is False


def tested_preview(repo: str, sha: str) -> bool:
    # Never interpret a check attached to the PR head as CI for its merge ref.
    # Reuse only trusted product runs actually recorded on the projected commit.
    names = health.configured_workflows()
    for name, page in zip(names, health.fetch_runs(repo, sha, names), strict=True):
        if not isinstance(page, dict) or page.get("total_count") != len(page.get("workflow_runs", [])):
            return False
        rows = [r for r in page["workflow_runs"] if r.get("head_sha") == sha
                and r.get("event") in {"push", "workflow_dispatch"}
                and r.get("path") == f".github/workflows/{name}"
                and (r.get("repository") or {}).get("full_name") == repo
                and (r.get("head_repository") or {}).get("full_name") == repo]
        latest = max(rows, key=lambda r: r["id"], default={})
        if latest.get("status") != "completed" or latest.get("conclusion") != "success":
            return False
    return bool(names)


def tree(commit: object) -> str:
    value = commit.get("tree") if isinstance(commit, dict) else None
    sha = value.get("sha") if isinstance(value, dict) else None
    return sha if isinstance(sha, str) and SHA.fullmatch(sha) else ""


def preview_tree(commit: object, main: str, head: str) -> str:
    if not isinstance(commit, dict) or not isinstance(commit.get("parents"), list):
        return ""
    parents = [p.get("sha") if isinstance(p, dict) else None for p in commit["parents"]]
    return tree(commit) if parents == [main, head] else ""


def _claim_pr(repo: str, main: str, run: str) -> int:
    claim = health.read_claim(repo, main)
    if not claim or not run.isdecimal():
        return 0
    match = re.fullmatch(r"factory merge claim: pr=([1-9]\d*) run=(\d+)", claim["message"])
    return int(match[1]) if match and match[2] == run else 0


def validated(repo: str, main: str, head: str) -> bool:
    """Called *after* the drain's per-head authorization, CI and main claim.

    No auto-merge is armed here. A new base, head, protection state or claim
    invalidates the result. Integration is whole-tree, not a file-overlap
    heuristic: a change to a serializer can break an untouched client.
    """
    run = os.environ.get("GITHUB_RUN_ID", "")
    if not (SHA.fullmatch(main) and SHA.fullmatch(head) and run.isdecimal()):
        return False
    pr = _claim_pr(repo, main, run)
    if not pr or health.main_sha(repo) != main:
        return False

    def get(path: str) -> object:
        return health._api(f"repos/{repo}/{path}")

    def projection() -> tuple[str, str]:
        pull = get(f"pulls/{pr}")
        if not isinstance(pull, dict):
            return "", ""
        if (pull.get("state") != "open" or pull.get("draft") is not False
                or pull.get("mergeable") is not True or pull.get("mergeable_state") != "clean"
                or (pull.get("base") or {}).get("ref") != "main"
                or (pull.get("base") or {}).get("sha") != main
                or (pull.get("head") or {}).get("sha") != head):
            return "", ""
        ref = str(pull.get("merge_commit_sha") or "")
        if not SHA.fullmatch(ref):
            return "", ""
        return ref, preview_tree(get(f"git/commits/{ref}"), main, head)

    if not eligible_rules(get("rules/branches/main?per_page=100")) or not relaxed_classic(repo):
        return False
    ref, expected = projection()
    if not expected:
        return False
    if tree(get(f"git/commits/{head}")) != expected:
        # Different files can still interact. Leave the existing full merged-
        # tree CI probe to the caller rather than substituting disjoint paths.
        if not tested_preview(repo, ref):
            return False
    return (health.main_sha(repo) == main and _claim_pr(repo, main, run) == pr
            and health.renew_claim(repo, main, pr) and projection() == (ref, expected))
