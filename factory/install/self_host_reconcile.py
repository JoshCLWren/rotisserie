#!/usr/bin/env python3
"""Owner-invoked pinned-runtime reconciliation prerequisite, not a merge runner.

The operator must independently select and verify the runtime and recovery
pins before importing this code. The default is a diagnostic plan; execution
requires an explicitly approved self-host operating boundary. No installer,
workflow, service, schedule or permission is enabled by this command.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "factory/.github/scripts"
SHA = re.compile(r"[0-9a-f]{40}")


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        check=False, text=True, capture_output=True, timeout=30,
    )
    if proc.returncode:
        raise ValueError("pinned runtime checkout or recovery revision cannot be verified")
    return proc.stdout.strip()


def verify_checkout(root: Path, runtime: str, recovery: str) -> None:
    """Reject branch names, dirty source and unavailable or unrelated recovery."""
    if not SHA.fullmatch(runtime) or not SHA.fullmatch(recovery) or runtime == recovery:
        raise ValueError("distinct full immutable runtime and recovery SHAs required")
    if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise ValueError("unexpected runtime checkout root")
    if _git(root, "rev-parse", "HEAD") != runtime:
        raise ValueError("loaded checkout differs from verified runtime pin")
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("runtime checkout contains tracked changes or untracked files")
    if _git(root, "rev-parse", "--verify", f"{recovery}^{{commit}}") != recovery:
        raise ValueError("recovery revision unavailable")
    _git(root, "merge-base", "--is-ancestor", recovery, runtime)


def preflight(
    *, root: Path, repo: str, runtime: str, recovery: str,
    configured_repo: str, health: Any, checkout: Any = verify_checkout,
) -> dict[str, object]:
    """Validate the externally selected pins against exact green product CI."""
    if repo != configured_repo:
        raise ValueError("requested repository differs from trusted adopter configuration")
    checkout(root, runtime, recovery)
    if health.main_sha(repo) != runtime:
        raise ValueError("pinned runtime is not current main")
    for pin in (runtime, recovery):
        result = health.evaluate(repo, pin, workflows=("ci.yml",))
        if result.get("state") != "green" or result.get("sha") != pin:
            raise ValueError("pinned runtime or recovery CI is not verified green")
    return {
        "repository": repo,
        "runtime": runtime,
        "recovery_runtime": recovery,
        "ready_drain": f"{repo}/.github/workflows/factory-ready-merge-drain.yml@{runtime}",
        "merge_requested": False,
    }


def load_controller() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "self_host_review_controller", SCRIPTS / "factory-review-controller.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("pinned canonical reconciliation controller unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*, root: Path, repo: str, runtime: str, recovery: str, configured_repo: str,
        health: Any, pr: int, head: str, execute: bool,
        checkout: Any = verify_checkout, controller: Any = load_controller) -> dict[str, object]:
    """Verify pins, then use only canonical reconciliation; never merge a PR."""
    if type(pr) is not int or pr <= 0 or not SHA.fullmatch(head):
        raise ValueError("positive PR number and exact full head required")
    plan = preflight(root=root, repo=repo, runtime=runtime, recovery=recovery,
                     configured_repo=configured_repo, health=health, checkout=checkout)
    if not execute:
        return {**plan, "pr": pr, "head": head, "execution_requested": False}
    canonical = controller()
    repo = str(plan["repository"])
    if canonical.REPO != repo:
        raise ValueError("loaded controller repository differs from verified plan")
    result = canonical.reconcile_ci_pr_under_operation(pr, head, expected_repo=repo)
    return {**plan, "execution_requested": True, "reconciliation": result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--runtime-pin", required=True)
    parser.add_argument("--recovery-pin", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True)
    parser.add_argument("--execute", action="store_true",
                        help="invoke only after explicit owner operating-boundary approval")
    args = parser.parse_args()
    # Check the checkout before loading any factory runtime sibling.
    verify_checkout(ROOT, args.runtime_pin, args.recovery_pin)
    sys.path.insert(0, str(SCRIPTS))
    import factory_adopter
    import factory_main_health
    result = run(root=ROOT, repo=args.repo, runtime=args.runtime_pin,
                 recovery=args.recovery_pin, configured_repo=factory_adopter.repository(),
                 health=factory_main_health, pr=args.pr, head=args.head, execute=args.execute)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
