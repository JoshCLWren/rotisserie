"""Trusted dispatcher/Entry integration for evidence-only completion.

The existing worker claim is the sole execution authority. No model runs in
this lane and no store credential crosses into a model job. The immutable
assignment is attested in the store, and every event write is lease-fenced.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import factory_turso_core as core
import factory_state_ledger as ledger
import factory_post_merge_closure_github as closure
from factory_adopter import repository
from factory_post_merge_closure_policy import PROTECTED_ISSUES, _issue_is_acceptance_parent, eligibility, target_labels
from factory_self_heal import GhCli
from factory_verification_contract import ContractError, digest, observe, plan, previous
from factory_verification_evidence import Decision, VerificationContext, decide, is_verification_only

SCOPE_FIELDS = ("kind", "number", "worker", "claim_id", "action", "head", "issue_digest", "assigned_at")
SHA = re.compile(r"[a-f0-9]{40}")


def _scope(assignment: dict[str, Any]) -> dict[str, Any]:
    scope = {key: assignment.get(key) for key in SCOPE_FIELDS}
    if assignment.get("partial_pr") is not None:
        scope["partial_pr"] = assignment["partial_pr"]
    return scope


def _guard(repo: str, scope: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (
        "EXISTS (SELECT 1 FROM factory_lease WHERE repo=:repo AND kind='worker'"
        " AND worker=:worker AND claim_id=:claim AND expires_at>unixepoch())"
        " AND EXISTS (SELECT 1 FROM factory_lease WHERE repo=:repo AND kind='target'"
        " AND worker=:worker AND number=:number AND claim_id=:claim"
        " AND external=0 AND expires_at>unixepoch())",
        {"repo": repo, "worker": scope["worker"], "claim": scope["claim_id"], "number": scope["number"]},
    )


def _read(repo: str, event_id: str) -> dict[str, Any] | None:
    rows = core.store().read(
        "SELECT detail FROM factory_state_events WHERE repo=:repo AND event_id=:event",
        {"repo": repo, "event": event_id},
    )
    return json.loads(rows[0]["detail"]) if rows else None


def _live_lease(repo: str, scope: dict[str, Any]) -> bool:
    guard, params = _guard(repo, scope)
    return bool(core.store().read(f"SELECT 1 AS x WHERE {guard}", params))


def _record(repo: str, scope: dict[str, Any], kind: str, detail: dict[str, Any]) -> dict[str, Any]:
    """One guarded insert and matching read in the same store transaction."""
    event_id = f"verification:{kind}:{scope['claim_id']}"
    row = {"event_id": event_id, "worker": scope["worker"], "claim_id": scope["claim_id"],
           "issue": scope["number"], "scope": scope, **detail}
    guard, params = _guard(repo, scope)
    if kind != "assignment":
        guard += " AND EXISTS (SELECT 1 FROM factory_state_events WHERE repo=:repo AND event_id=:attestation)"
        params["attestation"] = f"verification:assignment:{scope['claim_id']}"
    db = core.store()
    statements = [
        core.event_insert(repo, "github-actions", f"verification_{kind}", row,
                          subject_type="issue", subject_number=scope["number"], guard=(guard, params)),
        (f"SELECT detail FROM factory_state_events WHERE repo=:repo AND event_id=:event AND {guard}",
         {**params, "event": event_id}),
    ]
    result = db.batch(statements)
    if not result[1]:
        raise RuntimeError("verification event lost its current claim")
    stored = json.loads(result[1][0]["detail"])
    if any(stored.get(key) != value for key, value in row.items()):
        raise RuntimeError("conflicting verification event or replay")
    return stored


def _main(api: Any) -> str:
    head = (api("git/ref/heads/main").get("object") or {}).get("sha", "")
    if not SHA.fullmatch(head):
        raise RuntimeError("authoritative main revision unavailable")
    return head


def dispatch(repo: str, context: dict[str, Any], issue: dict[str, Any], api: Any = None) -> dict[str, Any]:
    """Classify a freshly leased issue, without altering ordinary implementation dispatch."""
    body = str(issue.get("body") or "")
    partial_pr = None
    if not is_verification_only(body):
        from factory_partial_dispatch import verifier_prior

        partial_pr = verifier_prior(repo, context["number"], body, api or GhCli(repo).api)
        if partial_pr is None:
            return context
    if not context.get("claim_id") or not core.enabled():
        raise RuntimeError("verification requires a transactional worker claim")
    api = api or GhCli(repo).api
    head, body_digest = _main(api), digest(body)
    # A failed regression at this exact issue/main generation routes the next
    # claim through ordinary implementation and the unchanged review lifecycle.
    failed = core.store().read(
        "SELECT detail FROM factory_state_events WHERE repo=:repo"
        " AND event_type='verification_outcome' AND subject_number=:number"
        " AND detail ->> '$.status'='implementation-required'"
        " AND detail ->> '$.scope.head'=:head AND detail ->> '$.scope.issue_digest'=:digest LIMIT 1",
        {"repo": repo, "number": context["number"], "head": head, "digest": body_digest},
    )
    if failed:
        if partial_pr is None:
            return context | {"action": "implement"}
        observations = json.loads(failed[0]["detail"])["observations"]
        remaining = [item["criterion"] for item in observations if item["result"] == "fail"]
        if not remaining:
            raise RuntimeError("no independently observed failing criterion")
        return context | {"action": "implement", "remaining_criteria": remaining,
                          "reconciliation_main": head, "issue_digest": body_digest}
    assigned = context | {"action": "verify", "head": head, "issue_digest": body_digest,
                          "assigned_at": datetime.now(UTC).isoformat()}
    if partial_pr is not None:
        assigned["partial_pr"] = partial_pr
    _record(repo, _scope(assigned), "assignment", {})
    return assigned


def _labels(row: dict[str, Any]) -> list[str]:
    return [item["name"] for item in row["labels"]]


def _owned(row: dict[str, Any], scope: dict[str, Any]) -> bool:
    labels = _labels(row)
    owners = {name for name in labels if re.fullmatch(r"factory:(?:local|unowned|[0-9]+)", name)}
    return (
        "factory" in labels and owners == {f"factory:{scope['worker']}"}
        and not any(name.startswith("agent:") for name in labels)
        and not {"factory:claimed", "factory:blocked", "ralph-status:blocked",
                 "ralph-status:done"} & set(labels)
    )


def _successor(api: Any, number: int) -> bool:
    pages = api("pulls?state=open&per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise RuntimeError("open PR inventory unavailable")
    for page in pages:
        for pr in page:
            if not isinstance(pr, dict):
                raise RuntimeError("invalid PR inventory")
            from factory_partial_reconciliation import owns_issue

            branch, body = str((pr.get("head") or {}).get("ref") or ""), pr.get("body") or ""
            if owns_issue(number, branch, body):
                return True
    return False


def _trusted_body(repo: str, number: int, body: str) -> bool:
    """Do not let a worker App edit an ordinary ticket into a verification contract."""
    owner, name = repo.split("/", 1)
    query = (
        "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
        "{issue(number:$number){number body lastEditedAt author{__typename login}"
        " editor{__typename login}}}}"
    )
    try:
        raw = closure._run_gh("api", "graphql", "-f", f"query={query}",
                              "-f", f"owner={owner}", "-f", f"name={name}",
                              "-F", f"number={number}")
        node = json.loads(raw)["data"]["repository"]["issue"]
        if node.get("number") != number or node.get("body") != body:
            return False
        actor = node.get("editor") if node.get("lastEditedAt") else node.get("author")
        if not isinstance(actor, dict):
            return False
        login = str(actor.get("login") or "").lower()
        return (
            actor.get("__typename") == "User" and login == owner.lower()
            or (actor.get("__typename") == "Bot" and login in {"github-actions", "github-actions[bot]"}
                and not re.search(r"(?im)^\s*<!--\s*\S*-factory-split-child-v1:", body))
        )
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _human_controlled(number: int, body: str, labels: list[str]) -> bool:
    return (number in PROTECTED_ISSUES or eligibility.is_manual_only(body)
            or _issue_is_acceptance_parent(labels, body))


def _current(repo: str, scope: dict[str, Any], api: Any, *, allow_closed: bool = False) -> tuple[VerificationContext, dict[str, Any]]:
    """Reacquire canonical authorization at every mutation boundary."""
    row = api(f"issues/{scope['number']}")
    body = str(row.get("body") or "")
    if (row.get("number") != scope["number"] or "pull_request" in row
            or digest(body) != scope["issue_digest"] or _main(api) != scope["head"]):
        raise RuntimeError("issue or main revision changed during verification")
    if row.get("state") != "open" and not (allow_closed and row.get("state") == "closed"
                                           and row.get("state_reason") == "completed"):
        raise RuntimeError("issue no longer open")
    if not _owned(row, scope):
        raise RuntimeError("issue ownership changed during verification")
    if _human_controlled(scope["number"], body, _labels(row)):
        raise RuntimeError("manual-only, protected or acceptance-parent contract")
    if not _live_lease(repo, scope):
        raise RuntimeError("verification claim expired or was replaced")
    dependencies, known = closure._declared_dependency_blockers(scope["number"], body)
    reopen = closure._reopened_by_person(scope["number"], scope["assigned_at"])
    allowed = (reopen is False and not _successor(api, scope["number"])
               and _trusted_body(repo, scope["number"], body))
    if partial := scope.get("partial_pr"):
        from factory_partial_reconciliation import partial_target

        source = api(f"pulls/{partial}")
        target = partial_target((source.get("head") or {}).get("ref", ""), source.get("body") or "")
        created = source.get("created_at")
        allowed = (allowed and source.get("merged") is True and target == scope["number"]
                   and isinstance(created, str) and bool(created)
                   and closure._reopened_by_person(scope["number"], created) is False)
    return VerificationContext(
        repo, scope["number"], body, scope["head"], tuple(_labels(row)), scope["claim_id"],
        "verify", scope["worker"], True, known and not dependencies, allowed, scope.get("partial_pr"),
    ), row


def _pending_labels(labels: list[str], *, blocked: bool) -> list[str]:
    # Use the canonical completion label policy to discard transient ownership
    # and stage labels, then restore the pending/blocked state instead of done.
    result = [name for name in target_labels(labels) if name != "ralph-status:done"]
    return result + ["factory:unowned", "ralph-status:blocked" if blocked else "ralph-status:pending"] + (
        ["factory:blocked"] if blocked else []
    )


def _note(api: Any, number: int, claim: str, status: str, detail: str) -> None:
    marker = f"<!-- factory-verification-v1:{claim}:{status} -->"
    pages = api(f"issues/{number}/comments?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise RuntimeError("verification comment history unavailable")
    if any(isinstance(row, dict) and (row.get("user") or {}).get("login") == "github-actions[bot]"
           and str(row.get("body") or "").startswith(marker + "\n") for page in pages for row in page):
        return
    api(f"issues/{number}/comments", "--method", "POST",
        payload={"body": f"{marker}\nEvidence-only verification: **{status}**. {detail}"})


def _report(scope: dict[str, Any], detail: dict[str, Any]) -> str:
    """Publish actual, bounded evidence without printing search literals or source blobs."""
    lines = [detail["reason"], f"Main revision: `{scope['head']}`.",
             f"Issue body digest: `{scope['issue_digest']}`."]
    prior = detail.get("prior_delivery")
    if prior:
        lines.append(f"Prior delivery: PR #{prior['pr']}, reviewed head `{prior.get('reviewed_head', '')}`, merge `{prior['merge_revision']}`; "
                     f"ancestor of verified revision: {prior['ancestor']}.")
    for item in detail["observations"]:
        lines.append(f"- {item['criterion']}: {item['result']} ({item['environment']}): {item['evidence']}")
    return "\n\n".join(lines)


def _runtime_event(repo: str, scope: dict[str, Any], terminal: dict[str, Any]) -> None:
    """Record the existing run terminal identity without charging model or delivery metrics."""
    status, run = terminal["status"], terminal["run_id"]
    execution = (
        "success" if status in {"verified", "implementation-required"}
        else "environment_failure" if status == "capability-blocked" else "work_failure"
    )
    detail = {
        "event_id": f"runtime:{run}", "worker": scope["worker"], "run_id": run,
        "claim_id": scope["claim_id"], "outcome_class": execution,
        "action_kind": "verify", "selected_kind": "issue", "selected_number": str(scope["number"]),
        "verification_outcome": status, "persisted_work": False, "delivery_outcome": "none",
        "delivery_pr": None, "source": None, "model": None,
    }
    guard, params = _guard(repo, scope)
    guard += (
        " AND EXISTS (SELECT 1 FROM factory_state_events WHERE repo=:repo AND event_id=:terminal"
        " AND run_id=:run AND detail ->> '$.status'=:status)"
    )
    params |= {"terminal": f"verification:outcome:{scope['claim_id']}", "run": run, "status": status}
    event = core.event_insert(
        repo, "github-actions", "worker_completed" if execution == "success" else "worker_failed",
        detail, subject_type="worker", subject_number=int(scope["worker"]), guard=(guard, params),
    )
    db = core.store()
    db.batch([event])
    found = _read(repo, detail["event_id"])
    if not found or any(found.get(key) != value for key, value in detail.items()):
        raise RuntimeError("verification terminal run identity was not persisted")


def _finish(repo: str, scope: dict[str, Any], terminal: dict[str, Any], api: Any) -> None:
    """Retry-safe finalization; never remove another worker or a person's labels."""
    if not _live_lease(repo, scope):
        return
    _runtime_event(repo, scope, terminal)
    number, status = scope["number"], terminal["status"]
    row = api(f"issues/{number}")
    if _owned(row, scope):
        labels = _labels(row)
        body = str(row.get("body") or "")
        current = digest(body) == scope["issue_digest"] and not _human_controlled(number, body, labels)
        if current and status == "verified" and row.get("state") == "closed" and row.get("state_reason") == "completed":
            replacement = target_labels(labels)
        elif current and status != "verified" and row.get("state") == "open":
            replacement = _pending_labels(labels, blocked=status == "capability-blocked" and not scope.get("partial_pr"))
        else:
            # The issue changed while we held the claim. Preserve every human
            # or new workflow state; remove only our own transient owner label.
            replacement = [label for label in labels if label != f"factory:{scope['worker']}"]
        if not _live_lease(repo, scope):
            raise RuntimeError("verification claim changed before label cleanup")
        closure._replace_labels(number, replacement)
    ledger.release_lease(repo, scope["worker"], scope["claim_id"], "verification-" + status)
    ledger.record_lifecycle(repo, terminal["run_id"], scope["worker"], "finished", scope["claim_id"])


def _closed_by_controller(api: Any, scope: dict[str, Any], authorized: dict[str, Any]) -> bool:
    """Recognize a lost close response only from the trusted controller's close event."""
    pages = api(f"issues/{scope['number']}/events?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        return False
    transitions = [
        row for page in pages for row in page if isinstance(row, dict)
        and row.get("event") in {"closed", "reopened"}
    ]
    if not transitions:
        return False
    latest = transitions[-1]
    return (
        latest.get("event") == "closed"
        and (latest.get("actor") or {}).get("login") == "github-actions[bot]"
        and str(latest.get("created_at") or "") >= authorized["authorized_at"]
    )


def _outcome(run: str, decision: Decision, observations: list[Any], prior: Any = None) -> dict[str, Any]:
    return {
        "run_id": run, "status": decision.status, "reason": decision.reason,
        "observations": [asdict(item) for item in observations],
        "prior_delivery": asdict(prior) if prior is not None else None,
        "persisted_work": False, "delivery_outcome": "none",
        "merge_credit": False, "deployment_credit": False,
    }


def execute(repo: str, assignment: dict[str, Any], worker: str, run: str, api: Any) -> dict[str, Any]:
    """Execute one attested claim; a worker cannot supply the evidence or close an issue."""
    scope = _scope(assignment)
    if (scope["kind"] != "issue" or scope["action"] != "verify" or scope["worker"] != worker
            or not worker.isdecimal() or not run.isdecimal() or type(scope["number"]) is not int
            or scope["number"] <= 0 or not scope["claim_id"] or not isinstance(scope["head"], str)
            or not SHA.fullmatch(scope["head"])):
        raise RuntimeError("invalid verification assignment")
    attestation = _read(repo, f"verification:assignment:{scope['claim_id']}")
    if not attestation or attestation.get("scope") != scope:
        raise RuntimeError("verification was not attested by the trusted dispatcher")
    terminal = _read(repo, f"verification:outcome:{scope['claim_id']}")
    if terminal:
        if terminal.get("scope") != scope or terminal.get("run_id") != run:
            raise RuntimeError("verification assignment replayed by another run")
        _finish(repo, scope, terminal, api)
        return terminal
    if not _live_lease(repo, scope):
        raise RuntimeError("verification claim is no longer current")
    _record(repo, scope, "started", {"run_id": run})
    ledger.record_lifecycle(repo, run, worker, "started", scope["claim_id"])
    number = scope["number"]

    # If the GitHub close succeeded but its response or the store write was
    # lost, recover only the same attested run's actual controller closure.
    authorized = _read(repo, f"verification:authorized:{scope['claim_id']}")
    if authorized:
        row = api(f"issues/{number}")
        if row.get("state") == "closed":
            if (authorized.get("run_id") != run or row.get("state_reason") != "completed"
                    or digest(str(row.get("body") or "")) != scope["issue_digest"]
                    or not _owned(row, scope) or not _closed_by_controller(api, scope, authorized)):
                raise RuntimeError("cannot ratify prior verification closure")
            detail = {key: value for key, value in authorized.items()
                      if key not in {"event_id", "worker", "claim_id", "issue", "scope", "repo", "authorized_at"}}
            terminal = _record(repo, scope, "outcome", detail)
            _finish(repo, scope, terminal, api)
            return terminal

    observations: list[Any] = []
    prior = None
    try:
        context, _ = _current(repo, scope, api)
        if not context.prerequisites_complete or not context.closure_authorized:
            decision = Decision("unverified", "dependency, trusted contract or closure gate is not satisfied")
        else:
            try:
                contract = plan(context.body)
                observations = observe(api, context, contract)
                prior_number = scope.get("partial_pr") or contract.get("prior_pr")
                prior = previous(api, context, prior_number) if prior_number else None
                decision = decide(context, observations, prior_delivery=prior)
            except ContractError as exc:
                decision = Decision("capability-blocked", str(exc))
            except (RuntimeError, ValueError, TypeError, AttributeError, OSError):
                decision = Decision("capability-blocked", "trusted merge or check evidence unavailable")
        fresh, _ = _current(repo, scope, api)
        if not fresh.prerequisites_complete or not fresh.closure_authorized:
            decision = Decision("unverified", "dependency, trusted contract or closure gate changed")
        elif decision.status == "verified":
            decision = decide(fresh, observations, prior_delivery=prior)
    except RuntimeError as exc:
        decision = Decision("unverified", str(exc))

    detail = _outcome(run, decision, observations, prior)
    if decision.status == "verified":
        # Persist authorization first, and recheck live guards immediately
        # before closing. Only observed canonical closure gets completion credit.
        # Seconds are the precision of GitHub issue event timestamps.
        if authorized is None:
            authorized = _record(repo, scope, "authorized", detail | {
                "authorized_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            })
        elif any(authorized.get(key) != value for key, value in detail.items()):
            raise RuntimeError("verification observations conflict with prior authorization")
        _note(api, number, scope["claim_id"], "authorized", _report(scope, detail))
        final, _ = _current(repo, scope, api)
        if decide(final, observations, prior_delivery=prior).status != "verified":
            raise RuntimeError("verification authorization changed before closure")
        closure._close_issue(number)
        confirmed = api(f"issues/{number}")
        if (confirmed.get("state") != "closed" or confirmed.get("state_reason") != "completed"
                or digest(str(confirmed.get("body") or "")) != scope["issue_digest"]
                or not _live_lease(repo, scope) or not _owned(confirmed, scope)):
            raise RuntimeError("canonical issue completion not confirmed at owned revision")
    terminal = _record(repo, scope, "outcome", detail)
    if decision.status != "verified":
        row = api(f"issues/{number}")
        if (_owned(row, scope) and row.get("state") == "open" and _live_lease(repo, scope)
                and not _human_controlled(number, str(row.get("body") or ""), _labels(row))):
            _note(api, number, scope["claim_id"], decision.status, _report(scope, detail))
    _finish(repo, scope, terminal, api)
    return terminal


def _outcome_lines(assignment: dict[str, Any], result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Canonical terminal lines downstream log readers classify this run from.

    The store event already keeps evidence-only completion distinct from
    merge/deployment credit. Without these lines a verified no-diff run reads
    as an unreadable worker outcome and a held run as a persist-job failure.
    The classes mirror the store execution classes in ``_runtime_event``.
    """
    status = result["status"]
    verdict, outcome_class = {
        "verified": ("evidence_verified", "success"),
        "implementation-required": ("work_completed", "success"),
        "capability-blocked": ("failed", "environment_failure"),
    }.get(status, ("failed", "work_failure"))
    number = assignment.get("number")
    detail = {
        "class": outcome_class, "infra": False,
        "head": str(assignment.get("head") or ""), "source": "", "model": "",
        "target": f"issue:{number}" if isinstance(number, int) else "",
        "kind": "verify", "selection": "",
    }
    message = f"Evidence-only verification {status} for issue #{number}: {result['reason']}"
    return f"[factory-outcome] {verdict}: {message}", detail


def main() -> int:
    repo = repository()
    assignment = json.loads(os.environ["INPUT_ASSIGNMENT"])
    result = execute(repo, assignment, os.environ["INPUT_WORKER"], os.environ["GITHUB_RUN_ID"], GhCli(repo).api)
    status = result["status"]
    print(f"[factory-verification] {status}: {result['reason']}")
    line, detail = _outcome_lines(assignment, result)
    print(line)
    print(f"[factory-outcome-class] {json.dumps(detail, separators=(',', ':'))}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"### Evidence-only verification: {status}\n\n{result['reason']}\n"
                          "\nNo persisted source change, PR, merge or deployment credit.\n")
    return 0 if status in {"verified", "implementation-required"} else 1


if __name__ == "__main__":
    import factory_crash

    raise SystemExit(factory_crash.run(main))
