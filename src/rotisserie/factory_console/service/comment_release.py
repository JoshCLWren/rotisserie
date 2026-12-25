"""Release now, independently of the time it takes a trusted job to attest delivery."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import ModuleType
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import JSON, GitHub, obj, string
from rotisserie.factory_console.service import (
    external,
    labelclaims,
    partial_discovery,
    partial_handoff,
)
from rotisserie.factory_console.service.claim_status import status_comment


def recorded(github: GitHub, comment_id: int) -> bool:
    return bool(runtime.module("factory_turso_comment_release").read(github.repo, comment_id))


def locally_applicable(github: GitHub, number: int, name: str, now: datetime) -> bool:
    """A lone release of a live named claim can run locally; otherwise Actions answers."""
    try:
        holder = labelclaims._holder(github, number)
        return bool(
            holder
            and holder.get("client") == labelclaims._lp().claim_client("agent:" + name)
            and datetime.fromisoformat(str(holder.get("expires_at"))) > now
        )
    except RuntimeError, TypeError, ValueError:
        return False


def _project_free(github: GitHub, store: ModuleType, receipt: dict[str, Any], label: str) -> None:
    for n in receipt["targets"]:
        if not store.status_unowned(github.repo, n):
            continue
        observed = obj(github.repo_api(f"issues/{n}")).get("labels")
        if not isinstance(observed, list) or not any(
            isinstance(row, dict) and row.get("name") == label for row in observed
        ):
            continue
        if not store.status_unowned(github.repo, n):
            continue
        labelclaims._remove(github, n, label)
        # Labels are projections, not leases. Repair a concurrent same-name re-claim.
        latest = labelclaims._holder(github, n)
        if latest and latest.get("client") == receipt["client"]:
            labelclaims._add(github, n, label)


def _receipt(
    github: GitHub,
    store: ModuleType,
    number: int,
    actor: str,
    client: str,
    comment_id: int,
    created_at: str,
) -> dict[str, Any] | None:
    receipt = store.read(github.repo, comment_id)
    if receipt is None:
        old = labelclaims._holder(github, number)
        if old and old.get("actor") == actor and old.get("client") == client:
            metadata = ""
            if old.get("action") == "implement":
                selected = partial_discovery.discover(github, old)
                evidence, metadata = selected.url, selected.metadata
            else:
                selected = partial_discovery.Evidence(labelclaims._evidence(github, old))
                evidence = selected.url
            pr = int(evidence.rsplit("/", 1)[-1]) if evidence else 0
            live = obj(github.repo_api(f"pulls/{pr}")) if pr else {}
            head = string(obj(live.get("head")), "sha")
            if metadata and (
                head != selected.head or partial_handoff.metadata_digest(live) != metadata
            ):
                raise ValueError("partial handoff evidence changed during release selection")
            receipt = store.begin(
                repo=github.repo,
                actor=actor,
                client=client,
                number=number,
                comment_id=comment_id,
                created_at=created_at,
                claim_id=old["claim_id"],
                evidence=evidence,
                head=head,
                metadata=metadata,
            )
    if receipt is None:
        return None
    if not isinstance(receipt, dict) or (
        receipt.get("event_id") != f"comment-release:{github.repo}:{comment_id}"
        or receipt.get("comment_id") != comment_id
        or not isinstance(receipt.get("claim_id"), str)
        or not receipt["claim_id"]
        or not isinstance(receipt.get("targets"), list)
        or number not in receipt["targets"]
        or not isinstance(receipt.get("evidence"), str)
        or not isinstance(receipt.get("evidence_head"), str)
    ):
        raise ValueError("unreadable durable release receipt")
    return receipt


def answer(
    github: GitHub, number: int, environment: dict[str, str], comment: Mapping[str, JSON], name: str
) -> dict[str, object]:
    """Bind the release to the authenticated principal and immutable creation time."""
    actor = external.principal(github, environment)
    label = "agent:" + name
    client = labelclaims._lp().claim_client(label)
    comment_id = int(str(comment["id"]))
    created_at = comment.get("created_at")
    if not name or not client or not isinstance(created_at, str) or not created_at:
        return {"status": "ignored", "reason": "missing release identity"}
    store = runtime.module("factory_turso_comment_release")
    try:
        receipt = _receipt(github, store, number, actor, client, comment_id, created_at)
    except Exception:
        return {
            "status": "unknown",
            "store": "unknown",
            "reason": "could not verify the durable release receipt; retry the original release",
        }
    if receipt is None:
        return {"status": "refused", "reason": "no matching unexpired claim predates the release"}
    if (receipt.get("actor"), receipt.get("client"), receipt.get("number")) != (
        actor,
        client,
        number,
    ):
        return {"status": "refused", "reason": "release belongs to another claimant"}
    # A persisted release is final independently of the GitHub projections.
    projection = "checked"
    try:
        _project_free(github, store, receipt, label)
    except Exception:
        projection = "unknown"
    evidence = receipt["evidence"]
    base = {
        "event": "finish",
        "status": "released",
        "claim_id": receipt["claim_id"],
        "release_receipt": receipt["event_id"],
    }
    published = "waiting-for-job" if evidence else "none"
    reason = ""
    if evidence and environment.get("GITHUB_ACTIONS") == "true":
        pr = int(evidence.rsplit("/", 1)[-1])

        def verify() -> None:
            live = obj(github.repo_api(f"pulls/{pr}"))
            head = string(obj(live.get("head")), "sha")
            if not head:
                raise RuntimeError("handoff verifier could not read the PR head")
            if head != receipt["evidence_head"]:
                raise ValueError("evidence PR head changed since release; not handed off")
            if receipt.get("evidence_metadata") and (
                partial_handoff.metadata_digest(live) != receipt["evidence_metadata"]
            ):
                raise ValueError("partial handoff metadata changed since release")
            external._verify_and_project_handoff(
                github,
                receipt,
                evidence,
                {**environment, "ROTISSERIE_DEFERRED_HANDOFF": "true"},
                expected_head=receipt["evidence_head"],
                expected_metadata=receipt.get("evidence_metadata") or None,
            )

        publication = store.publish(github.repo, receipt, pr, verify)
        published, reason = publication.state, publication.reason
        if published == "published":
            labelclaims._wake(github, "pr", pr)

    release_line = f"Released `{label}` (@{actor}); claim `{receipt['claim_id']}`."
    lines = [release_line, f"Release receipt: `{receipt['event_id']}`."]
    if published in ("published", "already-published"):
        lines.append(f"Handed off {evidence}.")
    elif published == "waiting-for-job":
        lines.append(f"Awaiting trusted check: {evidence} at `{receipt['evidence_head']}`.")
    elif reason:
        action = (
            "Correct the evidence and take a new claim for a changed PR head or scope."
            if published == "refused"
            else "Retry this release in the trusted controller after the blocker clears."
        )
        lines.append(f"Handoff {published}: {reason}. {action}")
    status: str
    try:
        status = status_comment(
            github,
            number,
            lines,
            expected_claim=receipt["claim_id"],
            expected_release=release_line,
            write_allowed=lambda: bool(store.status_unowned(github.repo, number)),
        )
    except Exception:
        status = "unknown"
    return {
        **base,
        "handoff": published,
        "status_projection": status,
        "owner_projection": projection,
        **({"reason": reason, "evidence": evidence} if reason else {}),
    }
