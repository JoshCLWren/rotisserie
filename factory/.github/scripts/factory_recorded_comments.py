"""Read the retry window from signed issue_comment deliveries."""

import json
from itertools import batched

import factory_libsql as libsql
from factory_attempt_history import Comment
from factory_attempt_history_store import retry_markers
from factory_github_webhook import RETENTION_SECONDS

# Bound the response even when comments approach GitHub's body size limit.
PAGE = 50


class CoverageUnavailable(RuntimeError):
    """Signed deliveries cannot certify the full requested retry window."""


# Only trusted reconciliation can attest to a complete interval. Even a
# delta depends on coverage of the full window represented by its snapshot.
COVERAGE = """
SELECT 1 FROM factory_cursor
WHERE repo = :repo AND name = 'issue-comment-coverage'
  AND cursor_at BETWEEN :now AND max(:now, unixepoch())
  AND json_type(detail, '$.since') = 'integer'
  AND json_extract(detail, '$.since') BETWEEN 0 AND :start
"""

# Drive the join from the small set of changed IDs. A delayed creation
# must still compete with retained edits and terminal deletions.
QUERY = """
WITH changed AS MATERIALIZED (
    SELECT DISTINCT json_extract(payload, '$.comment.id') AS id
    FROM factory_github_delivery INDEXED BY idx_comment_received
    WHERE repo = :repo COLLATE NOCASE AND event = 'issue_comment'
      AND received_at >= :since AND (:target IS NULL OR number = :target)
), ranked AS (
    SELECT delivery_id, changed.id,
           dense_rank() OVER (
               PARTITION BY changed.id ORDER BY action = 'deleted' DESC,
                   json_extract(payload, '$.comment.updated_at') DESC, action = 'edited' DESC
           ) AS position
    FROM changed CROSS JOIN factory_github_delivery INDEXED BY idx_comment_identity
    WHERE repo = :repo COLLATE NOCASE AND event = 'issue_comment'
      AND json_extract(payload, '$.comment.id') IS changed.id
      AND (:target IS NULL OR number = :target)
)
SELECT delivery_id FROM ranked WHERE position = 1 ORDER BY id
"""

BODIES = """
SELECT action, payload -> '$.comment' AS comment
FROM json_each(:ids) AS page CROSS JOIN factory_github_delivery
WHERE repo = :repo COLLATE NOCASE AND event = 'issue_comment'
  AND delivery_id = page.value
ORDER BY page.key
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


def pages(repo: str, target: int | None, since: int, start: int, now: int) -> list[list[Comment]]:
    """Select immutable delivery IDs once, then page their bodies by primary key."""
    store = libsql.connect()
    if not store.read(COVERAGE, {"repo": repo.lower(), "start": start, "now": now}):
        raise CoverageUnavailable("retry history lacks current issue_comment coverage")
    selected = store.read(QUERY, {"repo": repo, "target": target, "since": since})
    # Check after selection so a prune between coverage and selection is
    # visible. Later losses are caught by the body page length check.
    if store.read(
        "SELECT 1 FROM factory_cursor WHERE repo = :repo"
        " AND name = 'issue-comment-pruned' AND cursor_at >= :start",
        {"repo": repo.lower(), "start": start},
    ):
        raise RuntimeError("webhook retention expired inside the retry window")
    result: list[list[Comment]] = []
    previous: Comment | None = None
    window = (start, now)
    for ids in batched((row["delivery_id"] for row in selected), PAGE):
        rows = store.read(BODIES, {"repo": repo, "ids": json.dumps(ids)})
        if len(rows) != len(ids):
            raise RuntimeError("recorded retry history expired during pagination")
        page = []
        for row in rows:
            comment = _replacement(row)
            if previous is not None and previous["id"] == comment["id"]:
                if retry_markers(previous, window=window) != retry_markers(comment, window=window):
                    raise RuntimeError("conflicting recorded comment versions")
                continue
            page.append(comment)
            previous = comment
        result.append(page)
    return result or [[]]
