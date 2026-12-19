"""Pin a red main to one ordinary, exclusively leased factory repair issue.

The published ticket is located via GitHub, not a PR's title, branch or labels.
The serialized drain reserves publication in the existing idempotent event store;
an ambiguous publication cannot create another repair on retry.
"""

from __future__ import annotations

import re

import factory_main_health as health

MARK = "<!-- rotisserie:canonical-main-repair:v1 -->"
SHA = re.compile(r"[0-9a-f]{40}")


def trusted_issue(repo: str) -> dict | None:
    rows = health._api(f"repos/{repo}/issues?state=open&labels=main-breakage&per_page=100")
    if not isinstance(rows, list) or len(rows) >= 100:
        raise health.GitHubError("cannot establish a unique main repair from incomplete issues")
    owners = [i for i in rows if not i.get("pull_request") and MARK in (i.get("body") or "")
              and (i.get("user") or {}).get("login") == "github-actions[bot]"]
    if len(owners) > 1 or (not owners and any(not i.get("pull_request") for i in rows)):
        raise health.GitHubError("existing main-breakage work needs reconciliation; no new owner created")
    return owners[0] if owners else None


def failure_runs(repo: str, snapshot: dict) -> list[dict]:
    if snapshot.get("state") != "red" or not SHA.fullmatch(snapshot.get("sha", "")):
        return []
    result = []
    for row in snapshot["runs"]:
        if row["conclusion"] != "failure" or row["status"] != "completed":
            continue
        run = health._api(f"repos/{repo}/actions/runs/{int(row['id'])}")
        if (isinstance(run, dict) and run.get("head_sha") == snapshot["sha"]
                and run.get("head_branch") == "main" and run.get("status") == "completed"
                and run.get("event") in {"push", "workflow_dispatch"}
                and run.get("conclusion") == "failure"
                and (run.get("repository") or {}).get("full_name") == repo
                and run.get("path") == f".github/workflows/{row['workflow']}"):
            result.append(run)
    return result


def reserve(repo: str, sha: str) -> bool:
    import factory_turso_core as core

    if not core.enabled():
        return False
    db = core.store()
    key = f"main-ci-owner:{repo}:{sha}"
    if core.event_exists(db, key):
        return False
    row = core.event_insert(repo, "factory", "main_repair_reserved",
                            {"event_id": key},
                            subject_type=None, subject_number=None)
    return bool(db.batch([row])[0])


def ensure(repo: str, snapshot: dict) -> dict:
    if snapshot.get("state") != "red":
        return {}
    runs = failure_runs(repo, snapshot)
    if not runs:
        return {"state": "no confirmed main-branch failed run"}
    owner = trusted_issue(repo)
    sha = snapshot["sha"]
    if health.main_sha(repo) != sha:
        return {"state": "main moved"}
    links = "\n".join(f"- https://github.com/{repo}/actions/runs/{r['id']}" for r in runs)
    if owner:
        body = owner.get("body") or ""
        # Do not route a new failure to an old issue without adding its evidence.
        # Preserve the issue's ownership, criteria and original reports.
        if sha not in body or any(f"/actions/runs/{r['id']}" not in body for r in runs):
            observation = sha + ":" + ",".join(str(r["id"]) for r in runs)
            if reserve(repo, observation):
                health._api(f"repos/{repo}/issues/{owner['number']}/comments", method="POST",
                            payload={"body": f"{MARK}\nAdditional failing main: `{sha}`\n{links}"})
        return {"issue": owner["number"], "state": "existing"}
    if not reserve(repo, sha):
        return {"state": "main moved or publication not acquired; no duplicate issue created"}
    issue = health._api(f"repos/{repo}/issues", method="POST", payload={
        "title": f"Repair product CI on main ({sha[:12]})",
        "body": f"{MARK}\nMain commit: `{sha}`\n\n{links}\n\n## Acceptance criteria\n"
                "- Diagnose the exact failing main jobs above; do not copy speculative PR repairs.\n"
                "- Land a reviewed repair and verify the affected product CI on main.\n"
                "Use the existing issue lease for this repair; unrelated PRs keep their own failures.",
        "labels": ["factory", "factory:unowned", "main-breakage"],
    })
    return {"issue": issue["number"], "state": "created"}
