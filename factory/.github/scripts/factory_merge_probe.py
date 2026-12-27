#!/usr/bin/env python3
"""Synthetic-tree probe effects for the batch merge drain (issue #525).

Builds one candidate prefix as a synthetic merge tree in a throwaway git
worktree (the drain's own checkout/branch never switches, so scripts it
runs stay on trusted main content), pushes a temporary
``factory-drain-batch/*`` branch, dispatches product CI on that exact SHA,
and polls the newest verdict. A conflict reports the exact candidate that
cannot merge; a timeout is inconclusive, never green. The batch claim tag
(the same serialized claim the single path takes) is refreshed while
polling so a long validation cannot go stale mid-flight.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import factory_main_health as mh


@dataclass(frozen=True)
class Candidate:
    pr: int
    head: str
    labels: tuple[str, ...] = ()


def _git(
    repo_dir: Path, *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    if check and proc.returncode:
        raise mh.GitHubError(
            f"git {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()[:300]}"
        )
    return proc


@dataclass(frozen=True)
class Built:
    sha: str
    branch: str
    conflict_at: int | None


@dataclass(frozen=True)
class ProbeResult:
    prefix_len: int
    state: str
    sha: str = ""


def _preview_ref(base_sha: str, prefix: Sequence[Candidate]) -> str:
    """One identity for this exact base and ordered candidate revisions, across runs."""
    key = json.dumps([base_sha, [(cand.pr, cand.head) for cand in prefix]])
    return f"factory-drain-batch/v2-{hashlib.sha256(key.encode()).hexdigest()}"


def _merge_env(worktree: Path, head: str) -> dict[str, str]:
    """Derive synthetic commit metadata from the parents, not wall-clock time."""
    date = max(
        int(_git(worktree, "show", "-s", "--format=%ct", ref).stdout)
        for ref in ("HEAD", head)
    )
    stamp = f"@{date + 1} +0000"
    return dict(
        os.environ,
        GIT_AUTHOR_NAME=mh.TAGGER["name"],
        GIT_AUTHOR_EMAIL=mh.TAGGER["email"],
        GIT_COMMITTER_NAME=mh.TAGGER["name"],
        GIT_COMMITTER_EMAIL=mh.TAGGER["email"],
        GIT_AUTHOR_DATE=stamp,
        GIT_COMMITTER_DATE=stamp,
    )


def _publish_preview(worktree: Path, branch: str, sha: str) -> None:
    """Reuse the exact ref or create it atomically; never replace other content."""
    ref = f"refs/heads/{branch}"
    existing = _git(worktree, "ls-remote", "--heads", "origin", ref).stdout.strip()
    if existing:
        if existing.split() != [sha, ref]:
            raise mh.GitHubError(f"synthetic preview {branch} points at unexpected content")
        return
    _git(worktree, "push", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}")


def _expire_synthetic_refs(repo_dir: Path) -> list[str]:
    """Delete stale ``refs/drain-batch/*`` left by a crashed/abandoned probe.

    Returns cleanup failures (never raises): a leftover ref must be visible,
    but the force-fetch in ``build_synthetic`` still guarantees the fetched
    candidate refs are replaced atomically, so expiry failure alone cannot
    build a tree from the wrong heads.
    """
    listed = _git(repo_dir, "for-each-ref", "--format=%(refname)", "refs/drain-batch/", check=False)
    if listed.returncode:
        detail = (listed.stderr or listed.stdout).strip()[:200]
        return [f"could not list stale synthetic refs: {detail}"]
    failures: list[str] = []
    for ref in listed.stdout.splitlines():
        ref = ref.strip()
        if not ref:
            continue
        proc = _git(repo_dir, "update-ref", "-d", ref, check=False)
        if proc.returncode:
            detail = (proc.stderr or proc.stdout).strip()[:200]
            failures.append(f"could not delete stale synthetic ref {ref}: {detail}")
    return failures


def _log_cleanup_failures(failures: Sequence[str], context: str) -> None:
    for failure in failures:
        print(f"warning: {context}: {failure}", file=sys.stderr)


def build_synthetic(
    repo_dir: Path, base_sha: str, prefix: Sequence[Candidate], run_id: str
) -> Built:
    """Build the exact ordered prefix independent of the caller's run ID."""
    branch = _preview_ref(base_sha, prefix)
    worktree = Path(tempfile.mkdtemp(prefix="factory-drain-batch-"))
    try:
        _git(repo_dir, "config", "user.name", mh.TAGGER["name"])
        _git(repo_dir, "config", "user.email", mh.TAGGER["email"])
        if _git(repo_dir, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            _git(repo_dir, "fetch", "--unshallow", "origin")
        # Self-heal refs a crashed prior probe left behind, then force-fetch
        # (+refspec) so a rewritten PR head replaces the stale ref atomically
        # instead of failing the fetch as non-fast-forward.
        _log_cleanup_failures(_expire_synthetic_refs(repo_dir), "stale synthetic ref cleanup")
        fetch_args = ["fetch", "origin", "main"]
        for cand in prefix:
            fetch_args.append(f"+refs/pull/{cand.pr}/head:refs/drain-batch/{cand.pr}")
        _git(repo_dir, *fetch_args)
        for cand in prefix:
            fetched = _git(repo_dir, "rev-parse", f"refs/drain-batch/{cand.pr}").stdout.strip()
            if fetched != cand.head:
                raise mh.GitHubError(f"reviewed head of PR #{cand.pr} moved before integration")
        _git(repo_dir, "worktree", "add", "--detach", str(worktree), base_sha)
        conflict_at: int | None = None
        for index, cand in enumerate(prefix, start=1):
            proc = _git(
                worktree,
                "-c",
                "commit.gpgSign=false",
                "merge",
                "--no-ff",
                "-m",
                f"factory merge preview: pr={cand.pr} head={cand.head}",
                f"refs/drain-batch/{cand.pr}",
                check=False,
                env=_merge_env(worktree, cand.head),
            )
            if proc.returncode:
                _git(worktree, "merge", "--abort", check=False)
                conflict_at = index
                break
        if conflict_at is not None:
            return Built(sha="", branch=branch, conflict_at=conflict_at)
        sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        _publish_preview(worktree, branch, sha)
        return Built(sha=sha, branch=branch, conflict_at=None)
    finally:
        _git(repo_dir, "worktree", "remove", "--force", str(worktree), check=False)
        _git(repo_dir, "worktree", "prune", check=False)
        _log_cleanup_failures(_expire_synthetic_refs(repo_dir), "synthetic ref cleanup")


def delete_branch(repo_dir: Path, branch: str, expected_sha: str | None = None) -> list[str]:
    """Remove the synthetic branch after its verdict; return real failures.

    An already-absent remote/local branch is the desired end state, not a
    failure. Anything else is returned so the caller surfaces it instead of
    silently accumulating ``factory-drain-batch/*`` branches.
    """
    failures: list[str] = []
    ref = f"refs/heads/{branch}"
    push = (
        ("push", f"--force-with-lease={ref}:{expected_sha}", "origin", f":{ref}")
        if expected_sha
        else ("push", "origin", "--delete", branch)
    )
    for args in (push, ("branch", "-D", branch)):
        proc = _git(repo_dir, *args, check=False)
        if not proc.returncode:
            continue
        detail = (proc.stderr or proc.stdout).strip()
        lowered = detail.lower()
        if "does not exist" in lowered or "not found" in lowered:
            continue
        failures.append(f"could not delete synthetic branch {branch}: {detail[:200]}")
    return failures


def dispatch_validation(repo: str, sha: str, ref: str) -> list[str]:
    """Dispatch each product CI workflow with no run on the synthetic SHA."""
    health = mh.evaluate(repo, sha)
    dispatched: list[str] = []
    for name in health["missing"]:
        mh._gh(["workflow", "run", name, "--repo", repo, "--ref", ref])
        dispatched.append(name)
    return dispatched


def refresh_claim(repo: str, claim_sha: str, pr: int) -> bool:
    """Renew the batch claim tag so a long validation does not go stale.

    Renewal updates the existing ref in place. Releasing it first would let a
    concurrent drain take the claim in the gap, aborting this probe while its
    merge-preview CI is still running.
    """
    return mh.renew_claim(repo, claim_sha, pr)


def batch_step(repo: str, claim_sha: str, expected_main: str, pr: int) -> dict[str, object]:
    """Per-merge CAS for batch landing: claim held, main exactly expected.

    The claim tag is the same serialized claim the single path takes; the
    expected-main check links each landing to its predecessor. The PR-head
    CAS stays at the merge call itself.
    """
    current = mh.main_sha(repo)
    claim = mh.read_claim(repo, claim_sha)
    if claim is None:
        return {
            "allow": False,
            "reason": f"batch claim on {claim_sha[:12]} is missing",
            "main_sha": current,
            "pr": pr,
        }
    if mh.claim_is_stale(claim["created"], time.time()):
        return {
            "allow": False,
            "reason": f"batch claim on {claim_sha[:12]} is stale",
            "main_sha": current,
            "pr": pr,
        }
    if current != expected_main:
        return {
            "allow": False,
            "reason": f"main moved to {current[:12]}, expected {expected_main[:12]}",
            "main_sha": current,
            "pr": pr,
        }
    return {
        "allow": True,
        "reason": "batch claim held; main at expected SHA",
        "main_sha": current,
        "pr": pr,
    }


def probe_prefix(
    repo_dir: Path,
    repo: str,
    base_sha: str,
    prefix: Sequence[Candidate],
    run_id: str,
    *,
    timeout: int,
    interval: float,
    claim_sha: str | None = None,
    claim_pr: int = 0,
    build_fn: Callable[..., Built] = build_synthetic,
    evaluate_fn: Callable[..., mh.Health] = mh.evaluate,
    dispatch_fn: Callable[..., list[str]] = dispatch_validation,
    refresh_fn: Callable[..., bool] = refresh_claim,
    delete_fn: Callable[..., list[str] | None] = delete_branch,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> ProbeResult:
    """Build one prefix tree, run product CI on it once, poll to a verdict."""
    if claim_sha and not refresh_fn(repo, claim_sha, claim_pr):
        return ProbeResult(prefix_len=len(prefix), state="error")
    built = build_fn(repo_dir, base_sha, prefix, run_id)
    if built.conflict_at is not None:
        return ProbeResult(prefix_len=built.conflict_at, state="conflict")
    terminal = False
    try:
        if claim_sha and not refresh_fn(repo, claim_sha, claim_pr):
            return ProbeResult(prefix_len=len(prefix), state="error", sha=built.sha)
        dispatch_fn(repo, built.sha, built.branch)
        deadline = monotonic_fn() + timeout
        while True:
            if claim_sha and not refresh_fn(repo, claim_sha, claim_pr):
                return ProbeResult(prefix_len=len(prefix), state="error", sha=built.sha)
            state = evaluate_fn(repo, built.sha)["state"]
            if state in ("green", "red"):
                if claim_sha and not refresh_fn(repo, claim_sha, claim_pr):
                    return ProbeResult(prefix_len=len(prefix), state="error", sha=built.sha)
                terminal = True
                return ProbeResult(prefix_len=len(prefix), state=state, sha=built.sha)
            if monotonic_fn() >= deadline:
                return ProbeResult(prefix_len=len(prefix), state="timeout", sha=built.sha)
            sleep_fn(interval)
    finally:
        # A timeout/lost claim is inconclusive: keep the exact ref and in-flight
        # workflow. The next drain rebuilds the same SHA and polls it, rather
        # than spending another CI run. Clean only terminal evidence we own.
        if terminal:
            try:
                failures = delete_fn(repo_dir, built.branch, built.sha)
            except Exception as exc:  # surfaced below, verdict unchanged
                print(
                    f"warning: could not delete synthetic branch {built.branch}: {exc}",
                    file=sys.stderr,
                )
            else:
                _log_cleanup_failures(failures or [], f"synthetic branch {built.branch} cleanup")
