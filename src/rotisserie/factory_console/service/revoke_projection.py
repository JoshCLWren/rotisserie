"""Project an operator's revoked named claim without touching newer leases."""

from __future__ import annotations

from collections.abc import Mapping
from types import ModuleType

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, obj
from rotisserie.factory_console.service import labelclaims
from rotisserie.factory_console.service.claim_status import status_comment


def project_revoked_claim(
    github: GitHub, store: ModuleType, claim_id: str, receipt: Mapping[str, object]
) -> list[dict[str, object]]:
    """Use the same short target operation fence as normal label projection.

    Only the old recorded named label and the status comment for this exact
    UUID can change. No holder means an operation lease wins; otherwise the
    controller and successor remain authoritative. The revoke receipt survives
    a failed projection so repeating the operator command is safe.
    """
    client = receipt.get("client")
    targets = receipt.get("targets")
    if not isinstance(client, str) or not isinstance(targets, list):
        return []
    policy = runtime.module("factory_label_policy")
    label = policy.claim_label(client)
    if not isinstance(label, str) or not policy.is_agent_label(label):
        return []
    results: list[dict[str, object]] = []
    for number in targets:
        if type(number) is not int or number < 1:
            continue
        try:
            token = store.acquire_operation_lease(github.repo, "revoke-projection", number)
            if not token:
                results.append(
                    {"number": number, "status": "deferred", "reason": "another claim owns target"}
                )
                continue

            def owns_fence() -> bool:
                live = store.target_lease(github.repo, number)
                return isinstance(live, dict) and live.get("claim_id") == token

            try:
                labels = obj(github.repo_api(f"issues/{number}")).get("labels")
                if not owns_fence():
                    results.append(
                        {"number": number, "status": "deferred", "reason": "projection fence ended"}
                    )
                    continue
                if not isinstance(labels, list):
                    results.append(
                        {"number": number, "status": "deferred", "reason": "labels unreadable"}
                    )
                    continue
                if any(isinstance(row, dict) and row.get("name") == label for row in labels):
                    labelclaims._remove(github, number, label)
                status = status_comment(
                    github,
                    number,
                    [
                        f"Claim `{claim_id}` for `{label}` revoked by operator.",
                        "The external claim is free; the factory chooses the next eligible work.",
                    ],
                    expected_claim=claim_id,
                    write_allowed=owns_fence,
                )
                if status == "claim-mismatch":
                    results.append(
                        {
                            "number": number,
                            "status": "deferred",
                            "reason": "status does not identify revoked claim",
                        }
                    )
                elif status == "fence-lost" or not owns_fence():
                    results.append(
                        {
                            "number": number,
                            "status": "deferred",
                            "reason": "projection fence ended",
                        }
                    )
                else:
                    results.append({"number": number, "status": "projected"})
            finally:
                store.release_operation_lease(github.repo, number, token, "revoke projection ended")
        except (GitHubError, RuntimeError) as exc:
            results.append(
                {
                    "number": number,
                    "status": "deferred",
                    "reason": f"projection failed ({type(exc).__name__})",
                }
            )
    return results
