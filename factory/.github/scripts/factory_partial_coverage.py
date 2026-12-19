"""Reuse durable per-criterion review evidence as a work filter, never a closure grant."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

import factory_issue_acceptance as acceptance
import factory_review_policy as policy
from factory_acceptance_criteria import cited_files
from factory_verification_contract import _authorized_head


def merged_passes(api: Callable[..., Any], repo: str, pr: int, issue: int, body: str, main: str) -> set[str]:
    """Require a replayable pre-merge report and unchanged cited blobs on current main.

    Old controller excerpts can lack the actual item map. The standalone
    digest marker alone cannot mean that every criterion passed a partial PR.
    """
    row = api(f"pulls/{pr}")
    if not isinstance(row, Mapping) or row.get("merged") is not True or row.get("number") != pr:
        return set()
    base = row.get("base") or {}
    if base.get("ref") != "main" or (base.get("repo") or {}).get("full_name") != repo:
        return set()
    merge, head, when = row["merge_commit_sha"], row["head"]["sha"], row["merged_at"]
    marker = acceptance.marker(issue, head, body)
    pages = api(f"issues/{pr}/comments?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ValueError("incomplete review history")
    comments = policy.controller_comment_bodies(
        item for page in pages for item in page if isinstance(item, Mapping)
        and 0 < len(str(item.get("created_at") or "")) == len(str(when))
        and str(item["created_at"]) <= str(item.get("updated_at") or "") <= str(when)
    )
    if not acceptance.attested(comments, issue, head, body):
        return set()
    # Only consider the controller's approval envelope. Never trust acceptance
    # strings in ordinary comments or in the body of the merged PR.
    reports = []
    for comment in comments:
        lines = comment.splitlines()
        verdict = policy.parse_review_marker(lines[0]) if lines else None
        if (not verdict or verdict["verdict"] != "approve" or verdict["head"] != head
                or int(verdict["pr"]) != pr or marker not in lines[:4]):
            continue
        report = acceptance.report_from_text(comment)
        if report and report not in reports:
            reports.append(report)
    if len(reports) != 1 or not _authorized_head(api, dict(row), pr, head):
        return set()
    delta = api(f"compare/{merge}...{main}")
    if delta.get("status") not in {"identical", "ahead"} or (delta.get("merge_base_commit") or {}).get("sha") != merge:
        return set()
    pages = api(f"pulls/{pr}/files?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        raise ValueError("incomplete reviewed diff")
    paths = {item["filename"]: item.get("sha") for page in pages for item in page
             if item.get("status") != "removed"}
    if len(paths) > 3000 or acceptance.validate(reports[0], issue, head, body, paths, non_closing=True):
        return set()
    matches: dict[str, bool] = {}
    passed = set()
    for item in reports[0]["items"]:
        if (item.get("status") != "pass"
                or acceptance.criteria(body)[int(item["id"][1:]) - 1].verify_after_merge):
            continue
        cited = cited_files(item.get("file"))
        if not cited or any(path not in paths or not paths[path] for path in cited):
            continue
        for path in cited:
            if path not in matches:
                if len(matches) >= 32:
                    return passed
                # Use an exact, immutable revision. A deleted path is not
                # proof. Unreadable host data aborts the mission, not a signal
                # to implement the full issue.
                live = api(f"contents/{quote(path, safe='/')}?ref={main}")
                matches[path] = isinstance(live, Mapping) and live.get("type") == "file" and live.get("sha") == paths[path]
        if all(matches[path] for path in cited):
            passed.add(item["id"])
    return passed
