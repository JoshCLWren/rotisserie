"""Reconcile GitHub ownership and stage labels with the factory store (#742).

``off`` reads nothing. ``shadow`` reports drift and writes nothing. ``enforce``
replaces each drifted item's whole label set in one request, after re-reading
the item and the store. An unreadable store stops the run before any write.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import ModuleType
from typing import Any

from rotisserie.domain import label_projection as domain
from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, obj
from rotisserie.factory_console.service import external
from rotisserie.factory_console.service import labels as doctor

MODE_ENV = "FACTORY_LABEL_PROJECTION"
MODES = ("off", "shadow", "enforce")
LEASE_HOLDER = "label-projection"
PAIR_REASON = "one claim covers an issue and its pull request"


def _target_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in rows
            if row.get("kind") == "target" and (row.get("external") or row.get("active"))
        ),
        None,
    )


def resolve_linked_claims(
    github: GitHub, items: list[dict[str, Any]], held: dict[int, list[dict[str, Any]]]
) -> list[dict[str, object]]:
    """Release the older of two outside claims on one issue/PR pair.

    The policy is one claim per pair (the issue claim covers its pull request),
    so two different outside owners cannot both be right. The newest lease
    wins and the older one is revoked with a reason; a worker lease is left to
    its own controller, which ends it when the attempt ends.
    """
    released: list[dict[str, object]] = []
    for item in items:
        if "pull_request" not in item:
            continue
        number = int(item["number"])
        linked = runtime.linked_issue(item)
        if linked is None or linked == number:
            continue
        pair = [
            (number, _target_row(held.get(number) or [])),
            (linked, _target_row(held.get(linked) or [])),
        ]
        if any(row is None or not row.get("external") for _, row in pair):
            continue
        (first, left), (second, right) = pair
        assert left is not None and right is not None
        if left.get("claim_id") == right.get("claim_id"):
            continue
        if str(left.get("client") or "") == str(right.get("client") or ""):
            continue  # the same owner holds both sides
        older, newer = sorted(
            [(number, left), (linked, right)],
            key=lambda entry: (int(entry[1].get("acquired_at") or 0), entry[0]),
        )
        try:
            result = external.ledger().revoke_external(
                github.repo,
                LEASE_HOLDER,
                str(older[1]["claim_id"]),
                reason=f"{PAIR_REASON}: #{newer[0]} is the newer claim",
            )
        except (RuntimeError, ValueError) as exc:
            released.append({"target": f"issue:{older[0]}", "status": "failed", "reason": str(exc)})
            continue
        released.append(
            {
                "target": f"issue:{older[0]}",
                "status": str(result.get("status") or ""),
                "reason": str(result.get("reason") or ""),
            }
        )
    return released


class StoreRefused(RuntimeError):
    """The factory store could not be read or written; nothing further was changed."""


def mode_from(requested: str | None, env: Mapping[str, str]) -> str:
    """The explicit mode, else the environment's, else ``off``."""
    value = (requested or env.get(MODE_ENV) or "off").strip().lower()
    if value not in MODES:
        raise ValueError(f"label projection mode must be one of {', '.join(MODES)}, not {value!r}")
    return value


def _stage_store() -> ModuleType:
    return runtime.module("factory_turso_stage")


def _facts_from_store(repo: str) -> tuple[dict[int, list[dict[str, Any]]], dict[int, Any]]:
    try:
        facts: tuple[dict[int, list[dict[str, Any]]], dict[int, Any]] = (
            _stage_store().read_projection_facts(repo)
        )
        return facts
    except Exception as exc:  # noqa: BLE001 - every store fault fails closed
        raise StoreRefused(f"factory store unavailable ({type(exc).__name__})") from exc


def _holder(rows: list[dict[str, Any]], own_claim: str = "") -> domain.Holder:
    rows = [row for row in rows if not own_claim or row.get("claim_id") != own_claim]
    if not rows:
        return domain.NO_HOLDER
    target = next((row for row in rows if row.get("kind") == "target"), None)
    if target is not None and target.get("external"):
        # An expired outside claim holds until it is released or revoked.
        policy = runtime.module("factory_label_policy")
        client = str(target.get("client") or "")
        if client == policy.LABEL_CLIENT:
            return domain.Holder("label-claim", label=policy.CLAIMED)
        return domain.Holder("external", label=policy.claim_label(client) or "")
    if target is not None and target.get("active") and target.get("worker"):
        return domain.Holder("worker", str(target["worker"]))
    return domain.Holder("unsettled")


def _names(item: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(
        str(label.get("name")) for label in item.get("labels") or [] if isinstance(label, dict)
    )


def _project(
    item: Mapping[str, Any],
    held: list[dict[str, Any]],
    stage: tuple[str | None, str] | None,
    own_claim: str = "",
) -> domain.Projection:
    core = runtime.module("factory_work_policy")
    record = None
    if stage is not None:
        provenance: domain.Provenance = "recorded" if stage[1] == "recorded" else "inferred"
        record = domain.StageRecord(stage[0], provenance)
    return domain.project(
        domain.ItemFacts(
            _names(item),
            _holder(held, own_claim),
            record,
            bool(core.eligibility.is_manual_only(str(item.get("body") or ""))),
        )
    )


def _row(item: Mapping[str, Any], result: domain.Projection) -> dict[str, object]:
    kind = "pr" if "pull_request" in item else "issue"
    return {
        "target": f"{kind}:{item['number']}",
        "add": list(result.add),
        "remove": list(result.remove),
        "notes": list(result.notes),
    }


def backfill(github: GitHub, items: list[dict[str, Any]] | None = None) -> list[int]:
    """Record only unambiguous observations from complete open factory items."""
    rows = items if items is not None else doctor.open_items(github)
    core = runtime.module("factory_work_policy")
    found: dict[int, str | None] = {}
    seen: set[int] = set()
    for item in rows:
        number = item.get("number")
        if type(number) is not int or number < 1:
            continue
        if number in seen:
            # A duplicate across listing pages is not a stable observation.
            found.pop(number, None)
            continue
        seen.add(number)
        labels = item.get("labels")
        body = item.get("body")
        if (
            item.get("state") != "open"
            or not isinstance(labels, list)
            or not all(
                isinstance(label, dict)
                and isinstance(label.get("name"), str)
                and bool(label["name"].strip())
                for label in labels
            )
            or "body" not in item
            or (body is not None and not isinstance(body, str))
        ):
            continue
        names = _names(item)
        if (
            len(names) != len(labels)
            or not domain.managed(names)
            or domain.DONE in names
            or names & core.BLOCKED_LABELS
            or core.eligibility.is_manual_only(body)
        ):
            continue
        present = names.intersection(domain.STAGE_LABELS)
        if len(present) > 1:
            # Conflicting stage labels do not establish an observed stage.
            continue
        # None is an observed absence, not an authoritative transition.
        found[number] = next(iter(present), None)
    try:
        written: list[int] = _stage_store().backfill_inferred(github.repo, found)
        return written
    except Exception as exc:  # noqa: BLE001 - every store fault fails closed
        raise StoreRefused(f"factory store unavailable ({type(exc).__name__})") from exc


def reconcile(
    github: GitHub, mode: str, items: list[dict[str, Any]] | None = None
) -> dict[str, object]:
    """Report (``shadow``) or repair (``enforce``) label drift against the store."""
    applied: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []
    drift: list[dict[str, object]] = []
    held_back: list[dict[str, object]] = []
    resolved: list[dict[str, object]] = []
    report: dict[str, object] = {
        "repository": github.repo,
        "projection": mode,
        "drift": drift,
        "notes": held_back,
        "applied": applied,
        "skipped": skipped,
        "resolved": resolved,
    }
    if mode == "off":
        return report
    rows = items if items is not None else doctor.open_items(github)
    held, stages = _facts_from_store(github.repo)
    if mode == "enforce":
        resolved += resolve_linked_claims(github, rows, held)
        if any(row.get("status") == "revoked" for row in resolved):
            held, stages = _facts_from_store(github.repo)
    for item in rows:
        number = int(item["number"])
        result = _project(item, held.get(number, []), stages.get(number))
        if not result.drift:
            if result.notes:
                held_back.append(_row(item, result))
            continue
        drift.append(_row(item, result))
        if mode != "enforce":
            continue
        try:
            written, reason = _apply(github, item)
        except GitHubError as exc:
            written, reason = None, str(exc)
        if written is None:
            skipped.append({"target": _row(item, result)["target"], "reason": reason})
        else:
            applied.append(written)
    return report


def _apply(github: GitHub, listed: Mapping[str, Any]) -> tuple[dict[str, object] | None, str]:
    """One full-set replacement planned from a fresh item and a fresh store read.

    An item nobody holds is fenced with a short operation lease, so no worker
    can claim it between the read and the write.
    """
    number = int(listed["number"])
    ledger = runtime.module("factory_state_ledger")
    held, _ = _facts_from_store(github.repo)
    token = ""
    if not held.get(number):
        try:
            token = ledger.acquire_operation_lease(github.repo, LEASE_HOLDER, number) or ""
        except Exception as exc:  # noqa: BLE001 - every store fault fails closed
            raise StoreRefused(f"factory store unavailable ({type(exc).__name__})") from exc
        if not token:
            return None, "claimed while the run was reading it"
    try:
        held, stages = _facts_from_store(github.repo)
        live = dict(obj(github.repo_api(f"issues/{number}")))
        if live.get("state") == "closed":
            return None, "no longer open"
        if (
            not doctor.complete_open_item(live)
            or live["number"] != number
            or ("pull_request" in live) != ("pull_request" in listed)
        ):
            return None, "live item is incomplete or mismatched"
        result = _project(live, held.get(number, []), stages.get(number), token)
        if not result.drift:
            return None, "already matches"
        if not result.expected:
            return None, "the change would remove every label"
        github.replace_labels(number, sorted(result.expected))
        return _row(listed, result), ""
    finally:
        if token:
            ledger.release_operation_lease(github.repo, number, token, "labels projected")
