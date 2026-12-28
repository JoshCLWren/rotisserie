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



# GitHub's closing relationship, not text, branch names or a worker's label,
# establishes that the PR delivers the controller's canonical repair issue.
CLOSING_PRS = (
    "query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i)"
    "{closedByPullRequestsReferences(first:50,includeClosedPrs:false){"
    "pageInfo{hasNextPage} nodes{number state isDraft baseRefName headRefOid "
    "repository{nameWithOwner} headRepository{nameWithOwner}}}}}}"
)


def reconcile_ready_repair(repo: str, main: str, issue: int) -> int | None:
    """Project repair admission onto one proven, unclaimed canonical closer.

    This is only label visibility: the serialized merge lane still requires
    current approval, ownership, exact head/current main and full product CI
    proving the failing jobs are repaired. Missing evidence yields no write.
    """
    from factory_merge_guard import active_owner_labels, hold_labels

    owner, name = repo.split("/", 1)
    response = health._api("graphql", method="POST", payload={
        "query": CLOSING_PRS, "variables": {"o": owner, "n": name, "i": issue},
    })
    try:
        if response.get("errors"):
            return None
        connection = response["data"]["repository"]["issue"]["closedByPullRequestsReferences"]
        if connection["pageInfo"]["hasNextPage"] is not False:
            return None
        nodes = connection["nodes"]
        if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
            return None
        # Ambiguous closing PRs must be reconciled, not automatically promoted.
        open_nodes = [node for node in nodes if node["state"] == "OPEN"]
        if len(open_nodes) != 1:
            return None
        node = open_nodes[0]
        number, head = node["number"], node["headRefOid"]
        if (type(number) is not int or number <= 0 or not SHA.fullmatch(head)
                or node["isDraft"] is not False or node["baseRefName"] != "main"
                or node["repository"]["nameWithOwner"] != repo
                or node["headRepository"]["nameWithOwner"] != repo):
            return None
        pull = health._api(f"repos/{repo}/pulls/{number}")
        labels = {label["name"] for label in pull["labels"]}
        if (pull["state"] != "open" or pull["draft"] is not False
                or pull["head"]["sha"] != head or pull["base"]["ref"] != "main"
                or pull["base"]["repo"]["full_name"] != repo
                or pull["head"]["repo"]["full_name"] != repo
                or not {"factory", "factory:ready", "factory:unowned"} <= labels
                or active_owner_labels(labels) or hold_labels(labels)
                or "main-breakage" in labels):
            return None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if health.main_sha(repo) != main:
        return None
    # Add only the classification; never replace stage or owner labels.
    health._api(f"repos/{repo}/issues/{number}/labels", method="POST",
                payload={"labels": ["main-breakage"]})
    return number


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
        result = {"issue": owner["number"], "state": "existing"}
        projected = reconcile_ready_repair(repo, sha, owner["number"])
        if projected is not None:
            result["repair_pr"] = projected
        return result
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
