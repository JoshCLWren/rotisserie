"""Read the retry window from signed issue_comment deliveries."""

import json
from itertools import batched

import factory_libsql as libsql
from factory_attempt_history import Comment
from factory_github_webhook import RETENTION_SECONDS

# Bound the response even when comments approach GitHub's body size limit.
PAGE = 50

# Select changes by receipt time so catch-up deliveries reach the next delta.
# Rank over *all* retained versions of those IDs so replaying an old creation
# cannot undo an edit. Deletion is terminal, even with an old updated_at.
QUERY = """
WITH versions AS (
    SELECT rowid AS seq, delivery_id, action, received_at,
           json_extract(payload, '$.comment.id') AS id,
           json_extract(payload, '$.comment.updated_at') AS updated
    FROM factory_github_delivery
    WHERE repo = :repo AND event = 'issue_comment'
      AND (:target IS NULL OR number = :target)
), ranked AS (
    SELECT delivery_id, id,
           max(received_at) OVER (PARTITION BY id) AS changed,
           row_number() OVER (
               PARTITION BY id ORDER BY action = 'deleted' DESC, updated DESC,
                   action = 'edited' DESC, received_at DESC, seq DESC
           ) AS position
    FROM versions
)
SELECT delivery_id FROM ranked
WHERE position = 1 AND changed >= :since
ORDER BY id
"""

BODIES = """
SELECT action, payload -> '$.comment' AS comment
FROM factory_github_delivery
WHERE repo = :repo AND event = 'issue_comment'
  AND delivery_id IN (SELECT value FROM json_each(:ids))
ORDER BY json_extract(payload, '$.comment.id')
"""


def _replacement(row: libsql.Row) -> Comment:
    comment = json.loads(row["comment"] or "null")
    identity = comment.get("id") if isinstance(comment, dict) else None
    if type(identity) is not int or identity <= 0:
        raise RuntimeError("invalid recorded comment identity")
    if row["action"] == "deleted":
        # Replace the cached body so the old marker no longer counts.
        return {"id": identity}
    if row["action"] not in ("created", "edited") or not isinstance(comment.get("body"), str):
        raise RuntimeError("invalid recorded comment")
    return comment


def pages(repo: str, target: int | None, since: int) -> list[list[Comment]]:
    """Select immutable delivery IDs once, then page their bodies by primary key."""
    store = libsql.connect()
    selected = store.read(QUERY, {"repo": repo, "target": target, "since": since})
    result: list[list[Comment]] = []
    for ids in batched((row["delivery_id"] for row in selected), PAGE):
        rows = store.read(BODIES, {"repo": repo, "ids": json.dumps(ids)})
        if len(rows) != len(ids):
            raise RuntimeError("recorded retry history expired during pagination")
        result.append([_replacement(row) for row in rows])
    return result or [[]]
