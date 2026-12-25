"""A local mirror health probe cannot create or repair a mirror."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from rotisserie.factory_console.service import local_claim_mirror as mirror
from rotisserie.factory_console.service.local_mirror_health import MirrorHealth, inspect
from rotisserie.factory_console.service.store_claims import Claims

REPO = "acme/comics"


class TestLocalMirrorHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "mirror.sqlite"

    def check(self, now: int = 105) -> MirrorHealth:
        return inspect(self.path, REPO, now=now, max_age_seconds=10)

    def test_missing_does_not_create_database(self) -> None:
        result = self.check()
        self.assertEqual(result.status, "warn")
        self.assertIn("missing", result.text)
        self.assertFalse(self.path.exists())

    def test_fresh_stale_and_future_snapshot(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            mirror.initialize(db)
            mirror.reconcile(db, REPO, Claims({}), captured_at=100)
        before = self.path.read_bytes()
        self.assertEqual(self.check().status, "ok")
        self.assertIn("5 seconds", self.check().text)
        self.assertEqual(self.check(110).status, "ok")
        self.assertEqual(self.check(111).status, "warn")
        self.assertIn("11 seconds", self.check(111).text)
        self.assertEqual(self.check(99).status, "warn")
        self.assertIn("future", self.check(99).text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_capture_marker_is_unreadable(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            mirror.initialize(db)
            for value in (100.5, float("inf"), -1, 0, "invalid", b"100"):
                with self.subTest(value=value):
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO mirror_claim_snapshot VALUES (?, ?)",
                            (REPO, value),
                        )
                    self.assertEqual(
                        self.check(), MirrorHealth("warn", "local mirror is unreadable")
                    )

    def test_no_snapshot_or_wrong_database(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            mirror.initialize(db)
            mirror.reconcile(db, "acme/other", Claims({}), captured_at=100)
        self.assertIn("no snapshot", self.check().text)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE unrelated(secret TEXT)")
        self.assertEqual(self.check().status, "warn")
        self.assertIn("unreadable", self.check().text)

    def test_corrupt_or_busy_mirror_is_not_repaired(self) -> None:
        self.path.write_bytes(b"not a database")
        self.assertIn("unreadable", self.check().text)
        self.assertEqual(self.path.read_bytes(), b"not a database")
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as db, db:
            mirror.initialize(db)
            mirror.reconcile(db, REPO, Claims({}), captured_at=100)
            db.execute("BEGIN EXCLUSIVE")
            self.assertIn("unreadable", self.check().text)
            db.rollback()
        self.assertEqual(self.check().status, "ok")
