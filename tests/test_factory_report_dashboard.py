"""The daily report links the public explorer and states its data age."""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime, timedelta
from typing import cast

from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    fake,  # noqa: F401
    invoke,
)

from rotisserie.factory_console.commands.report import _show_dashboard
from rotisserie.factory_console.github import JSON, GitHub, GitHubError
from rotisserie.factory_console.service import public_dashboard
from rotisserie.factory_console.service.public_dashboard import Dashboard
from rotisserie.factory_console.ui import Console

NOW = datetime(2026, 12, 19, 13, 0, tzinfo=UTC)
REPO = "JoshCLWren/comic-pile"
PATH = "repos/JoshCLWren/JoshCLWren.github.io/contents/factory-health/data.json"


def contents(value: object) -> JSON:
    raw = json.dumps(value).encode()
    return {"content": base64.b64encode(raw).decode()}


def snapshot(published: datetime, observed: object) -> JSON:
    row: dict[str, object] = {"alias": "factory-actions"}
    if observed is not None:
        row["observed_at"] = observed
    return cast(
        JSON,
        {
            "schema_version": 1,
            "published_at": published.isoformat().replace("+00:00", "Z"),
            "installations": [row],
        },
    )


class SnapshotGitHub:
    def __init__(self, payload: JSON | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.paths: list[str] = []

    def api(self, path: str, **_: object) -> JSON:
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return self.payload


def load(github: SnapshotGitHub) -> Dashboard:
    return public_dashboard.load(cast(GitHub, github), REPO, NOW)


def test_explorer_url_uses_the_adopter_owner() -> None:
    assert public_dashboard.pages_url("JoshCLWren/comic-pile") == "https://joshclwren.github.io/"


def test_fresh_snapshot_reports_the_url_age_and_fresh_status() -> None:
    github = SnapshotGitHub(
        contents(snapshot(NOW - timedelta(minutes=20), (NOW - timedelta(minutes=19)).isoformat()))
    )
    found = load(github)
    assert github.paths == [PATH]
    assert (found.url, found.status, found.age_seconds) == (
        "https://joshclwren.github.io/",
        "fresh",
        1200,
    )


def test_stale_snapshot_reports_stale_for_old_missing_or_future_observations() -> None:
    old = NOW - timedelta(hours=2)
    cases: list[tuple[datetime, object]] = [
        (old, old.isoformat()),
        (NOW - timedelta(minutes=20), old.isoformat()),
        (NOW - timedelta(minutes=20), None),
        (NOW - timedelta(minutes=20), (NOW + timedelta(minutes=5)).isoformat()),
    ]
    for published, observed in cases:
        found = load(SnapshotGitHub(contents(snapshot(published, observed))))
        assert found.status == "stale", (published, observed)


def test_missing_or_invalid_snapshot_is_unavailable() -> None:
    cases = [
        SnapshotGitHub(error=GitHubError("not found")),
        SnapshotGitHub({}),
        SnapshotGitHub({"content": "not base64 json"}),
        SnapshotGitHub(contents({"schema_version": 2, "published_at": NOW.isoformat()})),
        SnapshotGitHub(contents({"schema_version": 1})),
    ]
    for github in cases:
        found = load(github)
        assert (found.url, found.status, found.published_at, found.age_seconds) == (
            "https://joshclwren.github.io/",
            "unavailable",
            None,
            None,
        )


def test_report_section_prints_the_link_and_staleness() -> None:
    stream = io.StringIO()
    _show_dashboard(
        Console(stream, env={}),
        Dashboard("https://joshclwren.github.io/", "stale", NOW - timedelta(hours=2), 7200),
    )
    text = stream.getvalue()
    assert "Public dashboard" in text
    assert "https://joshclwren.github.io/" in text
    assert "stale" in text and "2h 00m" in text

    stream = io.StringIO()
    _show_dashboard(
        Console(stream, env={}), Dashboard("https://joshclwren.github.io/", "unavailable")
    )
    assert "published data unavailable" in stream.getvalue()


def test_daily_text_report_reads_explorer_but_json_report_does_not(
    fake: FakeGitHub,  # noqa: F811
) -> None:
    _, text = invoke(["report", "--since", "1h"])
    assert "Public dashboard" in text
    assert any("factory-health/data.json" in " ".join(call) for call in fake.calls)

    fake.calls.clear()
    _, out = invoke(["--json", "report", "--since", "1h"])
    payload = json.loads(out)
    assert payload["command"] == "report"
    assert "public_dashboard" not in payload
    assert not any("factory-health/data.json" in " ".join(call) for call in fake.calls)
