from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from rotisserie.factory_console import runtime, version_check
from rotisserie.factory_console.commands import _registry
from rotisserie.factory_console.commands._shared import (
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    help_text,
)
from rotisserie.factory_console.commands.health import _show_rate_limits
from rotisserie.factory_console.commands.parser import add_parser
from rotisserie.factory_console.context import Context, UsageError, find_repository
from rotisserie.factory_console.github import GitHub, GitHubError, GitHubRateLimitError
from rotisserie.factory_console.read_cache import ReadCache, pure_read
from rotisserie.factory_console.tracker import Clock
from rotisserie.factory_console.ui import Console, Prompt


def main(
    arguments: argparse.Namespace,
    *,
    env: dict[str, str] | None = None,
    stdout: TextIO | None = None,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
    clock: Clock | None = None,
    executable: str = "gh",
) -> int:
    values = dict(os.environ) if env is None else env
    json_mode = bool(getattr(arguments, "json", False))
    console = Console(
        stdout or sys.stdout,
        json_mode=json_mode,
        verbose=bool(getattr(arguments, "verbose", False)),
        env=values,
        progress=(stderr or sys.stderr) if getattr(arguments, "progress", False) else None,
    )
    command = arguments.factory_command
    if command is None:
        print(help_text(), file=console.stream)
        return EXIT_OK
    version_check.warn_if_stale(stderr or sys.stderr, env=values)
    data: dict[str, object] = {"command": command}
    started = time.time()
    context: Context | None = None
    try:
        explicit = getattr(arguments, "repo", None) or getattr(arguments, "repository", None)
        repo = find_repository(explicit, values, Path.cwd())
        github = GitHub(repo, executable=executable, env=values)
        max_age = max(0, int(getattr(arguments, "max_age", 0) or 0))
        cache = ReadCache.for_repo(repo, values, max_age=max_age)
        github.use_cache(cache, reads=pure_read(arguments))
        runtime.bind_repository(repo)
        input_stream = stdin or sys.stdin
        interactive = console.interactive and input_stream.isatty() and not json_mode
        context = Context(
            github, console, Prompt(console, input_stream), clock or Clock(), interactive
        )
        data["repository"] = repo
        handler = HANDLERS[command]
        outcome = handler(context, arguments)
        data.update(outcome.data)
        data["result"] = str(outcome.result)
        code = outcome.exit_code
    except KeyboardInterrupt:
        console.finish()
        if context is not None:
            data.update(context.progress)
        data.update(result="interrupted")
        code = EXIT_INTERRUPTED
        _stopped_watching(console, data)
    except UsageError as exc:
        console.finish()
        console.fail(str(exc))
        data.update(result="invalid", error=str(exc))
        code = EXIT_USAGE
    except ValueError as exc:
        console.finish()
        console.fail(str(exc))
        data.update(result="invalid", error=str(exc))
        code = EXIT_USAGE
    except GitHubRateLimitError as exc:
        console.finish()
        console.fail(str(exc))
        if context is not None:
            data.update(_show_rate_limits(context, blocked=exc))
        data.update(result="github_unavailable", error=str(exc))
        code = exc.exit_code
    except GitHubError as exc:
        console.finish()
        console.fail(str(exc) + (f" ({exc.request})" if exc.request else ""))
        data.update(result="github_unavailable", error=str(exc))
        if exc.request:
            data["failed_request"] = exc.request
        code = exc.exit_code
    except runtime.RuntimeUnavailableError as exc:
        console.finish()
        console.fail(str(exc))
        data.update(result="invalid", error=str(exc))
        code = EXIT_USAGE
    data["exit_code"] = code
    if context is not None:
        data["read_at"] = _read_at(context.github, started)
    if json_mode:
        print(json.dumps(data, default=str, sort_keys=True), file=console.stream)
    return code


def _read_at(github: GitHub, started: float) -> str:
    """When the oldest GitHub answer behind this result was fetched."""
    oldest = github.cache.oldest if github.cache is not None else None
    moment = min(started, oldest) if oldest is not None else started
    return datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds")


def _stopped_watching(console: Console, data: dict[str, object]) -> None:
    console.line()
    console.warn("Stopped watching.")
    console.line("  Your request keeps running on GitHub. Nothing was cancelled.")
    run = data.get("scheduler_run_id") or data.get("worker_run_id")
    if run:
        console.line(f"  Resume:  baste watch {run}")
    bridged = data.get("bridge_run")
    if bridged:
        # A claim run may still reserve or release work: look before retrying.
        console.line(f"  Its result: {bridged}")
    target = data.get("target_ref")
    if target:
        console.line(f"  Stop it: baste cancel {target}")


# Derived from each command module's COMMANDS declaration; never hand-listed.
HANDLERS = _registry.handlers()


def run_cli(argv: Sequence[str]) -> int:
    """Standalone entry for tests: parse ``factory ...`` arguments and run."""
    parser = argparse.ArgumentParser(prog="rotisserie")
    sub = parser.add_subparsers(dest="command")
    add_parser(sub)
    return main(parser.parse_args(list(argv)))
