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
CLEAN = f"# branch.oid {REVISION}\n# branch.head main\n"
DIRTY = (
    f"# branch.oid {REVISION}\n"
    "# branch.head main\n"
    "1 .M N... 100644 100644 100644 abcdef0 abcdef0 src/rotisserie/baste.py\n"
)
DETACHED = f"# branch.oid {REVISION}\n# branch.head (detached)\n"


@pytest.fixture(autouse=True)
def wheel_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests are deterministic regardless of how the test environment installed the package."""
    monkeypatch.setattr(provenance, "_direct_url_data", lambda: None)


def editable(
    monkeypatch: pytest.MonkeyPatch,
    checkout: Path,
    *,
    status: str,
    answers: dict[str, str | None] | None = None,
) -> install_provenance.Git:
    """Pretend the distribution is editable from ``checkout`` and answer git from ``status``."""
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: checkout)
    merged: dict[str, str | None] = {"status": status, "rev-parse": MAIN, "rev-list": "0\t0"}
    merged.update(answers or {})
    return git_answering(merged)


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


def test_editable_detection_reads_dir_info_from_the_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        provenance,
        "_direct_url_data",
        lambda: {"url": tmp_path.as_uri(), "dir_info": {"editable": True}},
    )
    assert provenance.is_editable() is True
    assert provenance.editable_checkout() == tmp_path
    monkeypatch.setattr(
        provenance,
        "_direct_url_data",
        lambda: {"url": tmp_path.as_uri(), "dir_info": {"editable": False}},
    )
    assert provenance.is_editable() is False
    assert provenance.editable_checkout() is None
    monkeypatch.setattr(provenance, "_direct_url_data", lambda: {"url": tmp_path.as_uri()})
    assert provenance.is_editable() is False
    monkeypatch.setattr(provenance, "_direct_url_data", lambda: None)
    assert provenance.is_editable() is False


def test_live_reads_head_branch_and_dirty_state_in_one_query() -> None:
    calls: list[tuple[str, ...]] = []

    def git(directory: Path, arguments: tuple[str, ...]) -> str:
        calls.append(arguments)
        return DIRTY

    current = provenance.live(Path("/work/rotisserie"), git)
    assert current == provenance.Live(revision=REVISION, branch="main", dirty=True)
    assert calls == [("status", "--porcelain=v2", "--branch", "--untracked-files=no")]


def test_live_marks_a_detached_head_and_ignores_untracked_noise() -> None:
    assert provenance.live(Path("."), lambda directory, arguments: DETACHED) == provenance.Live(
        revision=REVISION, branch="HEAD"
    )


def test_live_is_unknown_when_git_cannot_answer() -> None:
    assert provenance.live(Path("."), lambda directory, arguments: None) is None


def test_version_text_reports_a_clean_editable_checkout_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable(monkeypatch, tmp_path, status=CLEAN)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: CLEAN)
    assert provenance.version_text(NOW) == (
        f"{__version__}\nlive editable install from 1f4a94f on main, clean"
    )


def test_version_text_reports_an_editable_checkout_without_a_build_age(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    non_main = f"# branch.oid {REVISION}\n# branch.head feat/local\n"
    editable(monkeypatch, tmp_path, status=non_main)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: non_main)
    text = provenance.version_text(NOW)
    assert text.endswith("live editable install from 1f4a94f on feat/local, clean")
    assert "ago" not in text


def test_version_text_reports_a_dirty_editable_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable(monkeypatch, tmp_path, status=DIRTY)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: DIRTY)
    assert provenance.version_text(NOW).endswith(
        "live editable install from 1f4a94f on main, dirty"
    )


def test_version_text_marks_a_detached_editable_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable(monkeypatch, tmp_path, status=DETACHED)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: DETACHED)
    assert provenance.version_text(NOW).endswith(
        "live editable install from 1f4a94f on a detached HEAD, clean"
    )


def test_version_text_says_unknown_when_editable_git_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable(monkeypatch, tmp_path, status=CLEAN)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: None)
    text = provenance.version_text(NOW)
    assert f"live editable install from {tmp_path}" in text
    assert "staleness unknown" in text
    assert "ago" not in text


def test_version_text_says_unknown_when_an_editable_checkout_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: None)
    assert provenance.version_text(NOW).endswith(
        "live editable install, but its checkout is unknown (staleness unknown)"
    )


def test_editable_doctor_is_ok_when_the_live_checkout_matches_origin_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None, NOW, git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"rev-parse": MAIN})
    )
    assert finding.status == "ok"
    assert finding.text == (
        "live editable install from 1f4a94f on main, clean; matches origin/main (996fd04)"
    )
    assert finding.hint == ""


def test_editable_doctor_tells_behind_to_pull_not_reinstall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None,
        NOW,
        git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"rev-list": "0\t3"}),
    )
    assert finding.status == "warn"
    assert "origin/main (996fd04) has moved 3 commits past it" in finding.text
    assert finding.hint == f"git -C {tmp_path} pull --ff-only; no reinstall is needed"
    assert "uv tool install" not in finding.hint


def test_editable_doctor_reports_ahead_work_as_unmerged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None,
        NOW,
        git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"rev-list": "2\t0"}),
    )
    assert finding.status == "warn"
    assert "2 commits ahead of origin/main (996fd04)" in finding.text
    assert "unmerged work is what runs" in finding.text
    assert "no reinstall is needed" in finding.hint


def test_editable_doctor_asks_for_a_commit_or_stash_when_dirty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(None, NOW, git=editable(monkeypatch, tmp_path, status=DIRTY))
    assert finding.status == "warn"
    assert "the console runs uncommitted changes" in finding.text
    assert finding.hint == f"commit or stash them in {tmp_path}; no reinstall is needed"


def test_editable_doctor_asks_for_main_on_another_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    status = f"# branch.oid {REVISION}\n# branch.head feat/local\n"
    finding = install_provenance.check(
        None, NOW, git=editable(monkeypatch, tmp_path, status=status)
    )
    assert finding.status == "warn"
    assert "on feat/local, clean" in finding.text
    assert "the checkout is not on main" in finding.text
    assert finding.hint == f"git -C {tmp_path} checkout main"


def test_editable_doctor_states_a_detached_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None, NOW, git=editable(monkeypatch, tmp_path, status=DETACHED)
    )
    assert finding.status == "warn"
    assert "on a detached HEAD, clean" in finding.text
    assert finding.hint == f"git -C {tmp_path} checkout main"


def test_editable_doctor_degrades_to_unknown_when_git_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None,
        NOW,
        git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"status": None}),
    )
    assert finding.status == "ok"
    assert "git could not read it, so staleness is unknown" in finding.text


def test_editable_doctor_degrades_to_unknown_without_a_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: None)
    finding = install_provenance.check(None, NOW)
    assert finding.status == "ok"
    assert "checkout is unknown" in finding.text


def test_editable_doctor_degrades_when_origin_main_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None,
        NOW,
        git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"rev-parse": None}),
    )
    assert finding.status == "ok"
    assert "origin/main is unreadable, so staleness is unknown" in finding.text


def test_editable_doctor_degrades_when_the_distance_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finding = install_provenance.check(
        None,
        NOW,
        git=editable(monkeypatch, tmp_path, status=CLEAN, answers={"rev-list": None}),
    )
    assert finding.status == "ok"
    assert "origin/main is 996fd04, so staleness is unknown" in finding.text


def test_wheel_mode_still_reports_the_recorded_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A wheel's record is frozen, so a pull without a reinstall is still stale."""
    finding = install_provenance.check(
        recorded(source=str(tmp_path)),
        NOW,
        git=git_answering({"rev-parse": MAIN, "rev-list": "0\t3"}),
    )
    assert finding.status == "warn"
    assert "built from 1f4a94f on main, clean, 3h 00m ago" in finding.text
    assert finding.hint == f"update {tmp_path} to origin/main, then reinstall the tool"
    assert "pull --ff-only" not in finding.hint
