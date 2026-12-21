"""The shared console entry warns when its build is behind the cached remote tip."""

from __future__ import annotations

import argparse
import io
import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from rotisserie import cli
from rotisserie.factory_console import provenance, version_check
from rotisserie.factory_console.commands import entry
from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.tracker import Result

REPO = "acme/widgets"
REVISION = "1f4a94f0" + "0" * 32
MAIN = "996fd049" + "0" * 32
STALE_LINE = (
    "WARNING: baste is stale — built from 1f4a94f, latest is 996fd04. "
    "Run `baste doctor` for update steps; queue data may be outdated."
)


def stub_status(context: Context, arguments: argparse.Namespace) -> Outcome:
    return Outcome(Result.COMPLETED, EXIT_OK, {"status": "ok"})


def run_entry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    revision: str = REVISION,
    tip: str | None = None,
    fetch: Callable[[], str | None] | None = None,
    env: dict[str, str] | None = None,
    json_mode: bool = False,
) -> tuple[int, str, str]:
    monkeypatch.setattr(provenance, "is_editable", lambda: False)
    monkeypatch.setattr(
        provenance,
        "load",
        lambda: provenance.Build(revision=revision, branch="main", source="/work/rotisserie"),
    )

    def default_fetch() -> str | None:
        return tip

    monkeypatch.setattr(version_check, "fetch_tip", fetch or default_fetch)
    monkeypatch.setattr(entry, "HANDLERS", {**entry.HANDLERS, "status": stub_status})
    values = {
        "FACTORY_REPO": REPO,
        "TERM": "xterm",
        "ROTISSERIE_CACHE_DIR": str(tmp_path),
    }
    if env:
        values.update(env)
    argv = ["factory", "--repo", REPO]
    if json_mode:
        argv.append("--json")
    argv.append("status")
    arguments = cli.parser().parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    code = entry.main(
        arguments,
        env=values,
        stdout=out,
        stderr=err,
        stdin=io.StringIO(),
        executable="sh",
    )
    return code, out.getvalue(), err.getvalue()


def test_stale_build_warns_once_on_stderr_and_leaves_json_clean(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, err = run_entry(monkeypatch, tmp_path, revision=REVISION, tip=MAIN, json_mode=True)
    assert code == EXIT_OK
    assert err.splitlines() == [STALE_LINE]
    data = json.loads(out)
    assert data["command"] == "status"
    assert data["result"] == "completed"
    assert data["exit_code"] == EXIT_OK


def test_matching_build_is_silent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, _, err = run_entry(monkeypatch, tmp_path, revision=MAIN, tip=MAIN)
    assert code == EXIT_OK
    assert err == ""


def test_failed_fetch_with_empty_cache_is_silent_and_command_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, err = run_entry(monkeypatch, tmp_path, revision=REVISION, tip=None, json_mode=True)
    assert code == EXIT_OK
    assert err == ""
    assert json.loads(out)["result"] == "completed"
    cached = json.loads((tmp_path / version_check.CACHE_FILE).read_text(encoding="utf-8"))
    assert cached["tip"] is None


def test_opt_out_env_is_silent_even_with_a_cached_stale_tip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / version_check.CACHE_FILE).write_text(
        json.dumps({"tip": MAIN, "checked_at": time.time()}), encoding="utf-8"
    )

    def forbidden() -> str | None:
        raise AssertionError("opt-out must not fetch the remote tip")

    code, _, err = run_entry(
        monkeypatch,
        tmp_path,
        revision=REVISION,
        fetch=forbidden,
        env={"BASTE_NO_VERSION_CHECK": "1"},
    )
    assert code == EXIT_OK
    assert err == ""


def test_remote_tip_cache_avoids_refetching_within_the_ttl(tmp_path: Path) -> None:
    env = {"ROTISSERIE_CACHE_DIR": str(tmp_path)}
    calls: list[int] = []

    def first() -> str:
        calls.append(1)
        return MAIN

    def second() -> str:
        calls.append(2)
        return REVISION

    assert version_check.remote_tip(env, now=1000.0, fetch=first) == MAIN
    within = 1000.0 + version_check.CACHE_TTL
    assert version_check.remote_tip(env, now=within, fetch=second) == MAIN
    assert calls == [1]
    expired = 1000.0 + version_check.CACHE_TTL + 1
    assert version_check.remote_tip(env, now=expired, fetch=second) == REVISION
    assert calls == [1, 2]


def test_a_failed_fetch_is_cached_so_offline_commands_do_not_retry(tmp_path: Path) -> None:
    env = {"ROTISSERIE_CACHE_DIR": str(tmp_path)}
    attempts: list[int] = []

    def offline() -> str | None:
        attempts.append(1)
        return None

    assert version_check.remote_tip(env, now=1000.0, fetch=offline) is None
    within = 1000.0 + version_check.CACHE_TTL
    assert version_check.remote_tip(env, now=within, fetch=offline) is None
    assert attempts == [1]
    expired = 1000.0 + version_check.CACHE_TTL + 1
    assert version_check.remote_tip(env, now=expired, fetch=offline) is None
    assert attempts == [1, 1]


def test_editable_install_reads_the_live_checkout_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: tmp_path)
    calls: list[tuple[str, ...]] = []

    def git(directory: Path, arguments: tuple[str, ...]) -> str:
        calls.append(arguments)
        return f"# branch.oid {REVISION}\n# branch.head main\n"

    assert version_check.installed_revision(git) == REVISION
    assert calls == [("status", "--porcelain=v2", "--branch", "--untracked-files=no")]


def test_editable_install_without_a_checkout_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: None)

    def forbidden(directory: Path, arguments: tuple[str, ...]) -> str:
        raise AssertionError("an unknown checkout must not run git")

    assert version_check.installed_revision(forbidden) is None


def cache_tip(tmp_path: Path, tip: str) -> None:
    (tmp_path / version_check.CACHE_FILE).write_text(
        json.dumps({"tip": tip, "checked_at": time.time()}), encoding="utf-8"
    )


def test_a_cache_older_than_the_install_is_refreshed_not_believed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_tip(tmp_path, MAIN)
    code, _, err = run_entry(monkeypatch, tmp_path, revision=REVISION, tip=REVISION)
    assert code == EXIT_OK
    assert err == ""


def test_a_failed_refresh_for_a_new_install_is_silent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_tip(tmp_path, MAIN)
    _, _, err = run_entry(monkeypatch, tmp_path, revision=REVISION, tip=None)
    assert err == ""


def test_a_build_ahead_of_the_cached_tip_is_not_stale(tmp_path: Path) -> None:
    """The source checkout shows the cached tip is already inside this build."""
    env = {"ROTISSERIE_CACHE_DIR": str(tmp_path)}
    cache_tip(tmp_path, MAIN)
    asked: list[tuple[str, ...]] = []

    def git(directory: Path, arguments: tuple[str, ...]) -> str | None:
        asked.append(arguments)
        return ""

    def forbidden() -> str | None:
        raise AssertionError("a tip the build already contains needs no fetch")

    stream = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(provenance, "is_editable", lambda: False)
        patch.setattr(
            provenance,
            "load",
            lambda: provenance.Build(revision=REVISION, source=str(tmp_path)),
        )
        assert not version_check.warn_if_stale(stream, env=env, fetch=forbidden, git=git)
    assert stream.getvalue() == ""
    assert asked == [("merge-base", "--is-ancestor", MAIN, REVISION)]
