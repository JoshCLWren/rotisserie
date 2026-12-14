#!/usr/bin/env python3
"""Fail loud when a commit carries no usable ``Model:`` trailer.

The strict writer-side companion to the tolerant reader in
``factory_model_trailer.model_trailer_models``: legacy split-paragraph
trailers in merged history stay attributable through the reader, but new
commits must end with one contiguous trailer block carrying exactly one
distinct ``Model: <exact model id>`` value (see
``factory_model_trailer.validate_model_trailer``).

Usage:
    check-model-trailer.py --message-file PATH
    check-model-trailer.py --message TEXT
    check-model-trailer.py --range BASE..HEAD
    check-model-trailer.py < PATH        (one commit message on stdin)

``--range`` validates every non-merge commit in the range (the shape a
pull request delivers); merge commits are skipped because the review
resolver follows a clean sync to the commit it carries and fails closed
on any other unattributable merge head.
"""

from __future__ import annotations

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_model_trailer as policy  # noqa: E402


def _check(label: str, message: str) -> bool:
    problem = policy.validate_model_trailer(message)
    if problem:
        print(f"{label}: {problem}", file=sys.stderr)
        return False
    return True


def _range_commits(revision: str) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "log", "--no-merges", "--format=%H%x1f%B%x1e", revision],
        text=True, capture_output=True, check=False,
    )
    if out.returncode:
        raise SystemExit(f"check-model-trailer: git log {revision} failed: {out.stderr.strip()}")
    commits = []
    for record in out.stdout.split("\x1e"):
        record = record.strip("\n")
        if not record.strip():
            continue
        sha, _, message = record.partition("\x1f")
        commits.append((sha.strip(), message))
    return commits


def main(argv: list[str]) -> int:
    args = argv[1:]
    ok = True
    if "--message-file" in args:
        path = args[args.index("--message-file") + 1]
        with open(path, encoding="utf-8") as handle:
            ok = _check(path, handle.read())
    elif "--message" in args:
        ok = _check("commit message", args[args.index("--message") + 1])
    elif "--range" in args:
        revision = args[args.index("--range") + 1]
        for sha, message in _range_commits(revision):
            ok = _check(f"commit {sha[:12]}", message) and ok
    elif not args:
        ok = _check("commit message", sys.stdin.read())
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main(sys.argv))
