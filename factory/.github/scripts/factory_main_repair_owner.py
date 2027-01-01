"""Pin a red main to one ordinary, exclusively leased factory repair issue.

The published ticket is located via GitHub, not a PR's title, branch or labels.
The serialized drain reserves publication in the existing idempotent event store;
an ambiguous publication cannot create another repair on retry. Once the exact
main commit is verified green, the issue and any competing main-breakage
attempts are closed as superseded.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import factory_main_health as health

MARK = "<!-- rotisserie:canonical-main-repair:v1 -->"
SHA = re.compile(r"[0-9a-f]{40}")
BRANCH_ISSUE = re.compile(r"^factory/\d+-(\d+)-")
CLOSING_ISSUE = re.compile(
    r"(?i)\b(?:fix(?:e[sd]|ing)?|close[sd]?|closing|resolve[sd]?|resolving)\s+#(\d+)\b"
)
DONE_LABEL = "ralph-status:done"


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


def _label_names(item: Mapping) -> set[str]:
    names: set[str] = set()
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, Mapping) else label
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _is_open(item: Mapping) -> bool:
    return str(item.get("state") or "open").lower() == "open"


def _closed_labels(names: set[str]) -> list[str]:
    kept = {name for name in names if not name.startswith(("factory:", "ralph-status:"))}
    return sorted(kept | {DONE_LABEL})


def _linked_issue(pr: Mapping) -> int | None:
    head = pr.get("head")
    ref = head.get("ref") if isinstance(head, Mapping) else None
    branch = str(ref or pr.get("headRefName") or "")
    match = BRANCH_ISSUE.match(branch)
    if match:
        return int(match.group(1))
    for text in (str(pr.get("body") or ""), str(pr.get("title") or "")):
        match = CLOSING_ISSUE.search(text)
        if match:
            return int(match.group(1))
    return None


def _open_main_repair_issues(repo: str) -> list[Mapping]:
    rows = health._api(f"repos/{repo}/issues?state=open&labels=main-breakage&per_page=100")
    if (
        not isinstance(rows, list)
        or len(rows) >= 100
        or any(not isinstance(row, Mapping) for row in rows)
    ):
        raise health.GitHubError("cannot establish a complete main-breakage issue list")
    return [
        row
        for row in rows
        if not row.get("pull_request") and _is_open(row)
    ]


def _open_main_repair_pulls(repo: str) -> list[Mapping]:
    rows = health._api(f"repos/{repo}/pulls?state=open&per_page=100")
    if (
        not isinstance(rows, list)
        or len(rows) >= 100
        or any(not isinstance(row, Mapping) for row in rows)
    ):
        raise health.GitHubError("cannot establish a complete open pull request list")
    return [row for row in rows if _is_open(row)]


def _green_runs(snapshot: Mapping) -> list[Mapping]:
    runs = snapshot.get("runs")
    if not isinstance(runs, list):
        return []
    return [
        run
        for run in runs
        if isinstance(run, Mapping)
        and type(run.get("id")) is int
        and run.get("status") == "completed"
        and str(run.get("conclusion") or "").lower() in {"success", "neutral", "skipped"}
    ]


def _green_comment(
    repo: str, sha: str, runs: list[Mapping], *, canonical: bool
) -> str:
    links = "\n".join(
        f"- https://github.com/{repo}/actions/runs/{run['id']} "
        f"({run.get('workflow') or 'workflow'})"
        for run in runs
    )
    heading = f"Main is green at `{sha}`. Product CI passed:\n{links}\n\n"
    if canonical:
        return (
            f"{MARK}\n\n{heading}"
            "This canonical main-repair issue is superseded and closed."
        )
    return f"{heading}Main is green, so this competing repair attempt is superseded and closed."


def _close_issue(repo: str, issue: Mapping, comment: str) -> None:
    number = int(issue["number"])
    labels = _closed_labels(_label_names(issue))
    health._api(
        f"repos/{repo}/issues/{number}/comments",
        method="POST",
        payload={"body": comment},
    )
    try:
        health._api(
            f"repos/{repo}/issues/{number}",
            method="PATCH",
            payload={"state": "closed", "state_reason": "completed", "labels": labels},
        )
    except health.GitHubError as exc:
        message = str(exc).lower()
        if "already closed" not in message and "is closed" not in message:
            raise


def _close_pull(repo: str, pull: Mapping, comment: str) -> None:
    number = int(pull["number"])
    health._api(
        f"repos/{repo}/issues/{number}/comments",
        method="POST",
        payload={"body": comment},
    )
    try:
        health._api(
            f"repos/{repo}/pulls/{number}",
            method="PATCH",
            payload={"state": "closed"},
        )
    except health.GitHubError as exc:
        message = str(exc).lower()
        if "already closed" not in message and "is closed" not in message:
            raise
    labels = _closed_labels(_label_names(pull))
    health._api(
        f"repos/{repo}/issues/{number}/labels",
        method="PUT",
        payload={"labels": labels},
    )


def close_superseded(repo: str, snapshot: Mapping) -> dict:
    """Close repair issues and PRs only after exact-main green evidence."""
    if snapshot.get("state") != "green":
        return {}
    sha = str(snapshot.get("sha") or "")
    runs = _green_runs(snapshot)
    if not SHA.fullmatch(sha) or not runs:
        return {}
    if health.main_sha(repo) != sha:
        return {"state": "main moved"}
    issues = _open_main_repair_issues(repo)
    pulls = _open_main_repair_pulls(repo)
    repair_issues = {
        int(issue["number"])
        for issue in issues
        if type(issue.get("number")) is int
    }
    closed_issues: list[int] = []
    for issue in issues:
        if type(issue.get("number")) is not int:
            continue
        is_canonical = MARK in str(issue.get("body") or "")
        _close_issue(repo, issue, _green_comment(repo, sha, runs, canonical=is_canonical))
        closed_issues.append(int(issue["number"]))
    closed_pulls: list[int] = []
    for pull in pulls:
        if type(pull.get("number")) is not int:
            continue
        if "main-breakage" not in _label_names(pull) and _linked_issue(pull) not in repair_issues:
            continue
        _close_pull(repo, pull, _green_comment(repo, sha, runs, canonical=False))
        closed_pulls.append(int(pull["number"]))
    result: dict = {}
    if closed_issues:
        result["closed_issues"] = closed_issues
    if closed_pulls:
        result["closed_prs"] = closed_pulls
    if result:
        result["sha"] = sha
    return result


def ensure(repo: str, snapshot: dict) -> dict:
    if snapshot.get("state") == "green":
        return close_superseded(repo, snapshot)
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
