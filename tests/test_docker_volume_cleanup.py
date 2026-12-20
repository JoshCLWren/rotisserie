"""Volume lifecycle for scripts/test-in-docker and scripts/prune-test-volumes."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRUNE = ROOT / "scripts" / "prune-test-volumes"
RUNNER = ROOT / "scripts" / "test-in-docker"
NOW = 2_000_000_000
ANON_A = "a" * 64
ANON_B = "b" * 64
CACHE = "rotisserie-test-cache-1000"

FAKE_DOCKER = """\
#!/usr/bin/env python3
import json
import os
import sys

state_path = os.environ["FAKE_DOCKER_STATE"]
log_path = os.environ["FAKE_DOCKER_LOG"]
with open(state_path) as fh:
    state = json.load(fh)
args = sys.argv[1:]


def save():
    with open(state_path, "w") as fh:
        json.dump(state, fh)


def log(line):
    with open(log_path, "a") as fh:
        fh.write(line + "\\n")


if args[:1] == ["info"]:
    sys.exit(0 if state.get("daemon", True) else 1)
if args[:1] == ["build"]:
    sys.exit(0)
if args[:1] == ["run"]:
    main_run = "bash" in args and any(a.endswith("ci-in-container.sh") for a in args)
    if main_run and state.get("create_on_run"):
        new = state["create_on_run"]
        state.setdefault("volumes", []).append(new)
        state.setdefault("created", {})[new] = state.get("run_created_at", "")
        save()
        sys.exit(int(state.get("run_status", 0)))
    sys.exit(0)
if args[:2] == ["volume", "ls"]:
    for name in state.get("volumes", []):
        print(name)
    sys.exit(0)
if args[:2] == ["volume", "inspect"]:
    created = state.get("created", {})
    if args[-1] not in created:
        sys.exit(1)
    print(created[args[-1]])
    sys.exit(0)
if args[:2] == ["volume", "rm"]:
    name = args[-1]
    log("rm:" + name)
    if name in state.get("rm_fails", []):
        sys.exit(1)
    state["volumes"] = [v for v in state.get("volumes", []) if v != name]
    save()
    sys.exit(0)
if args[:1] == ["ps"]:
    for arg in args:
        if arg.startswith("volume="):
            for ref in state.get("refs", {}).get(arg.split("=", 1)[1], []):
                print(ref)
    sys.exit(0)
sys.exit(0)
"""


def _stamp(epoch: int) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).isoformat()


def _install_fake_docker(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)
    return bin_dir


def _run(
    tmp_path: Path, args: list[str], state: Mapping[str, object]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = _install_fake_docker(tmp_path)
    state_path = tmp_path / "state.json"
    log_path = tmp_path / "docker.log"
    state_path.write_text(json.dumps(state))
    log_path.write_text("")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["FAKE_DOCKER_STATE"] = str(state_path)
    env["FAKE_DOCKER_LOG"] = str(log_path)
    env["PRUNE_NOW_EPOCH"] = str(NOW)
    result = subprocess.run(
        [str(PRUNE), *args], cwd=ROOT, env=env, text=True, capture_output=True, check=False
    )
    removed = [
        line.split(":", 1)[1]
        for line in log_path.read_text().splitlines()
        if line.startswith("rm:")
    ]
    return result, removed


def _run_runner(
    tmp_path: Path, state: Mapping[str, object], args: tuple[str, ...] = ("root", "true")
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = _install_fake_docker(tmp_path)
    state_path = tmp_path / "state.json"
    log_path = tmp_path / "docker.log"
    state_path.write_text(json.dumps(state))
    log_path.write_text("")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["FAKE_DOCKER_STATE"] = str(state_path)
    env["FAKE_DOCKER_LOG"] = str(log_path)
    env["TMPDIR"] = str(tmp_path)
    env["PRUNE_NOW_EPOCH"] = str(NOW)
    result = subprocess.run(
        [str(RUNNER), *args], cwd=ROOT, env=env, text=True, capture_output=True, check=False
    )
    removed = [
        line.split(":", 1)[1]
        for line in log_path.read_text().splitlines()
        if line.startswith("rm:")
    ]
    return result, removed


# The 24-hour cleanup-hook rule ------------------------------------------------


def test_anonymous_unreferenced_volume_older_than_24h_is_removed(tmp_path: Path) -> None:
    state = {"volumes": [ANON_A], "created": {ANON_A: _stamp(NOW - 25 * 3600)}}
    result, removed = _run(tmp_path, ["--apply"], state)
    assert result.returncode == 0
    assert removed == [ANON_A]


def test_volume_exactly_24h_old_is_kept(tmp_path: Path) -> None:
    exactly = _stamp(NOW - 24 * 3600)
    state = {"volumes": [ANON_A], "created": {ANON_A: exactly}}
    result, removed = _run(tmp_path, ["--apply"], state)
    assert result.returncode == 0
    assert removed == []


def test_volume_younger_than_24h_is_kept(tmp_path: Path) -> None:
    state = {"volumes": [ANON_A], "created": {ANON_A: _stamp(NOW - 3600)}}
    _, removed = _run(tmp_path, ["--apply"], state)
    assert removed == []


def test_referenced_anonymous_volume_is_kept(tmp_path: Path) -> None:
    state = {
        "volumes": [ANON_A],
        "created": {ANON_A: _stamp(NOW - 25 * 3600)},
        "refs": {ANON_A: ["container-id"]},
    }
    _, removed = _run(tmp_path, ["--apply"], state)
    assert removed == []


def test_named_volume_is_kept_even_when_old_and_unreferenced(tmp_path: Path) -> None:
    state = {"volumes": [CACHE], "created": {CACHE: _stamp(NOW - 25 * 3600)}}
    _, removed = _run(tmp_path, ["--apply"], state)
    assert removed == []


def test_runner_pattern_prunes_scratch_but_keep_pattern_protects_cache(tmp_path: Path) -> None:
    scratch = "rotisserie-test-scratch-1000"
    state = {
        "volumes": [CACHE, scratch],
        "created": {CACHE: _stamp(NOW - 25 * 3600), scratch: _stamp(NOW - 25 * 3600)},
    }
    _, removed = _run(
        tmp_path,
        ["--apply", "--pattern", "^rotisserie-test-", "--keep-pattern", "^rotisserie-test-cache-"],
        state,
    )
    assert removed == [scratch]


def test_unknown_creation_time_is_kept(tmp_path: Path) -> None:
    _, removed = _run(tmp_path, ["--apply"], {"volumes": [ANON_A], "created": {}})
    assert removed == []


def test_dry_run_reports_but_removes_nothing(tmp_path: Path) -> None:
    state = {"volumes": [ANON_A], "created": {ANON_A: _stamp(NOW - 25 * 3600)}}
    result, removed = _run(tmp_path, [], state)
    assert "would remove" in result.stdout
    assert removed == []


def test_daemon_unavailable_is_a_no_op(tmp_path: Path) -> None:
    result, removed = _run(tmp_path, ["--apply"], {"daemon": False})
    assert result.returncode == 0
    assert removed == []


def test_remove_failure_is_reported(tmp_path: Path) -> None:
    state = {
        "volumes": [ANON_A],
        "created": {ANON_A: _stamp(NOW - 25 * 3600)},
        "rm_fails": [ANON_A],
    }
    result, _ = _run(tmp_path, ["--apply"], state)
    assert result.returncode == 0
    assert "remove failed" in result.stderr


# Per-run ownership ------------------------------------------------------------


def test_owned_snapshot_removes_only_volumes_created_by_the_run(tmp_path: Path) -> None:
    snapshot = tmp_path / "before.txt"
    snapshot.write_text(ANON_A + "\n")
    state = {
        "volumes": [ANON_A, ANON_B],
        "created": {ANON_A: _stamp(NOW - 25 * 3600), ANON_B: _stamp(NOW - 25 * 3600)},
    }
    args = ["--apply", "--owned-since", str(snapshot), "--age-hours", "0"]
    _, removed = _run(tmp_path, args, state)
    assert removed == [ANON_B]


def test_missing_owned_snapshot_keeps_everything(tmp_path: Path) -> None:
    state = {"volumes": [ANON_B], "created": {ANON_B: _stamp(NOW)}}
    _, removed = _run(
        tmp_path, ["--apply", "--owned-since", str(tmp_path / "absent"), "--age-hours", "0"], state
    )
    assert removed == []


# The runner's exit path -------------------------------------------------------


def test_runner_prunes_its_new_volume_and_keeps_preexisting_ones(tmp_path: Path) -> None:
    state = {
        "volumes": [ANON_A, CACHE],
        "created": {ANON_A: _stamp(NOW), CACHE: _stamp(NOW)},
        "create_on_run": ANON_B,
        "run_created_at": _stamp(NOW),
    }
    result, removed = _run_runner(tmp_path, state)
    assert result.returncode == 0
    assert removed == [ANON_B]


def test_runner_prunes_after_a_failed_run(tmp_path: Path) -> None:
    state = {"volumes": [], "created": {}, "create_on_run": ANON_B, "run_status": 3}
    result, removed = _run_runner(tmp_path, state)
    assert result.returncode == 3
    assert removed == [ANON_B]


def test_runner_keeps_named_cache_volumes_and_uses_an_exit_trap() -> None:
    text = RUNNER.read_text()
    assert "--volume rotisserie-test-cache-$uid:/home/runner/.cache" in text
    assert "--volume rotisserie-test-venvs-$uid:/home/runner/venvs" in text
    assert "trap cleanup 0" in text
    assert "exec docker run" not in text
