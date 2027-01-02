"""The local board's open items, kept current from recorded webhook deliveries.

Nothing here calls GitHub. ``load`` takes one first copy of the open items as
JSON; after that ``refresh`` applies each delivery the webhook receiver stored.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import factory_board_receipt as receipts
import factory_turso_core as core
import factory_turso_cursors as cursors

CURSOR = "board-items"
PAGE = 200
KEEP_SECONDS = 30 * 86400
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
VERDICT = re.compile(r"(?im)^\s*verdict:\s*(approve|changes-requested)\s*$")
ASK = re.compile(
    r"(next|stuck) ([a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,40}?)(?:-(\d{1,2}))?(?::\s*(.+))?"
)
OWN_CHECKS = "rotisserie / "  # the factory's own housekeeping says nothing about the code
# Every other conclusion, known or not, means the check did not pass.
CHECK_STATE = {"success": "passed", "neutral": "skipped", "skipped": "skipped"}
LOCK = threading.RLock()

_SUBJECT_EVENTS = ("issues", "pull_request", "pull_request_review", "issue_comment")
_READ = """
SELECT rowid AS id, event, action, received_at,
  CASE WHEN event IN ('issues', 'issue_comment') THEN json_extract(payload, '$.issue')
       WHEN event IN ('pull_request', 'pull_request_review')
       THEN json_extract(payload, '$.pull_request') END AS subject,
  CASE event WHEN 'issue_comment' THEN json_extract(payload, '$.comment')
             WHEN 'pull_request_review' THEN json_extract(payload, '$.review')
             WHEN 'check_run' THEN json_object(
               'id', json_extract(payload, '$.check_run.id'),
               'name', json_extract(payload, '$.check_run.name'),
               'head', json_extract(payload, '$.check_run.head_sha'),
               'status', json_extract(payload, '$.check_run.status'),
               'conclusion', json_extract(payload, '$.check_run.conclusion'))
             WHEN 'push' THEN json_extract(payload, '$.commits') END AS extra
FROM factory_github_delivery
WHERE rowid > :after AND rowid <= :last AND repo = :repo COLLATE NOCASE
  AND (event IN ('issues', 'pull_request', 'pull_request_review', 'issue_comment', 'check_run')
    OR (event = 'push' AND json_extract(payload, '$.ref') = :ref))
ORDER BY rowid LIMIT :page
"""

Statement = tuple[str, dict[str, Any]]


def ask_branch() -> str:
    """The branch agents push to when they want something from the board."""
    return os.environ.get("BOARD_BRANCH") or "board"


def item_statements(repo: str, subject: Mapping[str, Any], kind: str) -> list[Statement]:
    """Store one open issue or pull request; a closed one leaves the board."""
    number = int(subject["number"])
    key = {"repo": repo, "number": number}
    updated = str(subject.get("updated_at") or "")
    if subject.get("state") != "open":
        return [
            (
                "DELETE FROM factory_board_item WHERE repo = :repo AND number = :number"
                " AND updated_at <= :updated",
                key | {"updated": updated},
            ),
            (
                "DELETE FROM factory_board_label WHERE repo = :repo AND number = :number"
                " AND NOT EXISTS (SELECT 1 FROM factory_board_item WHERE repo = :repo"
                " AND number = :number)",
                key,
            ),
        ]
    head = subject.get("head") or {}
    state = subject.get("mergeable_state")
    newest = (
        " WHERE EXISTS (SELECT 1 FROM factory_board_item WHERE repo = :repo"
        " AND number = :number AND updated_at = :updated)"
    )
    statements: list[Statement] = [
        (
            "INSERT INTO factory_board_item (repo, number, kind, title, body, head, branch,"
            " draft, conflict, created_at, updated_at) VALUES (:repo, :number, :kind, :title,"
            " :body, :head, :branch, :draft, :conflict = 1, :created, :updated)"
            " ON CONFLICT (repo, number) DO UPDATE SET title = excluded.title,"
            " body = excluded.body, branch = excluded.branch, draft = excluded.draft,"
            " conflict = CASE WHEN :conflict >= 0 THEN :conflict"
            "   WHEN factory_board_item.head = excluded.head THEN factory_board_item.conflict"
            "   ELSE 0 END,"
            " head = excluded.head, updated_at = excluded.updated_at"
            " WHERE excluded.updated_at >= factory_board_item.updated_at",
            key
            | {
                "kind": kind,
                "title": str(subject.get("title") or ""),
                "body": str(subject.get("body") or ""),
                "head": str(head.get("sha") or ""),
                "branch": str(head.get("ref") or ""),
                "draft": int(bool(subject.get("draft"))),
                "conflict": 1 if state == "dirty" else -1 if state in (None, "unknown") else 0,
                "created": str(subject.get("created_at") or updated),
                "updated": updated,
            },
        )
    ]
    if isinstance(subject.get("labels"), list):
        names = json.dumps(sorted({str(label["name"]) for label in subject["labels"]}))
        params = key | {"updated": updated, "names": names}
        statements += [
            (
                "DELETE FROM factory_board_label" + newest + " AND repo = :repo"
                " AND number = :number AND name NOT IN (SELECT value FROM json_each(:names))",
                params,
            ),
            (
                "INSERT OR IGNORE INTO factory_board_label (repo, number, name)"
                " SELECT :repo, :number, value FROM json_each(:names)" + newest,
                params,
            ),
        ]
    return statements


def verdict_statement(repo: str, number: int, verdict: str, head: str, source: str) -> Statement:
    """``head`` empty means the review did not name one: use the item's own."""
    return (
        "UPDATE factory_board_item SET verdict = :verdict, verdict_source = :source,"
        " verdict_head = CASE WHEN :head = '' THEN head ELSE :head END"
        " WHERE repo = :repo AND number = :number AND kind = 'pr'",
        {"repo": repo, "number": number, "verdict": verdict, "head": head, "source": source},
    )


def withdraw_statement(repo: str, number: int, source: str) -> Statement:
    """Forget the newest verdict when its own review or comment was taken back.

    The board keeps only the newest verdict. Without it, the pull request gets a fresh
    review, on purpose: an older verdict that somebody already answered must not return.
    """
    return (
        "UPDATE factory_board_item SET verdict = '', verdict_head = '', verdict_source = ''"
        " WHERE repo = :repo AND number = :number AND verdict_source = :source",
        {"repo": repo, "number": number, "source": source},
    )


def _verdict(event: str, extra: Mapping[str, Any]) -> str:
    if extra.get("author_association") not in TRUSTED:
        return ""
    if event == "pull_request_review":
        state = str(extra.get("state") or "").lower()
        if state in ("approved", "changes_requested"):
            return "approve" if state == "approved" else "changes-requested"
    found = VERDICT.findall(str(extra.get("body") or ""))
    return found[-1].lower() if found else ""


def check_statement(repo: str, check: Mapping[str, Any], seen_at: int) -> Statement:
    done = check.get("status") == "completed"
    state = CHECK_STATE.get(str(check.get("conclusion")), "failed") if done else "running"
    return (
        "INSERT INTO factory_board_check (repo, head, name, run_id, state, seen_at)"
        " VALUES (:repo, :head, :name, :run, :state, :seen)"
        " ON CONFLICT (repo, head, name) DO UPDATE SET run_id = excluded.run_id,"
        " state = excluded.state, seen_at = excluded.seen_at"
        " WHERE excluded.run_id > factory_board_check.run_id"
        " OR (excluded.run_id = factory_board_check.run_id AND excluded.state <> 'running')",
        {
            "repo": repo,
            "head": str(check["head"]),
            "name": str(check["name"]),
            "run": int(check["id"]),
            "state": state,
            "seen": seen_at,
        },
    )


def ask_statements(repo: str, row: Mapping[str, Any], commits: Any) -> list[Statement]:
    """What agents asked for. Only someone who can already push to the repository gets here."""
    statements: list[Statement] = []
    for position, commit in enumerate(commits or []):
        found = ASK.fullmatch(str(commit.get("message") or "").partition("\n")[0].strip())
        if found:
            statements.append(
                (
                    "INSERT OR IGNORE INTO factory_board_ask"
                    " (repo, delivery, position, agent, worker, action, note, at)"
                    " VALUES (:repo, :delivery, :position, :agent, :worker, :action, :note, :at)",
                    {
                        "repo": repo,
                        "delivery": int(row["id"]),
                        "position": position,
                        "agent": found[2],
                        "worker": str(int(found[3] or 1)),
                        "action": found[1],
                        "note": (found[4] or "")[:500],
                        "at": int(row["received_at"]),
                    },
                )
            )
    return statements


def reopened_statement(repo: str, number: int, at: int) -> Statement:
    """A reopened issue starts fresh: forget who gave it up or called it already done."""
    return (
        "DELETE FROM factory_board_outcome WHERE repo = :repo AND number = :number"
        " AND result = 'gave-up' AND at <= :at",
        {"repo": repo, "number": number, "at": at},
    )


def _apply(repo: str, row: Mapping[str, Any]) -> list[Statement]:
    event = str(row["event"])
    extra = json.loads(row["extra"]) if row["extra"] else {}
    if event == "push":
        return ask_statements(repo, row, extra)
    if event == "check_run":
        if not extra.get("id") or str(extra.get("name")).startswith(OWN_CHECKS):
            return []
        return [check_statement(repo, extra, int(row["received_at"]))]
    subject = json.loads(row["subject"]) if row["subject"] else None
    if event not in _SUBJECT_EVENTS or not subject:
        return []
    statements: list[Statement] = []
    is_pr = event.startswith("pull_request") or "pull_request" in subject
    # A comment or review carries only part of a pull request; its own events carry the rest.
    if event in ("issues", "pull_request"):
        statements += item_statements(repo, subject, "pr" if is_pr else "issue")
        if event == "issues" and row["action"] == "reopened":
            at = int(row["received_at"])
            statements.append(reopened_statement(repo, int(subject["number"]), at))
    elif is_pr and extra.get("id"):
        number, source = int(subject["number"]), f"{event}:{extra['id']}"
        kept = row["action"] in ("submitted", "created", "edited")
        verdict = _verdict(event, extra) if kept else ""
        if verdict:
            head = str(extra.get("commit_id") or "")
            statements.append(verdict_statement(repo, number, verdict, head, source))
            statements += receipts.capture(repo, number, row, extra)
        else:
            statements.append(withdraw_statement(repo, number, source))
    return statements


def reconcile(repo: str) -> None:
    """Drop board items closed before the last complete catch-up scan.

    Webhooks are the fast path. A missed closure delivery used to leave a merged
    pull request or closed issue on the board forever. The catch-up snapshot lists
    everything open when its scan started; older items absent from that list are
    closed. Items updated at or after the scan started stay, since the list may
    not have included a change made while it was paginating.
    """
    rows = core.store().read(
        "SELECT started_ns, inventory FROM factory_github_snapshot WHERE repo = :repo",
        {"repo": repo},
    )
    if not rows:
        return
    snapshot = json.loads(str(rows[0]["inventory"]))
    items = snapshot.get("items", snapshot)
    started = int(rows[0]["started_ns"] or 0) // 1_000_000_000
    if started <= 0:
        return
    cutoff = datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    gone = {
        "repo": repo,
        "open": json.dumps(sorted({int(number) for number in items})),
        "cutoff": cutoff,
    }
    core.store().batch(
        [
            (
                "DELETE FROM factory_board_item WHERE repo = :repo AND updated_at < :cutoff"
                " AND number NOT IN (SELECT value FROM json_each(:open))",
                gone,
            ),
            (
                "DELETE FROM factory_board_label WHERE repo = :repo AND number NOT IN"
                " (SELECT number FROM factory_board_item WHERE repo = :repo)",
                {"repo": repo},
            ),
        ]
    )


def refresh(repo: str) -> int:
    """Apply every stored delivery the board has not seen; returns how many."""
    db = core.store()
    applied = 0
    where = {"repo": repo, "ref": f"refs/heads/{ask_branch()}", "page": PAGE}
    with LOCK:
        found = cursors.get(repo, CURSOR)
        after = found[0] if found else 0
        last = int(
            db.read("SELECT coalesce(max(rowid), 0) AS n FROM factory_github_delivery")[0]["n"]
        )
        while after < last:
            rows = db.read(_READ, where | {"after": after, "last": last})
            statements = [s for row in rows for s in _apply(repo, row)]
            if statements:
                db.batch(statements)
            applied += len(rows)
            after = int(rows[-1]["id"]) if len(rows) == PAGE else last
            cursors.advance(repo, CURSOR, after, {})
    reconcile(repo)
    return applied


def prune(repo: str) -> None:
    """Drop results of commits no open item points at, and old outcomes."""
    old = {"repo": repo, "old": int(time.time()) - KEEP_SECONDS}
    core.store().batch(
        [
            (
                "DELETE FROM factory_board_check WHERE repo = :repo"
                " AND seen_at < unixepoch() - 86400"
                " AND head NOT IN (SELECT head FROM factory_board_item WHERE repo = :repo)",
                {"repo": repo},
            ),
            ("DELETE FROM factory_board_outcome WHERE repo = :repo AND at < :old", old),
            ("DELETE FROM factory_board_ask WHERE repo = :repo AND at < :old", old),
        ]
    )


def mark_conflicts(repo: str, pulls: list[dict[str, Any]]) -> int:
    """Record which open pull requests clash with main; returns how many do.

    Main moving sends no event for the pull requests it leaves in conflict, so the
    merge job reports them. ``UNKNOWN`` is GitHub still computing and changes nothing.
    """
    known = [p for p in pulls if p.get("mergeable") in ("MERGEABLE", "CONFLICTING")]
    statements: list[Statement] = [
        (
            "UPDATE factory_board_item SET conflict = :conflict WHERE repo = :repo"
            " AND number = :number AND head = :head AND kind = 'pr'",
            {
                "repo": repo,
                "number": int(p["number"]),
                "head": str(p["headRefOid"]),
                "conflict": int(p["mergeable"] == "CONFLICTING"),
            },
        )
        for p in known
    ]
    if statements:
        core.store().batch(statements)
    return sum(p["mergeable"] == "CONFLICTING" for p in known)


def load(repo: str, subjects: list[dict[str, Any]]) -> int:
    """Take one full copy of the open items, in the shape GitHub's list call returns."""
    statements: list[Statement] = []
    for subject in subjects:
        # The issue list repeats every pull request without its head commit.
        if "pull_request" not in subject:
            statements += item_statements(repo, subject, "pr" if "head" in subject else "issue")
    # An item missing from the list closed before the list's newest change was made.
    # An empty list says that nothing is open, so every item goes: "9" sorts after any date.
    gone = {
        "repo": repo,
        "open": json.dumps([int(subject["number"]) for subject in subjects]),
        "newest": max((str(subject.get("updated_at") or "") for subject in subjects), default="9"),
    }
    statements += [
        (
            "DELETE FROM factory_board_item WHERE repo = :repo AND updated_at < :newest"
            " AND number NOT IN (SELECT value FROM json_each(:open))",
            gone,
        ),
        (
            "DELETE FROM factory_board_label WHERE repo = :repo AND number NOT IN"
            " (SELECT number FROM factory_board_item WHERE repo = :repo)",
            {"repo": repo},
        ),
    ]
    core.store().batch(statements)
    return len(subjects)


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("load", "conflicts"):
        raise SystemExit("usage: factory_board_items.py load|conflicts OWNER/REPO < items.json")
    print(f"applied {refresh(sys.argv[2])} deliveries")
    if sys.argv[1] == "conflicts":
        print(f"marked {mark_conflicts(sys.argv[2], json.load(sys.stdin))} conflicting")
        return 0
    print(f"loaded {load(sys.argv[2], json.load(sys.stdin))} items")
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
