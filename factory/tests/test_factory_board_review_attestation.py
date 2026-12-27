"""A connector comment is an authorization receipt only with a real assigned review."""
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from factory_board_jobs import Job
import factory_board_receipt as receipts
import factory_outside_approval as outside
import factory_serial_review as serial
from tests.test_factory_board_approval_receipts import (
    DIFF, Gate, HEAD, OLD, PR, REPO, accepted, fetcher, reject, verdict,
)


class DB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript((Path(__file__).parents[1] / ".github/factory-state.sqlite.sql").read_text())

    def read(self, sql, params):
        return [dict(row) for row in self.conn.execute(sql, params)]

    def write(self, sql, params):
        self.conn.execute(sql, params)


class TestAttestation(TestCase):
    def setUp(self):
        self.db = DB()
        self.addCleanup(self.db.conn.close)
        self.now = int(datetime.now(UTC).timestamp())
        self.source = verdict(stamp=datetime.fromtimestamp(self.now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.source["performed_via_github_app"] = {"slug": receipts.APP}
        self.db.write(
            "INSERT INTO factory_lease(lease_key, repo, kind, claim_id, acquired_at, expires_at, detail)"
            " VALUES('lease', :repo, 'external', 'claim', :begin, :end, :detail)",
            {"repo": REPO, "begin": self.now - 20, "end": self.now + 120,
             "detail": json.dumps({"target": f"pr:{PR}", "action": "review", "head": HEAD,
                                    "client": "dot-1", "actor": "1"})},
        )
        self.delivery(1, "push", "", {"sender": {"login": "acme", "type": "User"}})
        self.db.write(
            "INSERT INTO factory_board_ask(repo, delivery, position, agent, worker, action, at)"
            " VALUES(:repo, 1, 0, 'dot-1', '1', 'next', :at)",
            {"repo": REPO, "at": self.now - 25},
        )
        self.delivery(2, "issue_comment", "created", {"comment": self.source})
        for name, value in [("store", lambda: self.db), ("enabled", lambda: True)]:
            patcher = patch.object(receipts.core, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def delivery(self, id, event, action, payload):
        self.db.write(
            "INSERT INTO factory_github_delivery(rowid, delivery_id, repo, event, action, number,"
            " head_sha, received_at, payload) VALUES(:id, :uuid, :repo, :event, :action, :number, '',"
            " :at, :payload)",
            {"id": id, "uuid": f"delivery-{id}", "repo": REPO, "event": event, "action": action,
             "number": PR, "at": self.now, "payload": json.dumps(payload)},
        )

    def capture(self):
        statements = receipts.capture(REPO, PR, {"event": "issue_comment", "action": "created", "id": 2},
                                      self.source)
        for sql, params in statements:
            self.db.write(sql, params)
        return bool(statements)

    def decide(self, rejection=None, model="gpt-6.2-sol"):
        rejection = rejection or reject(OLD)
        rejection = {**rejection, "submitted_at": datetime.fromtimestamp(
            self.now - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        standing = {"approved": False, "reviewed_sha": rejection["commit_id"],
                    "submitted_at": rejection["submitted_at"], "review_id": 10}
        with patch.object(outside, "record", return_value=True):
            return serial.board_approval(outside, REPO, PR, HEAD, fetcher(self.source, rejection, model),
                                         False, set(), Gate(), standing)[0]

    def test_worker_instructions_match_created_comment(self):
        steps = "\n".join(Job(PR, "pr", "review", "test", HEAD).steps())
        self.assertIn("PR conversation comment", steps)
        self.assertIn(f"Reviewed {HEAD}", steps)
        self.assertIn("Model:", steps)
        self.assertIn("Verdict:", steps)

    def test_connector_without_receipt_still_approves_unrejected_pr(self):
        self.assertTrue(accepted(self.source))
        identity = outside.patch_identity(DIFF)
        assert identity is not None
        carried = verdict(head=OLD, extras=outside.patch_lines(identity))
        carried["performed_via_github_app"] = self.source["performed_via_github_app"]
        self.assertTrue(accepted(carried))
        self.assertFalse(accepted(carried, reject()))

    def test_real_board_review_survives_release_and_answers_older_rejection(self):
        self.assertFalse(self.decide())
        self.assertTrue(self.capture())
        self.assertTrue(self.capture())  # replay is idempotent
        self.db.write("DELETE FROM factory_lease", {})
        self.assertTrue(self.decide())
        self.assertFalse(self.decide(reject(HEAD)))
        self.assertFalse(self.decide(model="gpt-6-luna"))
        self.assertIsNone(receipts.submission(REPO, PR + 1, HEAD, self.source))
        self.assertIsNone(receipts.submission(REPO, PR, OLD, self.source))
        self.source["updated_at"] = "2027-12-31T00:00:00Z"
        self.assertFalse(self.decide())

    def test_wrong_role_or_head_no_receipt(self):
        for field, value in [("action", "ci-repair"), ("head", OLD), ("target", "pr:41")]:
            self.db.write("UPDATE factory_lease SET detail=json_set(detail, :field, :value)",
                          {"field": f"$.{field}", "value": value})
            self.assertFalse(self.capture())
        self.assertFalse(self.decide())

    def test_expired_lease_no_receipt(self):
        self.db.write("UPDATE factory_lease SET expires_at = :now", {"now": self.now - 1})
        self.assertFalse(self.capture())
        self.assertFalse(self.decide())

    def test_unbound_actor_no_receipt(self):
        self.db.write("UPDATE factory_github_delivery SET payload=json_set(payload,'$.sender.login','other')"
                      " WHERE rowid=1", {})
        self.assertFalse(self.capture())
        self.assertFalse(self.decide())

    def test_wrong_actor_or_edited_source_no_receipt(self):
        self.source["user"] = {"login": "other", "type": "User"}
        self.assertFalse(self.capture())
        self.source["user"]["login"] = "acme"
        self.source["updated_at"] = "2027-12-31T00:00:00Z"
        self.assertFalse(self.capture())
        self.assertFalse(self.decide())
