"""The installed console records where it was built; doctor says when that moved on."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    fake,
    invoke,
    why_routes,
)

from rotisserie import __version__
from rotisserie.factory_console import provenance
from rotisserie.factory_console.service import install_provenance

__all__ = ["fake"]

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
REVISION = "1f4a94f0" + "0" * 32
MAIN = "996fd049" + "0" * 32


def recorded(
    *,
    revision: str = REVISION,
    branch: str = "main",
    dirty: bool = False,
    built_at: datetime | None = None,
    source: str = "/work/rotisserie",
    origin: str = "",
) -> provenance.Build:
    return provenance.Build(
        revision=revision,
        branch=branch,
        dirty=dirty,
        built_at=built_at or NOW - timedelta(hours=3),
        source=source,
        origin=origin,
    )


def git_answering(answers: dict[str, str | None]) -> install_provenance.Git:
    def git(directory: Path, arguments: tuple[str, ...]) -> str | None:
        return answers.get(arguments[0])

    return git


def test_describe_prints_short_revision_branch_state_and_age() -> None:
    text = provenance.describe(recorded(), NOW)
    assert text == "built from 1f4a94f on main, clean, 3h 00m ago"


def test_describe_names_a_dirty_build_from_a_detached_head() -> None:
    text = provenance.describe(recorded(branch="HEAD", dirty=True), NOW)
    assert text == "built from 1f4a94f on a detached HEAD, dirty, 3h 00m ago"


def test_describe_says_when_no_build_was_recorded() -> None:
    assert provenance.describe(None, NOW) == ("built from an unrecorded source (staleness unknown)")


def test_describe_never_invents_a_build_time() -> None:
    built_at = provenance.Build(revision=REVISION, branch="main", built_at=None)
    assert provenance.describe(built_at, NOW).endswith("at an unknown time")


def test_parse_ignores_a_malformed_record_and_keeps_a_partial_one() -> None:
    assert provenance.parse("not json") is None
    assert provenance.parse("[]") is None
    partial = provenance.parse('{"revision": "1f4a94f", "dirty": true}')
    assert partial == provenance.Build(revision="1f4a94f", dirty=True, built_at=None)


def test_version_text_prints_the_version_then_the_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "load", recorded)
    assert provenance.version_text(NOW) == (
        f"{__version__}\nbuilt from 1f4a94f on main, clean, 3h 00m ago"
    )


def test_version_text_survives_a_source_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provenance, "load", lambda: None)
    assert provenance.version_text(NOW) == (
        f"{__version__}\nbuilt from an unrecorded source (staleness unknown)"
    )


def test_source_text_falls_back_to_the_remote_then_the_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        provenance.source_text(recorded(source="", origin="git@github.com:josh/rotisserie.git"))
        == "git@github.com:josh/rotisserie.git"
    )
    monkeypatch.setattr(provenance, "_direct_url", lambda: "file:///receipt/checkout")
    assert provenance.source_text(recorded(source="")) == "file:///receipt/checkout"


def test_doctor_warns_about_a_dirty_build() -> None:
    finding = install_provenance.check(recorded(dirty=True), NOW)
    assert finding.status == "warn"
    assert "uncommitted changes at build" in finding.text
    assert "commit or discard them in /work/rotisserie" in finding.hint


def test_doctor_warns_when_origin_main_has_moved_past_the_build(tmp_path: Path) -> None:
    finding = install_provenance.check(
        recorded(source=str(tmp_path)),
        NOW,
        git=git_answering({"rev-parse": MAIN, "rev-list": "0\t3"}),
    )
    assert finding.status == "warn"
    assert "built from 1f4a94f on main, clean, 3h 00m ago" in finding.text
    assert "origin/main (996fd04) has moved 3 commits past it" in finding.text
    assert "merged fixes are missing from this console" in finding.text
    assert finding.hint == f"update {tmp_path} to origin/main, then reinstall the tool"


def test_doctor_warns_when_the_build_has_unmerged_work(tmp_path: Path) -> None:
    finding = install_provenance.check(
        recorded(source=str(tmp_path)),
        NOW,
        git=git_answering({"rev-parse": MAIN, "rev-list": "2\t0"}),
    )
    assert finding.status == "warn"
    assert "2 commits ahead of origin/main (996fd04)" in finding.text
    assert "unmerged work" in finding.text


def test_doctor_reports_a_build_that_matches_origin_main(tmp_path: Path) -> None:
    finding = install_provenance.check(
        recorded(revision=MAIN, source=str(tmp_path)),
        NOW,
        git=git_answering({"rev-parse": MAIN}),
    )
    assert finding.status == "ok"
    assert finding.text.endswith("matches origin/main (996fd04)")


def test_doctor_warns_when_git_cannot_be_asked_but_main_is_known(tmp_path: Path) -> None:
    finding = install_provenance.check(
        recorded(source=str(tmp_path)),
        NOW,
        git=git_answering({"rev-parse": MAIN}),
    )
    assert finding.status == "warn"
    assert "origin/main is 996fd04, so the installed build may be stale" in finding.text


def test_doctor_says_staleness_is_unknown_without_a_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "_direct_url", lambda: "")
    finding = install_provenance.check(recorded(source="/gone/rotisserie"), NOW)
    assert finding.status == "ok"
    assert "installed from /gone/rotisserie, staleness unknown" in finding.text


def test_doctor_says_staleness_is_unknown_without_recorded_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "_direct_url", lambda: "")
    finding = install_provenance.check(None, NOW)
    assert finding.status == "ok"
    assert "no build provenance recorded" in finding.text
    assert "staleness is unknown" in finding.text


def test_doctor_says_staleness_is_unknown_without_origin_main(tmp_path: Path) -> None:
    finding = install_provenance.check(recorded(source=str(tmp_path)), NOW, git=git_answering({}))
    assert finding.status == "ok"
    assert f"installed from {tmp_path}, but its origin/main is unreadable" in finding.text


def test_the_build_hook_stays_parseable_by_the_build_backend() -> None:
    """Hatchling's isolated build runs a 3.13 interpreter, so build-time files avoid 3.14 syntax."""
    root = Path(__file__).resolve().parents[1]
    for path in ("hatch_build.py", "factory/native/build_extension.py"):
        ast.parse((root / path).read_text(encoding="utf-8"), filename=path, feature_version=(3, 13))


def test_doctor_shows_the_installed_console_provenance(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The doctor row is rendered from the record, not recomputed from git."""
    fake.routes["factory-status-pages.yml/runs"] = {
        "workflow_runs": [{"id": 77, "status": "completed", "conclusion": "success"}]
    }
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [{"id": 1, "created_at": "2026-11-21T22:59:00Z"}]
    }
    why_routes(fake, [])
    main = "996fd049" + "0" * 32
    monkeypatch.setattr(
        provenance,
        "load",
        lambda: provenance.Build(
            revision=main,
            branch="main",
            built_at=START - timedelta(hours=3),
            source=str(tmp_path),
        ),
    )
    monkeypatch.setattr(install_provenance, "run_git", lambda directory, arguments: main)
    code, out = invoke(["doctor"])
    assert (
        "install provenance: built from 996fd04 on main, clean, 3h 00m ago; "
        "matches origin/main (996fd04)" in out
    )
    assert code in (0, 4)
