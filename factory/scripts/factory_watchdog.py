"""Out-of-band watchdog for a factory adopter.

The scheduled factory starts work only through GitHub Actions triggers. When
that control plane degrades (``workflow_dispatch`` returns HTTP 5xx, cron ticks
stall, reusable workflows fail to start), every factory session stops and the
successor chain dies with it.

This watchdog runs from a workstation systemd timer instead of GitHub Actions:

1. It reads the factory heartbeat from the Actions API.
2. If a factory run is in flight, or one succeeded inside the staleness window,
   it exits without doing anything.
3. Otherwise it retries ``gh workflow run fixed-model-factory-dispatch.yml`` with
   exponential backoff for a bounded budget.
4. If dispatch stays unavailable and ``--local-lane`` is set, it starts exactly
   one bounded local OpenCode session that follows
   ``docs/factory-local-lane.md``.

A ``flock`` guard makes overlapping timer runs harmless. Run it from the
adopter checkout (``--workdir``) so the local lane works on the right repo.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from factory_bridge_status import (  # noqa: E402
    TICK_STALE_SECONDS,
    load_bridge_status,
    render_bridge_report,
    summarize_bridges,
)
from factory_local_health import (  # noqa: E402
    LOCAL_ALWAYS_ACTIVE,
    LOCAL_HEALTH_UNITS,
    LOCAL_ONESHOT_UNITS,
    local_service_problems,
    schema_problems,
)

FACTORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROMPT = FACTORY_ROOT / "docs" / "factory-local-lane.md"
DISPATCH_WORKFLOW = "fixed-model-factory-dispatch.yml"
FACTORY_WORKFLOW_NAMES = frozenset(
    {
        "Fixed Model Factory Dispatcher",
        "Fixed Model Factory Entry",
        "Factory Status Pages",
        "Factory Ready Merge Drain",
    }
)
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
RETRY_DELAYS = (15, 30, 60, 120, 240, 300)
REMOTE_PATTERN = re.compile(r"[:/](?P<owner>[^/:]+)/(?P<repo>[^/]+?)(?:\.git)?$")


class DispatchError(RuntimeError):
    """A workflow dispatch attempt failed."""


@dataclass(frozen=True)
class Heartbeat:
    """Factory heartbeat classification and the newest successful run age."""

    state: str
    age_seconds: float | None
    last_run: str | None


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_remote(remote: str) -> str | None:
    """Return ``owner/repo`` from a git remote URL."""
    match = REMOTE_PATTERN.search(remote.strip())
    if match is None:
        return None
    return f"{match.group('owner')}/{match.group('repo')}"


def detect_repo(
    workdir: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    """Derive the GitHub slug from the adopter checkout's origin remote."""
    result = runner(
        ["git", "-C", str(workdir), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    return parse_remote(result.stdout)


def heartbeat(
    runs: Sequence[dict[str, object]], now: datetime, stale_seconds: float
) -> Heartbeat:
    """Classify the factory heartbeat from Actions run records."""
    ages: list[tuple[float, str]] = []
    for run in runs:
        name = str(run.get("name") or "")
        if name not in FACTORY_WORKFLOW_NAMES:
            continue
        status = str(run.get("status") or "")
        if status in ACTIVE_STATUSES:
            return Heartbeat("active", None, name)
        if status != "completed" or run.get("conclusion") != "success":
            continue
        stamp = run.get("updated_at") or run.get("created_at")
        if not isinstance(stamp, str):
            continue
        age = (now - _parse_timestamp(stamp)).total_seconds()
        ages.append((age, name))
    if not ages:
        return Heartbeat("missing", None, None)
    age, name = min(ages)
    return Heartbeat("healthy" if age <= stale_seconds else "stale", age, name)


def fetch_runs(
    repo: str,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[dict[str, object]]:
    """Return recent Actions runs for the repository."""
    result = runner(
        ["gh", "api", f"repos/{repo}/actions/runs?per_page=50"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise DispatchError(detail or f"gh api exited {result.returncode}")
    payload = json.loads(result.stdout or "{}")
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise DispatchError("unexpected Actions runs payload")
    return [run for run in runs if isinstance(run, dict)]


def dispatch_roster(
    repo: str,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    """Ask GitHub to start a roster dispatch pass."""
    result = runner(
        [
            "gh",
            "workflow",
            "run",
            DISPATCH_WORKFLOW,
            "--repo",
            repo,
            "--ref",
            "main",
            "-f",
            "mode=roster",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise DispatchError(detail or f"gh workflow run exited {result.returncode}")


def retry_dispatch(
    repo: str,
    budget_seconds: float,
    *,
    dispatch: Callable[[str], None] = dispatch_roster,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
) -> int:
    """Retry the roster dispatch until it succeeds or the budget is spent."""
    started = clock()
    attempt = 1
    while True:
        try:
            dispatch(repo)
            return attempt
        except DispatchError as exc:
            elapsed = clock() - started
            delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
            if elapsed + delay > budget_seconds:
                raise
            log(f"dispatch attempt {attempt} failed: {exc}")
            log(f"retrying in {delay}s")
            sleep(delay)
            attempt += 1


def dispatch_effective(
    repo: str,
    since: datetime,
    *,
    fetch: Callable[[str], list[dict[str, object]]] = fetch_runs,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    timeout_seconds: float = 90.0,
    interval_seconds: float = 10.0,
) -> bool:
    """Return True when the dispatch produced a run that did not startup-fail."""
    deadline = clock() + timeout_seconds
    while True:
        for run in fetch(repo):
            if run.get("name") != "Fixed Model Factory Dispatcher":
                continue
            created = run.get("created_at")
            if not isinstance(created, str):
                continue
            if _parse_timestamp(created) < since - timedelta(minutes=1):
                continue
            if run.get("conclusion") == "startup_failure":
                return False
            return True
        if clock() >= deadline:
            return False
        sleep(interval_seconds)


def launch_local_lane(
    workdir: Path,
    prompt_path: Path,
    model: str,
    timeout_seconds: float,
    *,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    now: Callable[[], float] = time.time,
) -> int:
    """Start one bounded local OpenCode factory session."""
    if not prompt_path.is_file():
        raise DispatchError(f"local lane prompt is missing: {prompt_path}")
    prompt = prompt_path.read_text(encoding="utf-8")
    command = [
        "opencode",
        "run",
        "--auto",
        "--archived",
        "--model",
        model,
        "--worktree",
        f"factory-watchdog-{int(now())}",
        "--title",
        "Factory watchdog local lane",
        prompt,
    ]
    if dry_run:
        print("dry run: would start local lane:")
        print(" ".join(command[:8]))
        return 0
    result = runner(
        command,
        cwd=str(workdir),
        timeout=timeout_seconds,
        text=True,
    )
    return result.returncode


def paused_reason(repo: str) -> str | None:
    """Why the owner paused the factory, or None when it is not paused."""
    sys.path.insert(0, str(FACTORY_ROOT / ".github" / "scripts"))
    import factory_libsql
    import factory_turso_cursors

    if not factory_libsql.configured():
        print("factory store is not configured; cannot tell whether the factory is paused")
        return None
    found = factory_turso_cursors.paused(repo)
    return None if found is None else str(found.get("reason") or "no reason given")


def acquire_lock(path: Path) -> IO[str] | None:
    """Take an exclusive non-blocking lock, or return None when already held."""
    handle = path.open("w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def default_lock_file() -> Path:
    """Return the default per-user lock path."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime else Path("/tmp")
    return base / "rotisserie-factory-watchdog.lock"


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=os.environ.get("FACTORY_REPO"),
        help="owner/repo; defaults to the workdir's origin remote",
    )
    parser.add_argument("--stale-minutes", type=float, default=35.0)
    parser.add_argument("--retry-seconds", type=float, default=300.0)
    parser.add_argument("--local-lane", action="store_true")
    parser.add_argument(
        "--local-model",
        default=os.environ.get("OPENCODE_MODEL", "opencode-go/deepseek-v4.1-flash"),
    )
    parser.add_argument("--local-timeout-seconds", type=float, default=3600.0)
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--prompt", type=Path, default=DEFAULT_PROMPT)
    parser.add_argument("--lock-file", type=Path, default=default_lock_file())
    parser.add_argument("--bridge-status", help="Path to bridge status snapshot JSON")
    parser.add_argument("--deployed-source", help="Path to deployed bridge source on disk")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--local-health", action="store_true",
        help="check local systemd factory units and store schema before the GitHub heartbeat",
    )
    return parser


def _print_bridge_status(args: argparse.Namespace) -> None:
    """Print passive bridge telemetry every watchdog round."""
    source = getattr(args, "bridge_status", None)
    if not source:
        return
    deployed = getattr(args, "deployed_source", None)
    try:
        snapshot = load_bridge_status(source)
    except OSError:
        print(render_bridge_report([], missing_snapshot=True, stale_after_seconds=TICK_STALE_SECONDS))
        print()
        return
    summaries = summarize_bridges(
        snapshot, now=datetime.now(UTC), deployed_source=deployed, stale_after_seconds=TICK_STALE_SECONDS
    )
    print(render_bridge_report(summaries, stale_after_seconds=TICK_STALE_SECONDS))
    print()


def main(argv: Sequence[str] | None = None) -> int:
    """Run one watchdog pass."""
    args = build_parser().parse_args(argv)
    repo = args.repo or detect_repo(args.workdir)
    if not repo:
        print(f"cannot determine the repository for {args.workdir}; pass --repo")
        return 2
    lock = acquire_lock(args.lock_file)
    if lock is None:
        print("watchdog already running; skipping")
        return 0
    try:
        _print_bridge_status(args)
        if args.local_health:
            problems = [*local_service_problems(), *schema_problems()]
            if problems:
                for problem in problems:
                    print(f"LOCAL_UNHEALTHY: {problem}")
                return 3
            print("local factory services healthy")
        reason = paused_reason(repo)
        if reason is not None:
            print(f"factory paused: {reason}; nothing to start")
            return 0
        try:
            runs = fetch_runs(repo)
        except DispatchError as exc:
            print(f"cannot read factory heartbeat: {exc}")
            return 2
        place = heartbeat(runs, datetime.now(UTC), args.stale_minutes * 60.0)
        if place.state == "active":
            print(f"factory healthy: {place.last_run} is in flight")
            return 0
        if place.state == "healthy":
            assert place.age_seconds is not None
            print(
                f"factory healthy: {place.last_run} succeeded "
                f"{place.age_seconds / 60.0:.1f} min ago"
            )
            return 0
        detail = "no successful factory run found"
        if place.age_seconds is not None:
            detail = (
                f"newest factory success {place.last_run} is "
                f"{place.age_seconds / 60.0:.1f} min old"
            )
        print(f"factory stalled: {detail}")
        if args.dry_run:
            print("dry run: would retry the roster dispatch")
            return 0
        since = datetime.now(UTC)
        try:
            attempt = retry_dispatch(repo, args.retry_seconds)
            if dispatch_effective(repo, since):
                print(f"dispatch recovered on attempt {attempt}")
                return 0
            print("dispatch was accepted but the run did not start")
        except DispatchError as exc:
            print(f"dispatch failed after retries: {exc}")
        if not args.local_lane:
            return 3
        print("starting bounded local lane")
        return launch_local_lane(
            args.workdir,
            args.prompt,
            args.local_model,
            args.local_timeout_seconds,
            dry_run=args.dry_run,
        )
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
