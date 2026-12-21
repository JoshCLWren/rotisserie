"""Factory Board: one live ranked queue for workers (derived view, single writer)."""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console

REPO = "JoshCLWren/comic-pile"
OWNER = "JoshCLWren"
NAME = "comic-pile"
DISCUSSION_ID = "D_kwDOQxSQh84AsWfw"
TITLE = "Factory Board (LIVE view) — work ready to be claimed"


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "board",
        help="refresh the live factory-board discussion (ranked PR queue)",
        description=(
            "Regenerate the Factory Board discussion from live GitHub state. "
            "The board is a derived view (issues/PRs/labels are source of truth). "
            "Single writer: this command unlocks, updates, and relocks the discussion."
        ),
    )
    parser.add_argument("--print", dest="print_only", action="store_true",
                        help="print the generated board body; do not post")
    _common(parser)


def _run(cmd: list[str]) -> str:
    r = subprocess.run(cmd, text=True, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


def _gh_json(args: list[str]) -> object:
    return json.loads(_run(["gh", *args]))


def _first_linked_issue(body: str | None, title: str | None) -> int | None:
    text = (body or "") + " " + (title or "")
    m = re.search(r"#(\d{3,5})\b", text)
    return int(m.group(1)) if m else None


def _owned(factory: list[str], agents: list[str]) -> str:
    has_agent = bool(agents)
    has_numeric_factory = any(f.startswith("factory:") and f.split(":", 1)[1].isdigit() for f in factory)
    has_claimed = "factory:claimed" in factory
    has_unowned = "factory:unowned" in factory
    if has_agent and has_unowned:
        return "CONFLICT"
    if has_claimed and not has_agent:
        return "CONFLICT"
    if has_agent or has_numeric_factory or has_claimed:
        return "yes"
    return "no"


def _latest_cr(pr: dict) -> dict | None:
    for rv in reversed(pr.get("reviews") or []):
        if rv.get("state") == "CHANGES_REQUESTED":
            body = re.sub(r"\s+", " ", ((rv.get("body") or "").strip()))
            sha = ((rv.get("commit") or {}).get("oid") or "")
            return {"body": (body[:220] + "…") if len(body) > 220 else body, "sha": sha[:10], "full_sha": sha}
    return None


def _ci_state(pr: dict) -> str:
    rollup = pr.get("statusCheckRollup") or []
    if not rollup:
        return "none"
    states: list[tuple[str | None, str | None]] = []
    for c in rollup:
        if c.get("__typename") == "CheckRun":
            states.append((c.get("status"), c.get("conclusion")))
        elif c.get("__typename") == "StatusContext":
            states.append((c.get("state"), c.get("state")))
    pending = any(s in ("IN_PROGRESS", "QUEUED", "PENDING", "WAITING") for s, _ in states)
    failing = any(c in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED") or s in ("FAILURE", "ERROR") for s, c in states)
    success = all((c in ("SUCCESS", "SKIPPED", "NEUTRAL") or s == "SUCCESS") for s, c in states) and bool(states)
    if failing:
        return "failing"
    if pending:
        return "pending"
    if success:
        return "green"
    return "mixed"


def _deploy_status(repo: str) -> str:
    try:
        runs = _gh_json(["run", "list", "--repo", repo, "--workflow", "Deploy Production", "--limit", "1",
                         "--json", "status,conclusion,headSha,createdAt,displayTitle,url"])
        if not runs:
            return "unknown"
        r = runs[0]
        return f"{r.get('conclusion') or r.get('status')} on {r['headSha'][:8]} ({r['createdAt'][:16]}Z)"
    except Exception as e:
        return f"unknown ({e.__class__.__name__})"


def _head_commit_model(repo: str, sha: str) -> str:
    try:
        msg = _run(["gh", "api", f"repos/{repo}/commits/{sha}", "--jq", ".commit.message"])
    except Exception:
        return ""
    m = re.search(r"(?mi)^Model:\s*(.+)$", msg or "")
    return m.group(1).strip() if m else ""


def _unresolved_threads_batch(repo: str, numbers: list[int]) -> dict[int, int | None]:
    if not numbers:
        return {}
    owner, name = repo.split("/", 1)
    fields = " ".join([f"p{n}: pullRequest(number:{n}){{reviewThreads(first:50){{nodes{{isResolved}}}}}}" for n in numbers])
    q = "query { repository(owner:\"" + owner + "\", name:\"" + name + "\") { " + fields + " } }"
    try:
        data = _gh_json(["api", "graphql", "-f", "query=" + q])
        out: dict[int, int | None] = {}
        for n in numbers:
            node = (((data.get("data") or {}).get("repository") or {}).get(f"p{n}")) or {}
            threads = ((node.get("reviewThreads") or {}).get("nodes") or [])
            out[n] = sum(1 for t in threads if not t.get("isResolved"))
        return out
    except Exception:
        return {n: None for n in numbers}


def _action_for(pr: dict, own: str, issue_owner: str | None, via_count: int) -> tuple[str, str, list[str], list[str], bool, bool]:
    n = pr["number"]
    review = pr.get("reviewDecision") or "NONE"
    merge = pr.get("mergeStateStatus") or "UNKNOWN"
    labels = [l["name"] for l in pr.get("labels", [])]
    cr = _latest_cr(pr)
    cis = _ci_state(pr)
    reasons: list[str] = []
    req_caps = ["github_read"]
    req_indep = False
    ext_elig = True

    if own == "CONFLICT" or issue_owner == "CONFLICT":
        return "BLOCKED", "Ownership labels conflict (agent/factory/unowned mismatch). Coordinator resolves; do not claim.", reasons + ["ownership_conflict"], req_caps, False, False
    if own == "yes" or issue_owner == "yes":
        return "OWNED", "Owned/claimed — skip unless you are the owner.", reasons + ["owned"], req_caps, False, False
    if n == 7698:
        return "COORDINATOR-ONLY", "Superseded by merged #7697 (same migration fix) — close as superseded with evidence. Do not merge both.", ["coordinator_only"], req_caps, False, False
    if "factory:migration-wait" in labels:
        reasons.append("migration_wait")
    if merge == "DIRTY":
        reasons.append("dirty")

    if review == "CHANGES_REQUESTED":
        req_caps = ["github_read", "github_write", "code_edit"]
        msg = cr["body"] if cr else "Read latest CHANGES_REQUESTED review."
        if cr and cr.get("full_sha") and cr["full_sha"] != pr["headRefOid"]:
            reasons.append("repair_pushed_since_cr")
            msg = f"Repair may already be pushed since CR @{cr['sha']} (current head {pr['headRefOid'][:10]}). Re-read CR vs current head; only fix what remains. {msg}"
        if cis == "pending":
            reasons.append("ci_pending")
        if cis == "failing":
            reasons.append("ci_failing")
        aclass = "REBASE" if merge == "DIRTY" else ("AWAITING_CI" if cis == "pending" and not cr else "REPAIR")
        if merge == "DIRTY":
            return "REBASE", "Merge main into branch (DIRTY), preserve both intents, rerun checks, then address remaining CR: " + msg, reasons, req_caps, False, True
        return aclass, f"Address CR at exact current head, rerun checks, request fresh independent review. CR: {msg}", reasons, req_caps, False, True

    if review != "APPROVED":
        req_caps = ["github_read", "github_write", "review"]
        req_indep = True
        if cis == "pending":
            reasons.append("ci_pending")
        if cis == "failing":
            reasons.append("ci_failing")
        aclass = "AWAITING_CI" if cis == "pending" else "REVIEW"
        instruction = "Independent review at exact head. Verify acceptance + CI by name. Post formal review (`Model:` + verdict). Do not self-review / do not review if you share head author's model. Formal approval is posted by RotisserieOven (or mirrored from a JoshCLWren approval comment); never native-approve as PR author account."
        if cis == "failing":
            instruction = "CI is failing — only review if failure is unrelated and clearly named; otherwise fix/hold. " + instruction
        return aclass, instruction, reasons, req_caps, True, True

    req_caps = ["github_read", "github_write", "merge"]
    if merge in ("CLEAN", "UNSTABLE"):
        if cis == "pending":
            return "AWAITING_CI", "Approved; CI pending at exact head. Wait for green CI by name, then merge if basis allows.", reasons + ["ci_pending"], req_caps, False, True
        if cis == "failing":
            return "BLOCKED", "Approved but CI failing — name failing checks and fix/rerun per policy before merge.", reasons + ["ci_failing"], req_caps, False, True
        return "MERGE-READY", "Approved + CI green — verify exact-head CI by name and merge basis live, then merge. Do not merge into red/pending/stale-approval state.", reasons, req_caps, False, True
    return "BLOCKED", f"Approved but merge={merge}; name exact blocker (conflicts/base branch/checks) before acting.", reasons + ["merge_" + merge.lower()], req_caps, False, True


def build_board(repo: str = REPO) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')
    prs = _gh_json(["pr", "list", "--repo", repo, "--state", "open", "--limit", "60",
                    "--json", "number,title,url,headRefOid,reviewDecision,mergeStateStatus,isDraft,author,labels,updatedAt,reviews,statusCheckRollup,body"])
    dep = _deploy_status(repo)
    unresolved = _unresolved_threads_batch(repo, [pr["number"] for pr in prs])
    rows = []
    for pr in prs:
        labels = [l["name"] for l in pr.get("labels", [])]
        factory = [l for l in labels if l.startswith("factory:")]
        agents = [l for l in labels if l.startswith("agent:")]
        via = [l for l in labels if l.startswith("via:")]
        own = _owned(factory, agents)
        issue = _first_linked_issue(pr.get("body"), pr.get("title"))
        issue_owner = None
        if issue:
            try:
                idata = _gh_json(["issue", "view", str(issue), "--repo", repo, "--json", "labels,state"])
                il = [l["name"] for l in idata.get("labels", [])]
                issue_owner = _owned([l for l in il if l.startswith("factory:")], [l for l in il if l.startswith("agent:")])
            except Exception:
                issue_owner = "unknown"
        cr = _latest_cr(pr)
        aclass, instruction, reasons, req_caps, req_indep, ext_elig = _action_for(pr, own, issue_owner, len(via))
        model = _head_commit_model(repo, pr["headRefOid"])
        if req_indep and model:
            reasons.append(f"reviewer_must_not_match_head_model:{model}")
        ut = unresolved.get(pr["number"])
        if ut:
            reasons.append(f"unresolved_review_threads:{ut}")
        ext_elig_final = ext_elig and aclass not in ("OWNED", "CONFLICT", "COORDINATOR-ONLY")
        rows.append({
            "rank": 0,
            "pr": pr["number"],
            "title": pr["title"],
            "url": pr["url"],
            "head_sha": pr["headRefOid"][:10],
            "checked_at": now,
            "pr_author_login": (pr.get("author") or {}).get("login", ""),
            "head_author_model": model,
            "owned": own,
            "linked_issue": issue,
            "linked_issue_owner": issue_owner,
            "review": pr.get("reviewDecision") or "NONE",
            "merge": pr.get("mergeStateStatus") or "UNKNOWN",
            "ci": _ci_state(pr),
            "via_count": len(via),
            "action_class": aclass,
            "action": instruction,
            "last_change_request_sha": (cr or {}).get("sha", "")[:10],
            "unresolved_threads": ut,
            "required_capabilities": req_caps,
            "requires_independent_identity": req_indep,
            "external_worker_eligible": ext_elig_final,
            "ineligibility_reasons": reasons,
        })

    order = {"REVIEW": 0, "MERGE-READY": 1, "FIX-CR": 2, "REBASE": 3, "AWAITING_CI": 4, "BLOCKED": 5, "COORDINATOR-ONLY": 6, "OWNED": 7, "CONFLICT": 8}
    pr_updated = {p["number"]: p.get("updatedAt", "") for p in prs}
    rows.sort(key=lambda r: (order.get(r["action_class"], 9), 0 if r["external_worker_eligible"] else 1, 0 if r["owned"] == "no" else 1, r["via_count"], -r["pr"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["action_class"]] = counts.get(r["action_class"], 0) + 1
    metrics = {
        "total_open_prs": len(rows),
        "external_worker_executable": sum(1 for r in rows if r["external_worker_eligible"]),
        "owned_or_conflict": sum(1 for r in rows if r["owned"] in ("yes", "CONFLICT") or r["linked_issue_owner"] in ("yes", "CONFLICT")),
        "awaiting_ci": sum(1 for r in rows if r["ci"] == "pending"),
        "failing_ci": sum(1 for r in rows if r["ci"] == "failing"),
        "by_class": counts,
    }
    return {"snapshot_at": now, "deploy": dep, "metrics": metrics, "source": "gh pr list --state open + live label/read + commit trailer + review threads", "queue": rows}


def render_markdown(data: dict) -> str:
    rows = data["queue"]
    metrics = data["metrics"]
    lines = []
    for r in rows:
        li = f"#{r['linked_issue']}({r['linked_issue_owner']})" if r["linked_issue"] else "-"
        elig = "yes" if r["external_worker_eligible"] else "no"
        reasons = "; ".join(r["ineligibility_reasons"]) if r["ineligibility_reasons"] else ""
        action = r["action"] + (f" (skip: {reasons})" if reasons and not r["external_worker_eligible"] else "")
        lines.append(f"| {r['rank']} | [#{r['pr']} {r['title']}]({r['url']}) | `{r['head_sha']}` | {r['owned']} | {li} | {r['review']}/{r['merge']}/{r['ci']} | {r['action_class']} | ext:{elig} | {action} |")
    table = "\n".join(lines) if lines else "| - | (no open PRs) | - | - | - | - | - | - | - |"
    machine = json.dumps(data, indent=2)
    return f"""# Factory Board (LIVE view) — work ready to be claimed

> **Read-only derived view, not source of truth.** Source of truth = GitHub issue/PR state + `factory:*` labels + baste leases/store. Regenerated in place by a single-writer command/automation.
>
> **Snapshot:** {data['snapshot_at']} · **Deploy:** {data['deploy']}
> **If snapshot >30 min old, or a row's head SHA differs from live, treat as stale. Live state wins.**

## Fleet metrics

- Open PRs: **{metrics['total_open_prs']}** · external-worker executable now: **{metrics['external_worker_executable']}** · owned/conflict: **{metrics['owned_or_conflict']}** · CI pending: **{metrics['awaiting_ci']}** · CI failing: **{metrics['failing_ci']}**
- By class: {", ".join(f"{k}={v}" for k,v in sorted(metrics['by_class'].items()))}

## Queue (ranked — work top to bottom)

| Rank | PR | Head | Owned? | Linked issue | Review/Merge/CI | Class | Ext? | One concrete instruction |
|---:|---|---|---|---|---|---|---|---|
{table}

## Claim / act rules (NO baste required)

External agents usually **do not have `baste`**. Use GitHub labels/PRs directly.

1. **Read the PR live first** (exact head SHA, CI by name, reviews, mergeability, labels). If live head SHA != board SHA, re-read and ignore this row.
2. **Ownership precedence:** owned if **any** `agent:*` or numeric `factory:<digits>` label is present (even if `factory:unowned` also appears = CONFLICT; do not claim, report it). Also `factory:claimed` with no `agent:*` = CONFLICT. Check the linked issue too.
3. **Claim atomically:** add your own unique `agent:<name>-<4chars>` label, then reread labels. If another owner appeared, remove only your label and pick another item.
4. **Do the work.** Post evidence on the target PR/issue (exact head SHA, checks/CI observed, verdict). Include `Model:` on every comment/review/commit. **Any approval counts as approval, regardless of GitHub's native approval state.** A verdict/comment from the same account that wrote the code still counts as a formal factory approval. Do not block on inability to click native GitHub Approve — post the review/comment with `Verdict: approve` (or `changes-requested`) and the exact head SHA. Formal approval may also be mirrored by `RotisserieOven`.
5. **Release:** remove only your own `agent:*` label and leave a handoff comment (head SHA, what changed, blocker/next step). No comments here.

Rules: `AGENTS.md` + `docs/AUTONOMOUS_FACTORY_POLICY.md`.

## Machine-readable queue

```json
{machine}
```
"""


def publish(repo: str, body: str) -> str:
    subprocess.run(["gh", "api", "graphql", "-f", "query=mutation($id:ID!){ unlockLockable(input:{lockableId:$id}) { unlockedRecord { __typename } } }", "-f", "id=" + DISCUSSION_ID], text=True, capture_output=True)
    mutation = 'mutation($id:ID!,$title:String!,$body:String!){ updateDiscussion(input:{discussionId:$id,title:$title,body:$body}){ discussion{ number updatedAt } } }'
    out = _run(["gh", "api", "graphql", "-f", "query=" + mutation, "-f", "id=" + DISCUSSION_ID, "-f", "title=" + TITLE, "-f", "body=" + body])
    subprocess.run(["gh", "api", "graphql", "-f", "query=mutation($id:ID!){ lockLockable(input:{lockableId:$id}) { lockedRecord { __typename } } }", "-f", "id=" + DISCUSSION_ID], text=True, capture_output=True)
    return out


def render(console: Console, data: dict) -> None:
    metrics = data["metrics"]
    console.heading(f"Factory board snapshot {data['snapshot_at']}")
    console.line(f"Deploy: {data['deploy']}")
    console.line(f"Open PRs: {metrics['total_open_prs']}  executable: {metrics['external_worker_executable']}  owned/conflict: {metrics['owned_or_conflict']}")
    for r in data["queue"][:10]:
        console.line(f"  {r['rank']:>2}. #{r['pr']} {r['action_class']} ext={'yes' if r['external_worker_eligible'] else 'no'}  {r['title'][:70]}")


async def cmd_board(ctx: Context, args: argparse.Namespace) -> Outcome:
    repo = str(getattr(args, "repo", REPO) or REPO)
    data = build_board(repo)
    console = Console.use()
    if args.json:
        console.data(data)
        return Outcome(Result(payload=data), exit_code=EXIT_OK)
    body = render_markdown(data)
    if args.print_only:
        render(console, data)
        console.line("")
        console.line(body)
        return Outcome(Result(payload={"snapshot_at": data["snapshot_at"], "rows": len(data["queue"]), "printed": True}), exit_code=EXIT_OK)
    publish(repo, body)
    render(console, data)
    console.line(f"Updated discussion #{7704}")
    return Outcome(Result(payload={"snapshot_at": data["snapshot_at"], "rows": len(data["queue"]), "updated": True}), exit_code=EXIT_OK)


COMMANDS = (
    Command("board", cmd_board),
)
