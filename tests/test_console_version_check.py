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
    code, out, err = run_entry(
        monkeypatch, tmp_path, revision=REVISION, tip=MAIN, json_mode=True
    )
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
    code, out, err = run_entry(
        monkeypatch, tmp_path, revision=REVISION, tip=None, json_mode=True
    )
    assert code == EXIT_OK
    assert err == ""
    assert json.loads(out)["result"] == "completed"
    assert not (tmp_path / version_check.CACHE_FILE).exists()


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
