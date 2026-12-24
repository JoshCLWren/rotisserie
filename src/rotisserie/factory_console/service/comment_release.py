"""Release now, independently of the time it takes a trusted job to attest delivery."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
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


def _project_free(github: GitHub, receipt: dict[str, Any], label: str) -> None:
    for n in receipt["targets"]:
        current = labelclaims._holder(github, n)
        if current and current.get("client") == receipt["client"]:
            continue
        observed = obj(github.repo_api(f"issues/{n}")).get("labels")
        if not isinstance(observed, list) or not any(
            isinstance(row, dict) and row.get("name") == label for row in observed
        ):
            continue
        labelclaims._remove(github, n, label)
        # Labels are projections, not leases. Repair a concurrent same-name re-claim.
        latest = labelclaims._holder(github, n)
        if latest and latest.get("client") == receipt["client"]:
            labelclaims._add(github, n, label)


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
            reason = "no matching unexpired claim predates the release"
            return {"status": "refused", "reason": reason}
    if (receipt["actor"], receipt["client"], receipt["number"]) != (actor, client, number):
        return {"status": "refused", "reason": "release belongs to another claimant"}
    _project_free(github, receipt, label)
    evidence = receipt["evidence"]
    base = {"event": "finish", "status": "released", "claim_id": receipt["claim_id"]}
    published = ""
    if evidence and environment.get("GITHUB_ACTIONS") == "true":
        pr = int(evidence.rsplit("/", 1)[-1])

        def verify() -> None:
            live = obj(github.repo_api(f"pulls/{pr}"))
            if string(obj(live.get("head")), "sha") != receipt["evidence_head"]:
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

        published = store.publish(github.repo, receipt, pr, verify)
        if published in ("evidence-target-held", "publication-fence-lost"):
            # Do not acknowledge delivery when another owner actually holds the PR.
            # The receipt remains auditable for the trusted controller.
            return {**base, "handoff": published, "evidence": evidence}
        if published == "published":
            labelclaims._wake(github, "pr", pr)
    if not labelclaims._holder(github, number):
        lines = [f"Released `{label}` (@{actor}); claim `{receipt['claim_id']}`."]
        if evidence:
            lines.append(
                f"Handed off {evidence}."
                if published in ("published", "already-published")
                else f"Awaiting trusted check: {evidence} at `{receipt['evidence_head']}`."
            )
        status_comment(github, number, lines)
    return {**base, "handoff": published or ("waiting-for-job" if evidence else "none")}
