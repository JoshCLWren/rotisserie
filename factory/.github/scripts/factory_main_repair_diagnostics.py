"""Hand off *individual* exact compiler diagnostics, never a whole red job by name.

Annotations are not complete logs. Even if every annotation matches, another
PR-only failure can be present; keep that assignment and every required check.
Only workflow metadata, bounded source locations and code tokens reach the model.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import quote

import factory_main_health as gh
from factory_main_repair_owner import failure_runs, trusted_issue

CODE = re.compile(r"\b(?:TS\d{4}|E\d{4})\b")
PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,159}")
SHA = re.compile(r"[a-f0-9]{40}")


def diagnostics(rows: object) -> set[tuple]:
    if not isinstance(rows, list) or len(rows) >= 100:
        return set()
    result = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("annotation_level") != "failure":
            continue
        path, msg = row.get("path"), row.get("message")
        start, end = row.get("start_line"), row.get("end_line")
        if (not isinstance(path, str) or not PATH.fullmatch(path) or ".." in path.split("/")
                or not isinstance(msg, str) or type(start) is not int or start < 1
                or type(end) is not int or end < start):
            continue
        match = CODE.search(msg)
        if match:
            result.add((path, start, end, match[0], hashlib.sha256(msg.encode()).hexdigest()))
    return result


def check_runs(repo: str, sha: str) -> list[dict]:
    data = gh._api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
    rows = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != data.get("total_count") or len(rows) > 100:
        return []
    pattern = re.compile(rf"https://github\.com/{re.escape(repo)}/actions/runs/([0-9]+)/job/[0-9]+")
    result = []
    for row in rows:
        link = pattern.fullmatch(str(row.get("details_url")))
        if (row.get("head_sha") == sha and row.get("status") == "completed"
                and row.get("conclusion") == "failure" and link
                and (row.get("app") or {}).get("slug") == "github-actions"):
            result.append({**row, "run": int(link[1])})
    return result if len(result) <= 10 else []


def evidence(repo: str, head: str, linked_issue: object) -> dict:
    """Called by the trusted controller, never from code in the PR."""
    if not SHA.fullmatch(head):
        return {}
    owner = trusted_issue(repo)
    if not owner or owner["number"] == linked_issue:
        return {}
    main = gh.main_sha(repo)
    source = {r["id"]: r for r in failure_runs(repo, gh.evaluate(repo, main))}
    if not source:
        return {}
    main_jobs = [j for j in check_runs(repo, main) if j["run"] in source]
    records = []
    cache = {}
    source_blobs = {}

    def annotations(job: dict) -> set[tuple]:
        key = job["id"]
        if key not in cache:
            cache[key] = diagnostics(gh._api(f"repos/{repo}/check-runs/{key}/annotations?per_page=100"))
        return cache[key]

    for job in check_runs(repo, head):
        candidates = [m for m in main_jobs if m.get("name") == job.get("name")]
        if not candidates:
            continue
        run = gh._api(f"repos/{repo}/actions/runs/{job['run']}")
        if (run.get("head_sha") != head or run.get("event") not in {"pull_request", "push"}
                or (run.get("head_repository") or {}).get("full_name") != repo):
            continue
        for m in candidates:
            if source[m["run"]]["workflow_id"] != run.get("workflow_id"):
                continue
            for path, start, end, code, _digest in sorted(annotations(m) & annotations(job)):
                if path not in source_blobs:
                    if len(source_blobs) >= 6:
                        continue
                    pair = []
                    for sha in (main, head):
                        data = gh._api(f"repos/{repo}/contents/{quote(path)}?ref={sha}")
                        pair.append(str(data.get("sha", "")) if data.get("type") == "file" else "")
                    source_blobs[path] = pair
                a, b = source_blobs[path]
                if SHA.fullmatch(a) and a == b:
                    records.append({"check": job["id"], "path": path, "start": start,
                                    "end": end, "code": code, "main_run": m["run"]})
                if len(records) >= 6:
                    break
            if len(records) >= 6:
                break
        if len(records) >= 6:
            break
    if not records or gh.main_sha(repo) != main:
        return {}
    return {"issue": owner["number"], "main": main, "diagnostics": records}
