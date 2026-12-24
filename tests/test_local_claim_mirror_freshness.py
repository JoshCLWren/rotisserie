"""Display refreshes for an unchanged local lease projection, with no live store."""

import sqlite3
from pathlib import Path

import pytest

from rotisserie.factory_console.service import local_claim_mirror as mirror
from rotisserie.factory_console.service.store_claims import Claims


@pytest.mark.parametrize("row_factory", [None, sqlite3.Row], ids=["tuple", "row"])
def test_empty_capture_refreshes_once_per_capture_and_stale_boundary(
    tmp_path: Path, row_factory: type[sqlite3.Row] | None
) -> None:
    path = tmp_path / "mirror.sqlite"
    seen: list[mirror.Publication] = []

    def publish(batch: mirror.Publication) -> bool:
        seen.append(batch)
        return True

    with sqlite3.connect(path) as db:
        db.row_factory = row_factory
        mirror.initialize(db)
        mirror.reconcile(db, "a/r", Claims({}), captured_at=100)
        result = mirror.publish_pending(db, "a/r", now=100, max_age_seconds=10, publish=publish)
        assert result == mirror.PublicationResult("published", 0)
        assert [(p.event_count, p.snapshot.stale) for p in seen] == [(0, False)]

    with sqlite3.connect(path) as db:
        db.row_factory = row_factory
        for now, expected in ((110, "idle"), (111, "published"), (115, "idle")):
            result = mirror.publish_pending(db, "a/r", now=now, max_age_seconds=10, publish=publish)
            assert result.status == expected
        mirror.reconcile(db, "a/r", Claims({}), captured_at=116)
        mirror.reconcile(db, "b/r", Claims({}), captured_at=116)
        for repo in ("a/r", "b/r"):
            result = mirror.publish_pending(db, repo, now=116, max_age_seconds=10, publish=publish)
            assert result == mirror.PublicationResult("published", 0)
        assert [(p.repository, p.snapshot.captured_at, p.snapshot.stale) for p in seen] == [
            ("a/r", 100, False),
            ("a/r", 100, True),
            ("a/r", 116, False),
            ("b/r", 116, False),
        ]


def test_freshness_receipt_only_acknowledges_published_capture() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, "a/r", Claims({}), captured_at=100)
        result = mirror.publish_pending(
            db, "a/r", now=101, max_age_seconds=10, publish=lambda _: False
        )
        assert result == mirror.PublicationResult("retained", 0)

        def refresh_during_publish(batch: mirror.Publication) -> bool:
            assert batch.snapshot.captured_at == 100
            mirror.reconcile(db, "a/r", Claims({}), captured_at=102)
            return True

        mirror.publish_pending(
            db, "a/r", now=101, max_age_seconds=10, publish=refresh_during_publish
        )

        def confirm_new_capture(batch: mirror.Publication) -> bool:
            assert batch.snapshot.captured_at == 102
            assert batch.event_count == 0
            return True

        result = mirror.publish_pending(
            db, "a/r", now=102, max_age_seconds=10, publish=confirm_new_capture
        )
        assert result == mirror.PublicationResult("published", 0)
