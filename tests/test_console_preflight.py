"""``baste doctor --preflight``: can an agent trust this console before its first read?"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    fake,
    invoke,
    why_routes,
)

from rotisserie.factory_console import provenance
from rotisserie.factory_console.github import GitHubAuthError
from rotisserie.factory_console.service import install_provenance, preflight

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
GITHUB = SimpleNamespace(repo="owner/name")


def git_answering(answers: dict[str, str | None]) -> install_provenance.Git:
    def git(directory: Path, arguments: tuple[str, ...]) -> str | None:
        return answers.get(arguments[0])

    return git


def wheel_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, revision: str = MAIN) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: False)
    monkeypatch.setattr(
        provenance,
        "load",
        lambda: provenance.Build(
            revision=revision,
            branch="main",
            built_at=NOW - timedelta(hours=3),
            source=str(tmp_path),
        ),
    )


def editable_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: tmp_path)
    monkeypatch.setattr(provenance, "load", lambda: None)


def run(
    git: install_provenance.Git,
    *,
    credential: preflight.Credential | None = None,
    store: preflight.Store | None = None,
) -> preflight.Report:
    return preflight.run(
        GITHUB,  # type: ignore[arg-type]
        now=NOW,
        git=git,
        credential=credential or (lambda github: "operator"),
        store=store or (lambda github: None),
    )


def test_preflight_passes_on_a_fresh_clean_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path)
    report = run(git_answering({"rev-parse": MAIN, "rev-list": "0\t0"}))
    assert report.trusted is True
    assert [item.status for item in report.findings] == ["ok", "ok", "warn"]
    assert report.findings[0].text.endswith("matches origin/main (996fd04)")
    assert report.findings[1].text == "logged in as operator"
    assert "not configured here" in report.findings[2].text


def test_preflight_fails_a_stale_wheel_and_says_reinstall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path, revision=REVISION)
    report = run(git_answering({"rev-parse": MAIN, "rev-list": "0\t2"}))
    assert report.trusted is False
    assert report.findings[0].status == "fail"
    assert "2 commits past it" in report.findings[0].text
    step = preflight.next_step(report)
    assert "reinstall" in step
    assert "pull --ff-only" not in step


def test_preflight_fails_a_dirty_editable_checkout_and_says_commit_or_stash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable_mode(monkeypatch, tmp_path)
    report = run(git_answering({"status": DIRTY, "rev-parse": MAIN}))
    assert report.trusted is False
    assert "runs uncommitted changes" in report.findings[0].text
    assert preflight.next_step(report) == (
        f"commit or stash them in {tmp_path}; no reinstall is needed"
    )


def test_preflight_fails_a_behind_editable_checkout_and_says_pull(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    editable_mode(monkeypatch, tmp_path)
    report = run(git_answering({"status": CLEAN, "rev-parse": MAIN, "rev-list": "0\t3"}))
    assert report.trusted is False
    assert preflight.next_step(report) == (
        f"git -C {tmp_path} pull --ff-only; no reinstall is needed"
    )


def test_preflight_fails_unknown_provenance_with_a_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path, revision=REVISION)
    report = run(git_answering({"rev-parse": None}))
    assert report.trusted is False
    assert report.findings[0].status == "fail"
    assert "staleness is unknown" in report.findings[0].text
    assert preflight.next_step(report) == f"git -C {tmp_path} fetch origin"


def test_preflight_fails_a_broken_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path)

    def broken(github: object) -> str:
        raise GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")

    report = run(
        git_answering({"rev-parse": MAIN, "rev-list": "0\t0"}),
        credential=broken,
    )
    assert report.trusted is False
    assert report.findings[1].status == "fail"
    assert preflight.next_step(report) == "gh auth login"


def test_preflight_fails_a_configured_store_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path)

    def refused(github: object) -> str:
        raise RuntimeError("connection refused")

    report = run(
        git_answering({"rev-parse": MAIN, "rev-list": "0\t0"}),
        store=refused,
    )
    assert report.trusted is False
    assert report.findings[2].status == "fail"
    assert "configured but not answerable" in report.findings[2].text
    assert preflight.next_step(report) == "baste schema --via github"


def test_preflight_does_not_fail_when_the_store_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel_mode(monkeypatch, tmp_path)
    report = run(
        git_answering({"rev-parse": MAIN, "rev-list": "0\t0"}),
        store=lambda github: None,
    )
    assert report.findings[2].status == "warn"
    assert report.trusted is True


def _trusted_local_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wheel_mode(monkeypatch, tmp_path)
    monkeypatch.setattr(install_provenance, "run_git", lambda directory, arguments: MAIN)
    monkeypatch.setattr(preflight, "probe_store", lambda github: None)


def test_preflight_cli_prints_one_line_per_check_and_one_cheap_call(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake.routes["user"] = {"login": "operator"}
    _trusted_local_install(monkeypatch, tmp_path)
    code, out = invoke(["doctor", "--preflight"])
    assert code == 0
    assert "install provenance: built from 996fd04 on main, clean" in out
    assert "GitHub credential: logged in as operator" in out
    assert "factory store: not configured here" in out
    api_calls = [call for call in fake.calls if call[0] == "api"]
    assert len(api_calls) == 1 and api_calls[0][:2] == ["api", "user"]
    assert not any("actions/workflows" in " ".join(call) for call in fake.calls)


def test_preflight_cli_exits_nonzero_with_one_next_step(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _trusted_local_install(monkeypatch, tmp_path)

    def broken(github: object) -> str:
        raise GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")

    monkeypatch.setattr(preflight, "probe_credential", broken)
    code, out = invoke(["doctor", "--preflight"])
    assert code != 0
    assert "GitHub credential: GitHub CLI is not logged in" in out
    assert "Next: gh auth login" in out


def test_full_doctor_is_unchanged_without_the_flag(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake.routes["factory-status-pages.yml/runs"] = {
        "workflow_runs": [{"id": 77, "status": "completed", "conclusion": "success"}]
    }
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [{"id": 1, "created_at": "2026-11-21T22:59:00Z"}]
    }
    why_routes(fake, [])
    _trusted_local_install(monkeypatch, tmp_path)
    code, out = invoke(["doctor"])
    assert code in (0, 4)
    assert "Console preflight" not in out
    assert "Factory health" in out
