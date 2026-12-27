"""Attest a real board review from its signed, immutable comment delivery.

This is a narrowly authorized connector receipt, not authority to create
controller markers or dispense with native approval. Model identity is the
reviewer's declaration. The canonical outside evaluator checks contributors.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

import factory_outside_verdict as verdicts
import factory_turso_core as core

APP = "chatgpt-codex-connector"
ORIGIN = "rotisserie-board"
EVENT = "board_review_receipt"


def connector(row: Mapping[str, Any]) -> bool:
    app = row.get("performed_via_github_app")
    return isinstance(app, Mapping) and app.get("slug") == APP


def _details(repo: str, head: str, row: Mapping[str, Any]) -> dict[str, Any] | None:
    user = row.get("user") or {}
    body = str(row.get("body") or "")
    rid, stamp = row.get("id"), row.get("created_at")
    models = re.findall(r"(?m)^Model:[ \t]*(.*)$", body)
    if (
        not connector(row) or user.get("type") != "User"
        or str(user.get("login") or "").casefold() != repo.split("/")[0].casefold()
        or row.get("author_association") != "OWNER"
        or type(rid) is not int or rid <= 0 or not isinstance(stamp, str)
        or row.get("updated_at") != stamp
        or not re.fullmatch(r"[0-9a-f]{40}", head)
        or head not in body or not verdicts.names_head(body, head)
        or verdicts.verdict_of(body) != "approve" or len(models) != 1
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*", models[0])
        or not re.search(r"[0-9]", models[0])
    ):
        return None
    return {
        "head": head, "source_id": rid, "at": stamp, "model": models[0],
        "actor": user["login"], "app": APP, "verdict": "approve",
        "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
    }


def capture(repo: str, number: int, row: Mapping[str, Any], comment: Mapping[str, Any]):
    """Append exactly one receipt while the assigned review lease still exists."""
    if row["event"] != "issue_comment" or row["action"] != "created" or not connector(comment):
        return []
    db = core.store()
    matches = db.read(
        """
        SELECT l.claim_id, l.detail ->> 'client' AS agent,
               l.detail ->> 'actor' AS worker, l.detail ->> 'head' AS head,
               d.delivery_id
        FROM factory_lease l JOIN factory_github_delivery d ON d.rowid = :delivery
        WHERE l.repo = :repo AND l.kind = 'external'
          AND l.detail ->> 'target' = :target AND l.detail ->> 'action' = 'review'
          AND d.repo = l.repo COLLATE NOCASE AND d.event = 'issue_comment'
          AND d.action = 'created' AND d.number = :number
          AND d.received_at BETWEEN l.acquired_at AND l.expires_at - 1
          AND unixepoch(d.payload ->> '$.comment.created_at')
              BETWEEN l.acquired_at AND l.expires_at - 1
          AND EXISTS (
            SELECT 1 FROM factory_board_ask a JOIN factory_github_delivery p ON p.rowid = a.delivery
            WHERE a.repo = l.repo AND a.agent = l.detail ->> 'client'
              AND a.worker = l.detail ->> 'actor' AND a.action = 'next'
              AND a.at <= l.acquired_at AND a.at >= l.acquired_at - 300
              AND p.repo = l.repo COLLATE NOCASE AND p.event = 'push'
              AND lower(p.payload ->> '$.sender.login') = lower(:owner)
              AND p.payload ->> '$.sender.type' = 'User'
          )
        """,
        {"repo": repo, "target": f"pr:{number}", "number": number,
         "delivery": row["id"], "owner": repo.split("/")[0]},
    )
    if len(matches) != 1:
        return []
    claim = matches[0]
    detail = _details(repo, str(claim["head"]), comment)
    if detail is None or not claim["delivery_id"]:
        return []
    detail.update(
        claim_id=claim["claim_id"], worker=claim["worker"], agent=claim["agent"],
        delivery=claim["delivery_id"], event_id=f"board-review:{repo}:{comment['id']}",
    )
    return [core.event_insert(
        repo, ORIGIN, EVENT, detail, subject_type="pr", subject_number=number,
        guard=("EXISTS (SELECT 1 FROM factory_lease WHERE repo = :repo AND kind = 'external'"
               " AND claim_id = :claim AND detail ->> 'action' = 'review'"
               " AND detail ->> 'target' = :target AND detail ->> 'head' = :head"
               " AND expires_at > unixepoch())",
               {"repo": repo, "claim": claim["claim_id"], "target": f"pr:{number}",
                "head": claim["head"]}),
    )]


def submission(repo: str, number: int, head: str, row: Mapping[str, Any]) -> dict[str, Any] | None:
    """A live REST comment must still match the board's stored created receipt exactly."""
    detail = _details(repo, head, row)
    if detail is None or not core.enabled():
        return None
    try:
        rows = core.store().read(
            "SELECT detail FROM factory_state_events WHERE event_id = :id AND repo = :repo"
            " AND origin = :origin AND event_type = :event AND subject_type = 'pr'"
            " AND subject_number = :number",
            {"id": f"board-review:{repo}:{row['id']}", "repo": repo,
             "origin": ORIGIN, "event": EVENT, "number": number},
        )
        if len(rows) != 1:
            return None
        recorded = json.loads(rows[0]["detail"])
        if not recorded.get("claim_id") or not recorded.get("delivery"):
            return None
        if any(recorded.get(key) != value for key, value in detail.items()):
            return None
    except (RuntimeError, ValueError, OSError, TypeError):
        return None
    return {"source": "comment", "id": detail["source_id"], "at": detail["at"], "head_refs": [head]}
