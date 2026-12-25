"""Whitespace-exact legacy outside-review patch identity and receipts."""

from __future__ import annotations

import hashlib
import re
import subprocess

import factory_outside_verdict as verdicts

PATCH_ID = re.compile(r"(?m)^Patch-Id:[ \t]*(?P<value>[0-9a-f]{40})[ \t]*$")
PATCH_DIGEST = re.compile(r"(?m)^Patch-Digest:[ \t]*(?P<value>[0-9a-f]{64})[ \t]*$")


def patch_identity(diff: str) -> tuple[str, str] | None:
    """The identity of a PR's own patch: ``git patch-id --stable`` plus a whitespace-exact digest.

    The patch-id ignores line numbers, context and whitespace, so it survives a rebase.
    The digest covers every added and removed line byte for byte (and the file headers),
    so an indentation-only edit, which patch-id cannot see, still changes the identity.
    ``None`` when either cannot be computed: the caller then carries nothing.
    """
    if not diff.strip():
        return None
    try:
        proc = subprocess.run(
            ["git", "patch-id", "--stable"], input=diff, text=True, capture_output=True, check=True
        )
    except OSError, subprocess.CalledProcessError:
        return None
    fields = proc.stdout.split()
    if not fields or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
        return None
    changed = "\n".join(
        line
        for line in diff.split("\n")
        if line and line[0] != " " and not line.startswith(("@@", "index "))
    )
    return fields[0], hashlib.sha256(changed.encode()).hexdigest()


def patch_lines(identity: tuple[str, str]) -> str:
    """The two body lines that bind an approval to a patch."""
    return f"Patch-Id: {identity[0]}\nPatch-Digest: {identity[1]}"


def patch_of(body: str) -> tuple[str, str] | None:
    unfenced = "\n".join(line for line, fenced in verdicts.lines(body) if not fenced)
    ids, digests = PATCH_ID.findall(unfenced), PATCH_DIGEST.findall(unfenced)
    return (ids[-1], digests[-1]) if ids and digests else None
