"""Two-phase comment release: free the lease now; only Actions verifies delivery later.

A receipt and the deletion of its exact lease are one store batch. A delayed
job uses the immutable receipt, never the item's current holder. Publication
briefly fences only the evidence PR, not the released issue or a successor.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import factory_turso_core as core
from factory_libsql import placeholders
from factory_state_ledger_core import _target_key
from factory_turso_external import ORIGIN, _claim, _external_key, _fence, _require


def _key(repo, comment_id):
    if not core.REPO_RE.fullmatch(repo) or type(comment_id) is not int or comment_id <= 0:
        raise ValueError("invalid release repository or comment")
    return f"comment-release:{repo}:{comment_id}"


def read(repo, comment_id):
    _require()
    rows = core.store().read(
        "SELECT detail FROM factory_state_events WHERE repo=:r AND event_id=:i",
        {"r": repo, "i": _key(repo, comment_id)},
    )
    return json.loads(rows[0]["detail"]) if rows else None


def begin(
    *, repo, actor, client, number, comment_id, created_at, claim_id, evidence, head, metadata=""
):
    """Release only an unexpired lease that already existed when this comment was posted."""
    event = _key(repo, comment_id)
    before = read(repo, comment_id)
    if before is not None:
        return (
            before
            if (actor, client, number) == (before["actor"], before["client"], before["number"])
            else None
        )
    db = core.store()
    claim = _claim(db, repo, claim_id)
    if not claim or (actor, client) != (claim["actor"], claim["client"]):
        return None
    targets = claim["targets"]
    # The claim's immutable target list includes the linked issue of a PR.
    # Either covered item may release the exact same named lease.
    if number not in targets:
        return None
    released = datetime.fromisoformat(created_at)
    if released.tzinfo is None:
        raise ValueError("release timestamp must be offset aware")
    if evidence and (
        not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*", evidence)
        or not core.HEAD_RE.fullmatch(head)
    ):
        raise ValueError("release evidence must identify one exact same-repo PR head")
    if metadata and (not evidence or not re.fullmatch(r"[0-9a-f]{64}", metadata)):
        raise ValueError("invalid release evidence metadata digest")
    anchor = _external_key(repo, claim_id)
    guard, params = _fence(repo, claim_id, targets, active=True)
    # GitHub timestamps have one-second precision. Equal seconds don't establish
    # ordering, so leave ambiguous events alone rather than free a replacement.
    guard += (
        " AND EXISTS (SELECT 1 FROM factory_lease WHERE lease_key=:f_key"
        " AND acquired_at < :created AND (detail->>'pending' IS NULL OR"
        " detail->>'pending_until' <= unixepoch()))"
    )
    params["created"] = int(released.timestamp())
    receipt = {
        **claim,
        "event_id": event,
        "comment_id": comment_id,
        "number": number,
        "evidence": evidence,
        "evidence_head": head,
        **({"evidence_metadata": metadata} if metadata else {}),
    }
    accepted, ap = core.event_guard(event)
    keys, kp = placeholders("release_key", [anchor, *[_target_key(repo, n) for n in targets]])
    stmts = [
        core.event_insert(
            repo,
            ORIGIN,
            "external_released",
            receipt,
            subject_type="target",
            subject_number=number,
            guard=(guard, params),
        ),
        (
            f"DELETE FROM factory_lease WHERE lease_key IN ({keys}) AND claim_id=:old"
            f" AND {accepted} AND EXISTS (SELECT 1 FROM factory_state_events"
            " WHERE event_id=:g_event AND claim_id=:old)",
            {**ap, **kp, "old": claim_id},
        ),
    ]
    core.reconciled_batch(db, stmts, lambda: core.event_exists(db, event))
    saved = read(repo, comment_id)
    return (
        saved
        if saved and (saved["actor"], saved["client"], saved["number"]) == (actor, client, number)
        else None
    )


@dataclass(frozen=True, slots=True)
class Publication:
    state: Literal[
        "published",
        "already-published",
        "refused",
        "retryable",
        "unknown",
        "evidence-target-held",
        "publication-fence-lost",
    ]
    reason: str = ""


def _verification_failure(error: Exception) -> Publication:
    # Never expose remote error bodies, credentials, or arbitrary exception text.
    if isinstance(error, json.JSONDecodeError):
        return Publication("retryable", "verification returned unreadable evidence")
    if isinstance(error, ValueError):
        message = str(error)
        if message.startswith(
            (
                "evidence PR head changed",
                "the pull request moved",
                "head moved:",
                "the PR moved",
                "no new commit on the claimed PR",
            )
        ):
            return Publication("refused", "the PR head does not match this release")
        if message.startswith(("partial handoff metadata changed", "handoff metadata changed")):
            return Publication("refused", "the PR metadata does not match this release")
        if message.startswith(
            (
                "no Approve or Request changes",
                "no current exact-head review summary",
                "the evidence is not the claimant's latest decisive review",
            )
        ):
            return Publication("refused", "no decisive review verdict matches this release")
        return Publication("refused", "handoff evidence did not satisfy verification")
    return Publication("retryable", "verification could not complete")


def publish(repo, receipt, pr, verify: Callable[[], object]) -> Publication:
    """Publish the old receipt once without deleting or writing a successor's lease."""
    try:
        return _publish(repo, receipt, pr, verify)
    except Exception:
        # A store read/write may have failed after dispatch. A retry checks the
        # durable event before invoking verification.
        return Publication("unknown", "publication could not be confirmed in the store")


def _publish(repo, receipt, pr, verify: Callable[[], object]) -> Publication:
    key = _key(repo, receipt["comment_id"])
    if (
        read(repo, receipt["comment_id"]) != receipt
        or receipt["evidence"] != f"https://github.com/{repo}/pull/{pr}"
    ):
        return Publication("refused", "no matching durable release receipt")
    db = core.store()
    done = key + ":published"
    if core.event_exists(db, done):
        return Publication("already-published")
    target = _target_key(repo, pr)
    token = str(uuid.uuid4())
    free, fp = core.free_keys_guard([target])
    slots, sp = core.free_slot_targets_guard([pr])
    free += (
        " AND "
        + slots
        + " AND NOT EXISTS (SELECT 1 FROM factory_state_events WHERE event_id=:done)"
    )
    params = {**fp, **sp, "repo": repo, "done": done}
    own, own_params = core.held_guard(target, token)
    own = own.removesuffix(")") + " AND expires_at > unixepoch())"
    reserved = core.lease_upsert(
        key=target,
        repo=repo,
        kind="target",
        token=token,
        ttl=600,
        number=pr,
        operation="publish-comment-release",
        targets=[pr],
        guard=(free, params),
    )
    core.reconciled_batch(db, [reserved], lambda: core.claim_of(db, target) == token)
    if core.claim_of(db, target) != token:
        return (
            Publication("already-published")
            if core.event_exists(db, done)
            else Publication("evidence-target-held", "the evidence PR is reserved by another job")
        )
    cleanup = (
        "DELETE FROM factory_lease WHERE lease_key=:k AND claim_id=:t",
        {"k": target, "t": token},
    )
    try:
        try:
            verify()
        except Exception as error:
            return _verification_failure(error)
        stmt = core.event_insert(
            repo,
            ORIGIN,
            "external_handoff",
            {**receipt, "event_id": done},
            subject_type="target",
            subject_number=pr,
            guard=(own, own_params),
        )
        core.reconciled_batch(db, [stmt], lambda: core.event_exists(db, done))
        return (
            Publication("published")
            if core.event_exists(db, done)
            else Publication("publication-fence-lost", "the evidence PR reservation was lost")
        )
    finally:
        db.batch([cleanup])


def status_unowned(repo, number) -> bool:
    """Deny a release projection when a new external or internal owner holds it."""
    free, fp = core.free_keys_guard([_target_key(repo, number)])
    slots, sp = core.free_slot_targets_guard([number])
    return bool(
        core.store().read(
            f"SELECT 1 AS unowned WHERE {free} AND {slots}", {**fp, **sp, "repo": repo}
        )
    )
