"""Parallel scripts/verify semantics: ordered replay, exit codes, signals.

The real stages are replaced by a stub `uv` on PATH whose per-stage sleep
and exit code come from the environment, so completion order, failure
aggregation, and signal handling can be pinned deterministically without
running the real suite. The stub records its pid per stage so the signal
tests can prove no stage child survives the script.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

VERIFY = Path(__file__).resolve().parents[1] / "scripts" / "verify"
REPO_ROOT = VERIFY.parents[1]

STUB_UV = """#!/bin/sh
case "$*" in
  *"ruff format"*) n=1; d=${SLEEP1:-0}; c=${FAIL1:-0} ;;
  *"ruff check"*) n=2; d=${SLEEP2:-0}; c=${FAIL2:-0} ;;
  *"check_file_size"*) n=3; d=${SLEEP3:-0}; c=${FAIL3:-0} ;;
  *"mypy"*) n=4; d=${SLEEP4:-0}; c=${FAIL4:-0} ;;
  *"pytest"*) n=5; d=${SLEEP5:-0}; c=${FAIL5:-0} ;;
  *) echo "unexpected uv args: $*" >&2; exit 99 ;;
esac
echo $$ > "$STUB_PIDDIR/$n.pid"
echo "S$n-output"
sleep "$d"
exit "$c"
"""


def _environment(tmp_path: Path, extra: dict[str, str]) -> dict[str, str]:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(parents=True, exist_ok=True)
    stub = stub_bin / "uv"
    stub.write_text(STUB_UV)
    stub.chmod(0o755)
    (tmp_path / "pids").mkdir(exist_ok=True)
    (tmp_path / "tmpdir").mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
    env["STUB_PIDDIR"] = str(tmp_path / "pids")
    env["TMPDIR"] = str(tmp_path / "tmpdir")
    env.update(extra)
    return env


def _stage_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("S") and "-output" in line]


def _run_verify(tmp_path: Path, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = _environment(tmp_path, extra)
    result = subprocess.run(
        [str(VERIFY)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    # The EXIT trap removes the scratch dir on the normal path too.
    assert list((tmp_path / "tmpdir").iterdir()) == []
    return result


def _default_signals() -> None:
    """Give the spawned script default INT/TERM dispositions.

    A test runner started in the background (for example pytest as one
    parallel stage of scripts/verify) inherits SIGINT ignored, and a
    shell cannot trap a signal that was ignored on entry. Reset both in
    the child so the test exercises the script's traps, not the runner's
    inherited disposition.
    """
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_verify_signalled(tmp_path: Path, signum: signal.Signals, expected: int) -> None:
    extra = {f"SLEEP{n}": "10" for n in range(1, 6)}
    env = _environment(tmp_path, extra)
    proc = subprocess.Popen(
        [str(VERIFY)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=_default_signals,
    )
    try:
        deadline = time.monotonic() + 15
        recorded: list[Path] = []
        while time.monotonic() < deadline:
            recorded = sorted((tmp_path / "pids").glob("*.pid"))
            if len(recorded) == 5:
                break
            time.sleep(0.05)
        assert len(recorded) == 5, "all five stage stubs must record their pid"
        child_pids = [int(path.read_text()) for path in recorded]
        proc.send_signal(signum)
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    assert proc.returncode == expected
    # No orphans: every stage child the trap terminated is actually dead.
    for pid in child_pids:
        assert not _alive(pid), f"stage child {pid} survived the signal trap"
    # And the temp dir is cleaned up on the signal path too.
    assert list((tmp_path / "tmpdir").iterdir()) == []


def test_ordered_replay_under_staggered_completion(tmp_path: Path) -> None:
    """Outputs replay in stage order even when stages finish out of order."""
    result = _run_verify(
        tmp_path,
        {"SLEEP1": "1.2", "SLEEP2": "0.05", "SLEEP3": "0.6", "SLEEP4": "0.2", "SLEEP5": "0.4"},
    )
    assert result.returncode == 0
    assert _stage_lines(result.stdout) == [f"S{n}-output" for n in range(1, 6)]


def test_first_failing_stage_exit_code_with_later_stages_reported(tmp_path: Path) -> None:
    """Earliest failing stage (in stage order) wins; later stages still run."""
    result = _run_verify(tmp_path, {"FAIL2": "7", "FAIL4": "9"})
    assert result.returncode == 7
    assert _stage_lines(result.stdout) == [f"S{n}-output" for n in range(1, 6)]


def test_sigint_kills_children_cleans_up_and_exits_130(tmp_path: Path) -> None:
    _run_verify_signalled(tmp_path, signal.SIGINT, 128 + signal.SIGINT)


def test_sigterm_kills_children_cleans_up_and_exits_143(tmp_path: Path) -> None:
    _run_verify_signalled(tmp_path, signal.SIGTERM, 128 + signal.SIGTERM)
