#!/usr/bin/env python3
"""Persist ordinary issue PRs independently of model execution and validation.

This trusted-main controller reads GitHub objects as data. It never checks out or
executes checkpoint source, changes an assigned PR head, or grants review approval.
"""
from __future__ import annotations
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote
from factory_adopter import MARKER_PREFIX
import factory_crash
import factory_issue_pr_guard as guard
import factory_lease_first as lease_first

PREFIX = "factory/work-checkpoints/"
SHA = re.compile(r"[a-f0-9]{40}")
META = re.compile(
    r"checkpoint\(factory\): worker ([1-9][0-9]*) run ([1-9][0-9]*) "
    r"(issue|pr) #([1-9][0-9]*) \((?:unreviewed recovery only|persisted work; validation pending)\)"
)
WORKFLOW = ".github/workflows/free-model-factory-entry.yml"


def api(endpoint: str, method: str = "GET", **fields: object) -> object:
    """Make a bounded API request, preserving boolean JSON request values."""
    cmd = ["gh", "api", "--method", method, endpoint, *(["--input", "-"] if fields else [])]
    payload = json.dumps(fields) if fields else None
    result = factory_crash.gh_with_retry(cmd, lambda: subprocess.run(
        cmd, input=payload, capture_output=True, text=True, timeout=45), stdin=payload)
    if result.returncode:
        raise RuntimeError(f"GitHub {method} {endpoint}: {result.stderr[:300]}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def obj(endpoint: str) -> dict:
    """Require an object response rather than accepting truncated/malformed data."""
    value = api(endpoint)
    if not isinstance(value, dict):
        raise RuntimeError(f"Expected GitHub object: {endpoint}")
    return value


def pages(endpoint: str) -> list[dict]:
    """Read complete lists, failing closed at a bounded pagination limit."""
    result = []
    for page in range(1, 101):
        join = "&" if "?" in endpoint else "?"
        data = api(f"{endpoint}{join}per_page=100&page={page}")
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise RuntimeError(f"Expected GitHub list: {endpoint}")
        result.extend(data)
        if len(data) < 100:
            return result
    raise RuntimeError("Checkpoint pagination exceeded bound; no destructive action")


def checkpoint_refs(repo: str, run_id: str | None = None) -> list[dict]:
    """Enumerate refs with GraphQL cursors, never REST's unsupported page=N.

    Searching by source run avoids a repository-wide branch scan for normal
    publication. A sweep visits every page; malformed/truncated cursors fail
    closed rather than publishing or retiring the wrong checkpoint.
    """
    owner, name = repo.split("/", 1)
    query = """
    query($owner: String!, $name: String!, $after: String, $run: String) {
      repository(owner: $owner, name: $name) {
        refs(refPrefix: "refs/heads/factory/work-checkpoints/",
             first: 100, after: $after, query: $run) {
          nodes { name target { oid } }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    result: list[dict] = []
    seen_refs: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(100):
        payload = api("graphql", "POST", query=query, variables={"owner": owner, "name": name, "after": cursor, "run": run_id})
        if not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("Checkpoint GraphQL ref query failed; retaining work")
        repository = (payload.get("data") or {}).get("repository")
        if not isinstance(repository, dict):
            raise RuntimeError("Checkpoint repository was not available")
        connection = repository.get("refs")
        if connection is None:
            if cursor is not None:
                raise RuntimeError("Missing checkpoint connection mid-pagination; retaining work")
            return result
        if not isinstance(connection, dict):
            raise RuntimeError("Malformed checkpoint refs response")
        nodes = connection.get("nodes")
        page_info = connection.get("pageInfo")
        if not isinstance(nodes, list) or not isinstance(page_info, dict):
            raise RuntimeError("Incomplete checkpoint refs response")
        for node in nodes:
            if not isinstance(node, dict):
                raise RuntimeError("Malformed checkpoint ref node")
            # GitHub returns Ref.name relative to refPrefix, e.g. "44242119390".
            relative = node.get("name")
            target = node.get("target")
            if (not isinstance(relative, str) or not relative or relative.startswith("/") or ".." in relative.split("/")
                    or not isinstance(target, dict) or not SHA.fullmatch(str(target.get("oid", "")))):
                raise RuntimeError("Invalid checkpoint ref; retaining work")
            branch = PREFIX + relative
            full_ref = "refs/heads/" + branch
            if full_ref in seen_refs:
                raise RuntimeError("Repeated checkpoint ref across pages; retaining work")
            seen_refs.add(full_ref)
            if run_id is None or branch == PREFIX + run_id or branch.endswith("/" + run_id):
                result.append({"ref": full_ref, "object": {"sha": target["oid"]}})
        has_next = page_info.get("hasNextPage")
        next_cursor = page_info.get("endCursor")
        if not isinstance(has_next, bool):
            raise RuntimeError("Missing checkpoint pagination state")
        if not has_next:
            return result
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise RuntimeError("Checkpoint cursor did not advance; retaining work")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise RuntimeError("Checkpoint cursor pagination exceeded bound; retaining work")


def verified_run(repo: str, run_id: str) -> dict:
    """Accept only this repository's canonical fixed-model worker runs."""
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Invalid factory run ID")
    run = obj(f"repos/{repo}/actions/runs/{run_id}")
    if (run.get("path", "").split("@", 1)[0] != WORKFLOW or run.get("repository", {}).get("full_name") != repo
            or run.get("head_repository", {}).get("full_name") != repo or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "main" or str(run.get("id")) != run_id):
        raise ValueError("Checkpoint does not belong to a trusted same-repository worker run")
    return run


def checkpoint(repo: str, run_id: str) -> dict | None:
    """Read the exact named remote ref and its complete checkpoint ancestry."""
    refs = checkpoint_refs(repo, run_id)
    refs = [ref for ref in refs if ref.get("ref") == f"refs/heads/{PREFIX}{run_id}" or ref.get("ref", "").endswith(f"/{run_id}")]
    if len(refs) > 1:
        raise ValueError("Ambiguous checkpoint refs for one run")
    if not refs:
        return None
    head = refs[0]["object"]["sha"]
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise ValueError("Invalid checkpoint SHA")
    tip = obj(f"repos/{repo}/git/commits/{head}")
    cursor = tip
    # Once a real worker resumes this branch its tip is an ordinary commit.
    # Discover immutable origin metadata without resetting/rejecting that work.
    for _ in range(200):
        message = cursor.get("message", "")
        match = META.fullmatch(message.splitlines()[0] if message else "")
        if match and match[2] == run_id:
            break
        parents = cursor.get("parents", [])
        if not parents:
            raise ValueError("No factory origin metadata on persisted branch")
        cursor = obj(f"repos/{repo}/git/commits/{parents[0]['sha']}")
    else:
        raise RuntimeError("Origin metadata search exceeded bound; retaining work")
    metadata = dict(re.findall(r"(?m)^([A-Za-z-]+): (.+)$", cursor.get("message", "")))
    common = {"head": head, "tree": tip["tree"]["sha"], "branch": refs[0]["ref"].removeprefix("refs/heads/"),
              "mode": match[3], "number": int(match[4]), "worker": match[1], "issue": metadata.get("Issue", ""),
              "model": metadata.get("Model", ""), "source": metadata.get("Model-source", ""),
              "origin_head": cursor.get("sha", head), "resumed": cursor.get("sha", head) != head}
    base = metadata.get("Base-commit", "")
    if SHA.fullmatch(base):
        comparison = obj(f"repos/{repo}/compare/{base}...{head}")
        if comparison.get("status") not in {"ahead", "identical"}:
            raise ValueError("Persisted base is not an ancestor")
        return {**common, "base": base}
    for _ in range(200):
        parents = cursor.get("parents", [])
        if len(parents) != 1:
            raise ValueError("Legacy checkpoint ancestry must be linear")
        parent = parents[0]["sha"]
        ancestor = obj(f"repos/{repo}/git/commits/{parent}")
        text = ancestor.get("message", "")
        previous = META.fullmatch(text.splitlines()[0] if text else "")
        if not previous or previous.groups() != match.groups():
            return {**common, "base": parent}
        cursor = ancestor
    raise RuntimeError("Origin ancestry exceeded bound; retaining branch")


def tree(repo: str, sha: str) -> dict[str, tuple[str, str, str]]:
    """Read all paths and modes; refuse GitHub's truncated recursive trees."""
    data = obj(f"repos/{repo}/git/trees/{sha}?recursive=1")
    if data.get("truncated") is not False:
        raise RuntimeError("Incomplete tree; retaining checkpoint")
    return {item["path"]: (item["sha"], item["mode"], item["type"])
            for item in data["tree"] if item["type"] != "tree"}


def incorporated(repo: str, saved: dict, destination: str) -> bool:
    """Prove every changed/deleted path's bytes and mode exist at destination."""
    base_tree = tree(repo, saved["base"])
    saved_tree = tree(repo, saved["tree"])
    target_tree = tree(repo, destination)
    changed = {path for path in base_tree.keys() | saved_tree.keys()
               if base_tree.get(path) != saved_tree.get(path)}
    return bool(changed) and all(target_tree.get(path) == saved_tree.get(path) for path in changed)


def recovery_prs(repo: str, branch_name: str) -> list[dict]:
    """Find draft handoff PRs by the exact same-repository head branch."""
    branch = quote(f"{repo.split('/', 1)[0]}:{branch_name}", safe="")
    return pages(f"repos/{repo}/pulls?state=all&head={branch}")


def marker(run_id: str) -> str:
    """Return the idempotency marker for links and metadata."""
    return f"<!-- factory-checkpoint-handoff:v1 run={run_id} -->"


OWNER_RE = re.compile(r"factory:(?:local|[1-9][0-9]*)")
STAGES = {"factory:building", "factory:review", "factory:changes-requested", "factory:ci",
          "factory:ready", "factory:blocked"}
HOLDS = {"factory:blocked", "needs-human", "do-not-merge", "security-review"}


def labels_of(value: dict) -> set[str]:
    """Read repository labels without trusting prose or commit metadata."""
    return {label["name"] for label in value.get("labels", [])}


def source_worker(run: dict) -> str:
    """Bind source identity to the trusted workflow's dispatch-derived run name."""
    found = re.fullmatch(r"Factory ([1-9][0-9]*)(?: · [^·]+?)? · fixed-model entry",
                        run.get("display_title", ""))
    if not found:
        raise ValueError("Canonical source run does not expose its dispatched factory")
    return found[1]


def check_write(repo: str, run_id: str, mode: str, number: int, worker: str,
                branch: str | None = None) -> bool:
    """Fence snapshot pushes on the actual active source assignment and owner.

    Lease-first ownership: a configured factory store owns the answer, so
    a store-held claim with no owner label blocks, an authoritatively
    empty store wins over a stale owner label, and an unreadable
    configured store fails closed. The worker-stage copy has no store
    configured and falls back to owner labels, exactly as before.
    """
    run = verified_run(repo, run_id)
    if run.get("status") == "completed" or source_worker(run) != worker:
        return False
    source = obj(f"repos/{repo}/issues/{number}")
    labels = labels_of(source)
    if source.get("state") != "open" or labels & HOLDS:
        return False
    owners = {label for label in labels if OWNER_RE.fullmatch(label)}
    if not lease_first.must_hold(lease_first.lookup(repo, number), worker, owners):
        return False
    if branch:
        for candidate in recovery_prs(repo, branch):
            if candidate.get("state") != "open":
                continue
            current = labels_of(obj(f"repos/{repo}/issues/{candidate['number']}"))
            foreign = lease_first.foreign_holder(
                lease_first.lookup(repo, int(candidate["number"])), worker,
                {label for label in current if OWNER_RE.fullmatch(label)})
            if current & HOLDS or foreign:
                return False
    if mode == "pr":
        pr = obj(f"repos/{repo}/pulls/{number}")
        return (pr.get("head", {}).get("repo", {}).get("full_name") == repo
                and pr.get("base", {}).get("ref") == "main" and pr.get("state") == "open")
    return "pull_request" not in source


def issue_for(repo: str, saved: dict, original: dict | None) -> dict:
    """Resolve the actual original issue rather than inventing a recovery task."""
    number = saved.get("issue", "")
    if not re.fullmatch(r"[1-9][0-9]*", str(number)):
        if saved["mode"] == "issue":
            number = saved["number"]
        elif original:
            found = re.search(r"(?im)\b(?:closes|fixes|resolves)\s+#([1-9][0-9]*)",
                              original.get("body", ""))
            if not found:
                found = re.match(r"factory/[0-9]+-([0-9]+)-", original["head"]["ref"])
            number = found[1] if found else ""
    if not re.fullmatch(r"[1-9][0-9]*", str(number)):
        raise ValueError("Original issue linkage is required for normal persisted work")
    issue = obj(f"repos/{repo}/issues/{number}")
    if "pull_request" in issue:
        raise ValueError("Original issue linkage resolves to a pull request")
    return issue


def work_body(issue: dict, saved: dict, run: dict, run_id: str) -> str:
    """Make the actual issue objective and incomplete work executable by any agent."""
    # Raw issue context can contain "Do not close #parent" or other directives.
    # Only the deliberate scoped linkage below may close an issue on merge.
    context = re.sub(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b", "reference",
                     issue.get("body") or issue["title"])
    return (f"Closes #{issue['number']}.\n\n"
            f"{marker(run_id)}\n\n"
            f"Model: {saved['model']}\n"
            f"Worker: opencode-free-model-factory-{saved['worker']}\n"
            f"Source run: {run['html_url']}\n\n"
            "Owner objective and acceptance criteria (original issue):\n\n"
            f"{context}\n\n"
            "## Continuation\n\n"
            "This is the actual issue implementation PR. Continue fixing this branch. "
            "Work is persisted before validation; a model interruption or failed local check "
            "leaves this same PR available for another factory or interactive agent.\n\n"
            "Validation: incomplete until current-commit local checks, required CI and independent "
            "review pass. Publication is not approval or evidence of issue completion.\n")


def ready(repo: str, pr: dict) -> None:
    """Convert legacy generated drafts into ordinary resumable work PRs."""
    if pr.get("draft"):
        api("graphql", "POST", query=(
            "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id})"
            "{pullRequest{id isDraft}}}"), variables={"id": pr["node_id"]})


def validation_marker(run_id: str, head: str) -> str:
    """Identify actual local validation of an immutable persisted head."""
    return f"<!-- factory-persisted-validation:v1 run={run_id} head={head} -->"


def validated_head(repo: str, pr: dict, run_id: str) -> bool:
    """Only a trusted current-commit wrapper record can preserve validation state."""
    wanted = validation_marker(run_id, pr["head"]["sha"])
    comments = pages(f"repos/{repo}/issues/{pr['number']}/comments")
    return any(comment.get("user", {}).get("login") == "github-actions[bot]" and comment.get("body", "").strip() == wanted for comment in comments)


def newer_worker_run(repo: str, run: dict, worker: str) -> bool:
    """Fence old-run reconciliation against later sessions of the same factory.

    GitHub lists newest runs first. An incomplete bounded view is uncertainty,
    never permission to release an owner from an older execution.
    """
    data = obj(f"repos/{repo}/actions/workflows/free-model-factory-entry.yml/runs?per_page=100")
    runs = data.get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        return True
    source_id = int(run["id"])
    # Titles may carry the model (``Factory N · MODEL · fixed-model entry``).
    title = re.compile(rf"Factory {re.escape(str(worker))}(?: · [^·]+?)? · fixed-model entry")
    if any(title.fullmatch(str(item.get("display_title") or "")) and int(item["id"]) > source_id for item in runs):
        return True
    return min(int(item["id"]) for item in runs) > source_id


def set_work_labels(repo: str, pr: dict, issue: dict | None, saved: dict, run: dict,
                    *, validated: bool, source_ended: bool = False) -> str:
    """Maintain one truthful owner/stage without stealing a newer live lease.

    Lease-first like ``check_write``: a configured store's holder (or an
    unreadable configured store, fail closed) decides whose lease this
    would steal; owner labels decide only when no store is configured.
    """
    owner = f"factory:{saved['worker']}"
    source = issue if saved["mode"] == "issue" else obj(f"repos/{repo}/issues/{saved['number']}")
    source_labels = labels_of(source)
    source_owners = {label for label in source_labels if OWNER_RE.fullmatch(label)}
    pr_labels = labels_of(obj(f"repos/{repo}/issues/{pr['number']}"))
    pr_owners = {label for label in pr_labels if OWNER_RE.fullmatch(label)}
    source_lease = lease_first.lookup(repo, int(source["number"]))
    pr_lease = lease_first.lookup(repo, int(pr["number"]))
    if (lease_first.foreign_holder(source_lease, saved["worker"], source_owners) or source_labels & HOLDS
            or pr_labels & HOLDS or lease_first.foreign_holder(pr_lease, saved["worker"], pr_owners)):
        return "another live owner or hold preserved"
    if (run.get("status") == "completed" and (lease_first.any_holder(source_lease, source_owners)
            or lease_first.any_holder(pr_lease, pr_owners))
            and newer_worker_run(repo, run, saved["worker"])):
        return "later factory execution or incomplete run view preserved"
    # A newer ordinary commit or lease belongs to its resumed worker, even if
    # that worker happens to have the same factory identity as this old run.
    if saved.get("resumed") or pr["head"]["sha"] != saved["head"]:
        return "resumed work and stage preserved"
    active = run.get("status") != "completed" and not source_ended
    if active and not lease_first.must_hold(source_lease, saved["worker"], source_owners):
        return "source assignment released; no ownership inferred from old metadata"
    expected_owner = owner if active else "factory:unowned"
    stage = "factory:review" if validated else (
        "factory:building" if active else "factory:changes-requested")
    for target, is_issue in ((pr, False), (issue, True)):
        if target is None:
            continue
        current = obj(f"repos/{repo}/issues/{target['number']}")
        current_labels = labels_of(current)
        owners = {label for label in current_labels if OWNER_RE.fullmatch(label)}
        # Lease-first per target: foreign/unreadable store preserves labels.
        target_lease = lease_first.lookup(repo, int(target["number"]))
        if lease_first.foreign_holder(target_lease, saved["worker"], owners) \
                or current_labels & HOLDS:
            continue
        # Once released, another controller may have advanced this stage.
        if (not active and not owners and "factory:building" not in current_labels
                and current_labels & STAGES):
            continue
        labels = {label for label in current_labels if label not in STAGES and label != "factory:unowned"
                  and not OWNER_RE.fullmatch(label) and not (is_issue and label.startswith("ralph-status:"))}
        labels |= {"factory", stage, expected_owner}
        if is_issue:
            labels.add("ralph-status:in-review" if not active else "ralph-status:in-progress")
        api(f"repos/{repo}/issues/{target['number']}/labels", "PUT", labels=sorted(labels))
    return f"{stage}/{expected_owner}"


def record_producer(repo: str, pr: dict, saved: dict) -> None:
    """Use the canonical trusted controller for actual current-commit authorship."""
    head = pr["head"]["sha"]
    if head != saved["head"] or saved.get("resumed"):
        return  # An ordinary later commit belongs to its actual later producer.
    comments = pages(f"repos/{repo}/issues/{pr['number']}/comments")
    needle = (f"<!-- {MARKER_PREFIX}-factory-head-contributor-v1:pr-{pr['number']}:"
              f"head-{head}:worker-{saved['worker']}:epoch-")
    if any(comment.get("user", {}).get("login") == "github-actions[bot]"
           and comment.get("body", "").startswith(needle) for comment in comments):
        return
    controller = os.environ.get("TRUSTED_REVIEW_CONTROLLER")
    if not controller:
        controller = str(Path(__file__).with_name("factory-review-controller.py"))
    result = subprocess.run(["python3", controller, "record-contribution", "--worker", saved["worker"],
                             "--pr", str(pr["number"]), "--head", head], capture_output=True, text=True, timeout=90,
                            env={**os.environ, "GITHUB_REPOSITORY": repo})
    if result.returncode:
        raise RuntimeError("Canonical current-commit producer recording failed; retry required")


def handoff_comment(repo: str, pr: dict, saved: dict, run: dict, run_id: str) -> None:
    """Leave actionable saved-head and validation evidence on the same issue PR."""
    tag = f"<!-- factory-persisted-handoff:v1 run={run_id} head={saved['head']} -->"
    comments = pages(f"repos/{repo}/issues/{pr['number']}/comments")
    if any(tag in comment.get("body", "") for comment in comments):
        return
    api(f"repos/{repo}/issues/{pr['number']}/comments", "POST", body=(
        f"{tag}\nPersisted work from Factory {saved['worker']} "
        f"(`{saved['model']}`), [source run]({run['html_url']}).\n"
        f"Saved head: `{saved['head']}` on `{saved['branch']}`.\n"
        "If this legacy tracking head is not yet on the work branch, fetch that ref "
        "and reconcile its changes here without replacing another owner’s work.\n"
        "Continue this issue PR and its existing acceptance criteria. Local validation "
        "is incomplete unless a current-commit wrapper validation record says otherwise. "
        "If the source run exited, fixes are available for the next eligible agent."
    ))


def via_label(source: str, model: str) -> str:
    """Match worker_via_label in free-model-factory-worker-primitives.sh."""
    short = model.rsplit("/", 1)[-1].removesuffix(":free")
    return f"via:{source}/{short}"[:50]


def mark_via(repo: str, targets: list[dict | None], saved: dict) -> None:
    """Show the model whose saved bytes are the current tip of the work."""
    source, model = saved.get("source", ""), saved.get("model", "")
    if not source or source == "unknown" or not model or model == "unknown-model":
        return
    name = via_label(source, model)
    try:
        api(f"repos/{repo}/labels", "POST", name=name, color="c5def5",
            description="Factory provider and model currently working on this")
    except RuntimeError:
        pass
    for target in targets:
        if target is None:
            continue
        number = target["number"]
        try:
            current = labels_of(obj(f"repos/{repo}/issues/{number}"))
            if name not in current:
                api(f"repos/{repo}/issues/{number}/labels", "POST", labels=[name])
            for old in sorted(label for label in current if label.startswith("via:") and label != name):
                api(f"repos/{repo}/issues/{number}/labels/{quote(old, safe='')}", "DELETE")
        except RuntimeError as exc:
            print(f"::warning::Could not set {name} on #{number}: {exc}", file=sys.stderr)


def publish(repo: str, run_id: str, *, cleanup: bool = False, source_ended: bool = False) -> dict:
    """Persist ordinary issue work, preserving live ownership and real merge gates."""
    run = verified_run(repo, run_id)
    saved = checkpoint(repo, run_id)
    if saved is None:
        return {"saved": False, "published": False, "validated": False}
    if source_worker(run) != saved["worker"]:
        raise ValueError("Snapshot producer does not match trusted source dispatch")
    original = obj(f"repos/{repo}/pulls/{saved['number']}") if saved["mode"] == "pr" else None
    try:
        issue = issue_for(repo, saved, original)
    except ValueError:
        # An existing PR without a linked issue still takes repairs on its own branch.
        if original is None:
            raise
        issue = None
    branches = recovery_prs(repo, saved["branch"])
    if original:
        if (original.get("head", {}).get("repo", {}).get("full_name") != repo
                or original.get("base", {}).get("ref") != "main"):
            raise ValueError("Existing work must target same-repository main")
        pr = original
        # Legacy side PRs/refs retain their bytes until incorporation is proven.
        # No background reconciliation writes the original PR's branch.
    else:
        open_prs = [pr for pr in branches if pr.get("state") == "open"]
        if len(open_prs) > 1:
            raise RuntimeError("Multiple PRs for persisted branch; ownership requires reconciliation")
        if open_prs:
            pr = obj(f"repos/{repo}/pulls/{open_prs[0]['number']}")
        elif branches:
            pr = obj(f"repos/{repo}/pulls/{branches[0]['number']}")
            if cleanup and pr.get("merged"):
                return retire(repo, run_id, saved, [pr], pr["merge_commit_sha"])
            return {"saved": True, "published": False, "validated": False,
                    "work_pr": pr["number"], "detail": "closed issue work retained"}
        else:
            if run.get("status") != "completed" and not check_write(
                    repo, run_id, saved["mode"], saved["number"], saved["worker"]):
                raise RuntimeError("Source assignment no longer owns this persisted work")
            if rival := guard.rival_pr(repo, issue["number"], saved["branch"], pages):
                return guard.skipped(rival)
            pr = api(f"repos/{repo}/pulls", "POST", title=issue["title"], head=saved["branch"], base="main",
                     body=work_body(issue, saved, run, run_id), draft=False)
            if not isinstance(pr, dict):
                raise RuntimeError("GitHub did not return the normal issue PR")
    if pr.get("state") != "open":
        if cleanup and original and incorporated(repo, saved, pr.get("merge_commit_sha") or
                                                pr["head"]["sha"]):
            return retire(repo, run_id, saved, branches, pr["head"]["sha"])
        return {"saved": True, "published": False, "validated": False,
                "work_pr": pr["number"], "detail": "closed work retained"}
    generated = pr.get("title", "").startswith("Recovery:") or pr.get("draft")
    if generated:
        if issue is not None:
            api(f"repos/{repo}/pulls/{pr['number']}", "PATCH", title=issue["title"],
                body=work_body(issue, saved, run, run_id), base="main")
        ready(repo, pr)
    complete = validated_head(repo, pr, run_id)
    stage = set_work_labels(repo, pr, issue, saved, run, validated=complete, source_ended=source_ended)
    # Original repair bytes are already pushed atomically by the live writer.
    # Legacy saved refs not yet incorporated remain linked and never overwrite
    # a newer worker's assigned branch during background reconciliation.
    if not saved.get("resumed") and pr["head"]["sha"] == saved["head"]:
        mark_via(repo, [pr, issue], saved)
    record_producer(repo, pr, saved)
    handoff_comment(repo, pr, saved, run, run_id)
    result = {"saved": True, "published": True, "validated": complete, "checkpoint_sha": saved.get("origin_head", saved["head"]),
              "work_pr": pr["number"], "recovery_pr": pr["number"], "work_branch": pr["head"]["ref"],
              "checkpoint_branch": saved["branch"], "stage": stage}
    if cleanup and original and saved["branch"] != pr["head"]["ref"]:
        if incorporated(repo, saved, pr["head"]["sha"]):
            retired = retire(repo, run_id, saved, branches, pr["head"]["sha"])
            result["tracking_retired"] = retired.get("retired", False)
    return result


def retire(repo: str, run_id: str, saved: dict, prs: list[dict], destination: str) -> dict:
    """Retire only tracking refs or a merged/discarded canonical work branch."""
    run = verified_run(repo, run_id)
    current = checkpoint(repo, run_id)
    if run.get("status") != "completed" or not current or current["head"] != saved["head"]:
        return {"saved": True, "published": bool(prs), "validated": False, "detail": "live or moved persisted work retained"}
    for pr in prs:
        live = obj(f"repos/{repo}/pulls/{pr['number']}")
        labels = labels_of(live)
        held = lease_first.any_holder(lease_first.lookup(repo, int(pr["number"])),
                                      {label for label in labels if OWNER_RE.fullmatch(label)})
        if (labels & HOLDS or held
                or (live.get("head", {}).get("ref") == saved["branch"]
                    and live.get("state") == "open")):
            return {"saved": True, "published": True, "validated": False,
                    "detail": "canonical work or live ownership retained"}
    if not SHA.fullmatch(destination) or not incorporated(repo, saved, destination):
        return {"saved": True, "published": bool(prs), "validated": False, "detail": "saved bytes not proven incorporated; retained"}
    api(f"repos/{repo}/git/refs/heads/{quote(saved['branch'], safe='/')}", "DELETE")
    return {"saved": True, "published": bool(prs), "validated": False, "retired": True, "incorporated_at": destination}


def record_delivery(repo: str, run_id: str, saved: dict, delivered_pr: int) -> dict:
    """Record actual local checks separately from persistence, keeping the same PR."""
    pr = obj(f"repos/{repo}/pulls/{delivered_pr}")
    head = pr.get("head", {}).get("sha", "")
    if pr.get("head", {}).get("repo", {}).get("full_name") != repo or not SHA.fullmatch(head):
        raise ValueError("Validated handoff must target same-repository work")
    comparison = obj(f"repos/{repo}/compare/{saved['head']}...{head}")
    if comparison.get("status") not in {"ahead", "identical"}:
        raise ValueError("Validated handoff must include persisted ancestry")
    if not incorporated(repo, saved, pr["head"]["sha"]):
        raise ValueError("Validated handoff is missing persisted work")
    tag = validation_marker(run_id, pr["head"]["sha"])
    if not validated_head(repo, pr, run_id):
        api(f"repos/{repo}/issues/{pr['number']}/comments", "POST", body=tag)
    return {"saved": True, "published": True, "validated": True,
            "work_pr": pr["number"], "recovery_pr": pr["number"],
            "work_branch": pr["head"]["ref"], "checkpoint_sha": saved.get("origin_head", saved["head"]),
            "checkpoint_branch": saved["branch"]}


def enrich_outcome(path: Path, result: dict) -> None:
    """Add verified persistence without rewriting the worker's failing outcome."""
    outcome = json.loads(path.read_text())
    outcome.update({f"checkpoint_{key}": result.get(key, False)
                    for key in ("saved", "published", "validated")})
    outcome["work_pr"] = outcome["recovery_pr"] = result.get("work_pr", "")
    outcome["checkpoint_sha"] = result.get("checkpoint_sha", "")
    path.write_text(json.dumps(outcome) + "\n")


def main() -> int:
    """Publish one source run, reconcile completed work, or sweep known refs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--outcome", type=Path)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--delivered-pr", type=int)
    parser.add_argument("--check-write", action="store_true")
    parser.add_argument("--source-ended", action="store_true")
    parser.add_argument("--mode", choices=("issue", "pr"))
    parser.add_argument("--number", type=int)
    parser.add_argument("--worker")
    parser.add_argument("--work-branch")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("Invalid repository")
    if args.check_write:
        if not (args.run_id and args.mode and args.number and args.worker):
            parser.error("--check-write requires run, mode, number and worker")
        return int(not check_write(args.repo, args.run_id, args.mode, args.number, args.worker,
                                   args.work_branch))
    ids = [args.run_id] if args.run_id else []
    if args.sweep:
        refs = checkpoint_refs(args.repo)
        ids = sorted({ref["ref"].rsplit("/", 1)[-1] for ref in refs})
    if not ids and not args.sweep:
        parser.error("--run-id or --sweep is required")
    results = []
    failed = False
    for run_id in ids:
        try:
            result = publish(args.repo, run_id, cleanup=args.cleanup,
                             source_ended=args.source_ended)
            if args.delivered_pr and result.get("saved"):
                saved = checkpoint(args.repo, run_id)
                if saved:
                    result = record_delivery(args.repo, run_id, saved, args.delivered_pr)
            result["run_id"] = run_id
            results.append(result)
            if args.state_file:
                args.state_file.write_text(json.dumps(result) + "\n")
            if args.outcome:
                enrich_outcome(args.outcome, result)
        except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            failed = True
            result = {"run_id": run_id, "error": str(error)}
            if args.outcome:
                try:
                    saved = checkpoint(args.repo, run_id)
                    result["saved"] = bool(saved and source_worker(verified_run(args.repo, run_id)) == saved["worker"])
                    if result["saved"]:
                        result["checkpoint_sha"] = saved.get("origin_head", saved["head"])
                    enrich_outcome(args.outcome, result)
                except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
                    pass  # Independent reconciliation retries; never invent proof.
            results.append(result)
    print(json.dumps(results, indent=2))
    return int(failed)


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
