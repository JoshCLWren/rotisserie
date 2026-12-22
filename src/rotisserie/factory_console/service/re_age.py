"""``baste re-age``: the shared re-age core over the console's GitHub client."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from types import ModuleType
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import sync


def core() -> ModuleType:
    """The shared implementation (``factory_re_age``)."""
    return runtime.module("factory_re_age")


def stale(repository: str) -> list[int]:
    """The oldest pull requests past the adaptive age limit; the same check the dispatcher runs."""
    controller = runtime.runtime_directory() / "factory-work-controller.py"
    done = subprocess.run(
        [sys.executable, str(controller), "stale", "--dry-run"],
        env={**os.environ, "GITHUB_REPOSITORY": repository},
        text=True,
        capture_output=True,
        check=False,
    )
    if done.returncode:
        raise RuntimeError((done.stderr.strip() or "the age check failed").splitlines()[-1])
    return list(core().stale_numbers(json.loads(done.stdout)))


def run(
    github: GitHub,
    numbers: Sequence[int],
    *,
    holder: str,
    dry_run: bool,
    lease_store: object | None = None,
) -> list[Any]:
    """Re-age each PR in order; ``RuntimeError`` when claims cannot be checked."""
    module = core()
    shared = sync.core()
    if lease_store is None:
        ledger, problem = sync.load_ledger()
        if ledger is None:
            raise RuntimeError(problem)
        lease_store = shared.StoreLeases(github.repo, holder, ledger)

    def api(path: str, method: str = "GET", body: object | None = None) -> Any:
        args = ["api", "--method", method, path]
        try:
            if body is None:
                output = github.gh(*args)
            else:
                output = github.gh(*args, "--input", "-", stdin=json.dumps(body))
        except GitHubError as exc:
            raise shared.HubError(str(exc)) from exc
        return json.loads(output) if output.strip() else None

    ager = module.ReAger(api, lease_store, github.repo)
    return [ager.run(number, dry_run=dry_run) for number in numbers]
