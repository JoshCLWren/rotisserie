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
from factory_merge_linkage import linkage
from factory_post_merge_closure_policy import target_labels
from factory_self_heal import GhCli
from factory_verification_contract import ContractError, digest, observe, plan, previous
from factory_verification_evidence import Decision, VerificationContext, decide, is_verification_only

SCOPE_FIELDS = ("kind", "number", "worker", "claim_id", "action", "head", "issue_digest", "assigned_at")
SHA = re.compile(r"[a-f0-9]{40}")


def _scope(assignment: dict[str, Any]) -> dict[str, Any]:
    return {key: assignment.get(key) for key in SCOPE_FIELDS}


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
    if not is_verification_only(body):
        return context
    if not context.get("claim_id") or not core.enabled():
        raise RuntimeError("verification requires a transactional worker claim")
    api = api or GhCli(repo).api
    head, body_digest = _main(api), digest(body)
    # A failed regression at this exact issue/main generation routes the next
    # claim through ordinary implementation and the unchanged review lifecycle.
    failed = core.store().read(
        "SELECT 1 AS x FROM factory_state_events WHERE repo=:repo"
        " AND event_type='verification_outcome' AND subject_number=:number"
        " AND detail ->> '$.status'='implementation-required'"
        " AND detail ->> '$.scope.head'=:head AND detail ->> '$.scope.issue_digest'=:digest LIMIT 1",
        {"repo": repo, "number": context["number"], "head": head, "digest": body_digest},
    )
    if failed:
        return context | {"action": "implement"}
    assigned = context | {"action": "verify", "head": head, "issue_digest": body_digest,
                          "assigned_at": datetime.now(UTC).isoformat()}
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
            link = linkage(str((pr.get("head") or {}).get("ref") or ""), pr.get("body"))
            if link.target == number:
                return True
    return False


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
    if not _live_lease(repo, scope):
        raise RuntimeError("verification claim expired or was replaced")
    dependencies, known = closure._declared_dependency_blockers(scope["number"], body)
    reopen = closure._reopened_by_person(scope["number"], scope["assigned_at"])
    allowed = reopen is False and not _successor(api, scope["number"])
    return VerificationContext(
        repo, scope["number"], body, scope["head"], tuple(_labels(row)), scope["claim_id"],
        "verify", scope["worker"], True, known and not dependencies, allowed,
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


def execute(repo: str, assignment: dict[str, Any], worker: str, run: str, api: Any) -> dict[str, Any]:
    """Execute one attested claim; a worker cannot supply the evidence or close an issue."""
    scope = _scope(assignment)
    if (scope["kind"] != "issue" or scope["action"] != "verify" or scope["worker"] != worker
            or not worker.isdecimal() or not run.isdecimal() or type(scope["number"]) is not int
            or not scope["claim_id"] or not isinstance(scope["head"], str)
            or not SHA.fullmatch(scope["head"])):
        raise RuntimeError("invalid verification assignment")
    attestation = _read(repo, f"verification:assignment:{scope['claim_id']}")
    if not attestation or attestation.get("scope") != scope:
        raise RuntimeError("verification was not attested by the trusted dispatcher")
    terminal = _read(repo, f"verification:outcome:{scope['claim_id']}")
    if terminal:
        if terminal.get("scope") != scope or terminal.get("run_id") != run:
            raise RuntimeError("verification assignment replayed by another run")
        return terminal
    if not _live_lease(repo, scope):
        raise RuntimeError("verification claim is no longer current")
    _record(repo, scope, "started", {"run_id": run})
    # The store renewal is tied to this verified worker/run/claim.
    ledger.record_lifecycle(repo, run, worker, "started", scope["claim_id"])
    number = scope["number"]
    context, row = _current(repo, scope, api)
    if not context.prerequisites_complete or not context.closure_authorized:
        decision, observations = Decision("unverified", "dependency or closure gate is not satisfied"), []
    else:
        try:
            contract = plan(context.body)
            observations = observe(api, context, contract)
            prior = previous(api, context, contract["prior_pr"]) if contract.get("prior_pr") else None
            decision = decide(context, observations, prior_delivery=prior)
        except ContractError as exc:
            decision, observations = Decision("capability-blocked", str(exc)), []
    # A no-diff run is never a completion. Recheck the live snapshot and the
    # independent observations immediately before the canonical state change.
    fresh, row = _current(repo, scope, api)
    if not fresh.prerequisites_complete or not fresh.closure_authorized:
        decision = Decision("unverified", "dependency or closure gate changed")
    elif decision.status == "verified":
        decision = decide(fresh, observations, prior_delivery=prior)
    detail = {"run_id": run, "status": decision.status, "reason": decision.reason,
              "observations": [asdict(item) for item in observations],
              "persisted_work": False, "delivery_outcome": "none",
              "merge_credit": False, "deployment_credit": False}
    if decision.status == "verified":
        # Persist authorization before GitHub closure, not completion credit.
        _record(repo, scope, "authorized", detail)
        _note(api, number, scope["claim_id"], "authorized", decision.reason)
        final, row = _current(repo, scope, api)
        if decide(final, observations, prior_delivery=prior).status != "verified":
            raise RuntimeError("verification authorization changed before closure")
        closure._close_issue(number)
        confirmed = api(f"issues/{number}")
        if confirmed.get("state") != "closed" or confirmed.get("state_reason") != "completed":
            raise RuntimeError("canonical issue completion not confirmed")
        if digest(str(confirmed.get("body") or "")) != scope["issue_digest"]:
            raise RuntimeError("issue revision changed at closure")
        if not _live_lease(repo, scope) or not _owned(confirmed, scope):
            raise RuntimeError("ownership changed at closure")
        _record(repo, scope, "outcome", detail)
        closure._replace_labels(number, target_labels(_labels(confirmed)))
    else:
        # A real failing regression goes back to the implementation lane.
        # Missing authenticated capability is held explicitly for an operator.
        _record(repo, scope, "outcome", detail)
        _note(api, number, scope["claim_id"], decision.status, decision.reason)
        current, row = _current(repo, scope, api)
        closure._replace_labels(number, _pending_labels(
            _labels(row), blocked=decision.status == "capability-blocked",
        ))
    ledger.release_lease(repo, worker, scope["claim_id"], "verification-" + decision.status)
    ledger.record_lifecycle(repo, run, worker, "finished", scope["claim_id"])
    return detail


def main() -> int:
    repo = repository()
    assignment = json.loads(os.environ["INPUT_ASSIGNMENT"])
    result = execute(repo, assignment, os.environ["INPUT_WORKER"], os.environ["GITHUB_RUN_ID"], GhCli(repo).api)
    status = result["status"]
    print(f"[factory-verification] {status}: {result['reason']}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"### Evidence-only verification: {status}\n\n{result['reason']}\n"
                          "\nNo persisted source change, PR, merge or deployment credit.\n")
    return 0 if status in {"verified", "implementation-required"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
