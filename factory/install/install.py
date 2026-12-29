#!/usr/bin/env python3
"""Install Rotisserie factory caller workflows into an adopter repository.

Each file under factory/install/callers is a thin caller: the adopter's triggers,
permissions, concurrency and run-name, plus one job that calls the reusable
workflow of the same name in Rotisserie's .github/workflows at --ref (main by
default, or a pinned commit). The reusable workflow checks out Rotisserie at the
same commit and overlays the factory runtime, so no factory code lands in the
adopter.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

CALLERS = Path(__file__).resolve().parent / "callers"
DEFAULT_SOURCE = "JoshCLWren/rotisserie"
DEFAULT_REF = "main"
# Installed by earlier Rotisserie versions: replaced by reusable workflows, or removed.
RETIRED = frozenset(
    {
        "free-model-factory-run.yml",
        "factory-completion-drain.yml",
        "factory-turso-selftest.yml",
        "rotisserie-board.yml",
        "rotisserie-board-review-edited.yml",
    }
)
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\Z")
SOURCE_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
USES_RE = re.compile(
    rf"^(?P<indent>\s*)uses: {re.escape(DEFAULT_SOURCE)}/\.github/workflows/"
    rf"(?P<name>[a-z0-9-]+\.yml)@{DEFAULT_REF}\s*$",
    re.MULTILINE,
)


class InstallError(ValueError):
    pass


def render(caller: str, *, source: str, ref: str) -> str:
    if not (SHA_RE.fullmatch(ref) or (BRANCH_RE.fullmatch(ref) and ".." not in ref)):
        raise InstallError("ref must be a branch name or a full 40-character commit SHA")
    if not SOURCE_RE.fullmatch(source):
        raise InstallError("source must be owner/name")
    rendered, count = USES_RE.subn(
        lambda match: f"{match['indent']}uses: {source}/.github/workflows/{match['name']}@{ref}",
        caller,
    )
    if count != 1:
        raise InstallError("a caller must call exactly one Rotisserie reusable workflow")
    return rendered


def install(
    target: Path, *, source: str, ref: str, names: list[str] | None = None
) -> tuple[list[Path], list[Path]]:
    workflows = target / ".github" / "workflows"
    if not (target / ".git").exists():
        raise InstallError(f"{target} is not a git checkout")
    callers = sorted(CALLERS.glob("*.yml"))
    if names:
        wanted = set(names)
        unknown = wanted - {path.name for path in callers}
        if unknown:
            raise InstallError(f"unknown workflows: {', '.join(sorted(unknown))}")
        callers = [path for path in callers if path.name in wanted]
    workflows.mkdir(parents=True, exist_ok=True)
    written = []
    for caller in callers:
        destination = workflows / caller.name
        destination.write_text(
            render(caller.read_text(encoding="utf-8"), source=source, ref=ref), encoding="utf-8"
        )
        written.append(destination)
    removed = []
    if not names:
        for name in sorted(RETIRED):
            stale = workflows / name
            if stale.exists():
                stale.unlink()
                removed.append(stale)
    return written, removed


def _gh(target: Path, *args: str, body: str | None = None) -> str:
    done = subprocess.run(
        ["gh", *args], cwd=target, input=body, capture_output=True, text=True, timeout=60
    )
    if done.returncode:
        raise InstallError(f"gh {' '.join(args)}: {done.stderr.strip()[-300:]}")
    return done.stdout


def configure(target: Path, *, check: str | None, gh=_gh) -> str:
    """Turn on auto-merge and require CI, so an approval can never merge untested code."""
    remotes = subprocess.run(
        ["git", "remote", "-v"], cwd=target, capture_output=True, text=True, timeout=30
    )
    if "github.com" not in remotes.stdout:
        return "settings skipped: no GitHub remote on this checkout"
    repo = json.loads(gh(target, "repo", "view", "--json", "nameWithOwner,defaultBranchRef"))
    name, branch = repo["nameWithOwner"], repo["defaultBranchRef"]["name"]
    rules = json.loads(gh(target, "api", f"repos/{name}/rules/branches/{branch}"))
    if not any(rule.get("type") == "required_status_checks" for rule in rules):
        if not check:
            raise InstallError(
                f"{name} requires no CI check; add CI, then pass --require-check NAME"
            )
        ruleset = {
            "name": f"Require {check} before merge",
            "target": "branch",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [{"context": check}],
                        "strict_required_status_checks_policy": False,
                    },
                }
            ],
        }
        gh(target, "api", f"repos/{name}/rulesets", "--input", "-", body=json.dumps(ruleset))
    gh(
        target,
        "api",
        "-X",
        "PATCH",
        f"repos/{name}",
        "-F",
        "allow_auto_merge=true",
        "-F",
        "allow_squash_merge=true",
        "-F",
        "delete_branch_on_merge=true",
    )
    return f"{name}: auto-merge on, CI required"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="adopter repository checkout")
    parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        help="Rotisserie branch to track (default: main) or a commit SHA to pin",
    )
    parser.add_argument(
        "--source", default=DEFAULT_SOURCE, help="Rotisserie repository (owner/name)"
    )
    parser.add_argument(
        "--workflow", action="append", dest="workflows", help="install only this caller"
    )
    parser.add_argument("--require-check", help="CI check to require if none is required yet")
    args = parser.parse_args(argv)
    try:
        if not args.workflows or "factory-auto-merge.yml" in args.workflows:
            print(configure(args.target.resolve(), check=args.require_check))
        written, removed = install(
            args.target.resolve(), source=args.source, ref=args.ref, names=args.workflows
        )
    except InstallError as exc:
        print(f"install: {exc}", file=sys.stderr)
        return 2
    for path in written:
        print(path)
    for path in removed:
        print(f"removed {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
