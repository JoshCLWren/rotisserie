from __future__ import annotations

import importlib
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
probe = importlib.import_module("factory_merge_probe")


def git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def prepared(tmp_path: Path) -> tuple[Path, str, probe.Candidate]:
    remote = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    git(work, "config", "user.name", "test")
    git(work, "config", "user.email", "test@example.com")
    git(work, "checkout", "-qb", "main")
    git(work, "commit", "--allow-empty", "-qm", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "push", "origin", "main")
    (work / "candidate").write_text("change")
    git(work, "add", "candidate")
    git(work, "commit", "-qm", "candidate")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", "origin", "HEAD:refs/pull/8147/head")
    git(work, "reset", "--hard", base)
    return work, base, probe.Candidate(8147, head)


def test_pending_preview_survives_timeout_and_reuses_exact_run(tmp_path: Path) -> None:
    work, base, cand = prepared(tmp_path)
    clock = [0.0]
    known: dict[str, str] = {}
    launches: list[str] = []
    built: list[probe.Built] = []

    def evaluate(repo: str, sha: str) -> dict[str, str]:
        return {"state": known.get(sha, "unverified")}

    def dispatch(repo: str, sha: str, ref: str) -> list[str]:
        if sha not in known:
            launches.append(sha)
            known[sha] = "pending"
        return []

    def build(
        repo: Path, sha: str, prefix: Sequence[probe.Candidate], run: str
    ) -> probe.Built:
        result = probe.build_synthetic(repo, sha, prefix, run)
        built.append(result)
        return result

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    def attempt(run: str, *, refresh: bool = True) -> probe.ProbeResult:
        return probe.probe_prefix(
            work,
            "fixture/repo",
            base,
            [cand],
            run,
            timeout=3600,
            interval=30,
            claim_sha=base,
            claim_pr=cand.pr,
            build_fn=build,
            dispatch_fn=dispatch,
            evaluate_fn=evaluate,
            refresh_fn=lambda *args: refresh,
            sleep_fn=sleep,
            monotonic_fn=lambda: clock[0],
        )

    first = attempt("drain-1")
    assert first.state == "timeout"
    assert len(launches) == 1
    ref = f"refs/heads/{built[0].branch}"
    assert git(work, "ls-remote", "origin", ref).split() == [first.sha, ref]
    assert clock[0] == 3600.0
    second = attempt("drain-2")
    assert second.state == "timeout" and second.sha == first.sha
    assert built[1].branch == built[0].branch
    assert len(launches) == 1 and clock[0] == 7200.0
    known[first.sha] = "green"
    third = attempt("drain-3")
    assert third.state == "green" and third.sha == first.sha
    assert len(launches) == 1
    assert not git(work, "ls-remote", "origin", ref)


def test_changed_or_mismatched_preview_cannot_reuse_receipt(tmp_path: Path) -> None:
    work, base, candidate = prepared(tmp_path)
    original = probe.build_synthetic(work, base, [candidate], "run-one")
    other = probe.build_synthetic(work, base, [], "run-two")
    assert original.branch != other.branch
    original_ref = f"refs/heads/{original.branch}"
    # Simulate corrupted remote ref; it may not be reset or accepted.
    git(work, "push", "-f", "origin", f"{base}:{original_ref}")
    try:
        probe.build_synthetic(work, base, [candidate], "run-three")
    except probe.mh.GitHubError:
        pass
    else:
        raise AssertionError("mismatched preview ref must fail closed")
    assert git(work, "ls-remote", "origin", original_ref).split()[0] == base


def test_claim_loss_or_red_preview_is_not_green(tmp_path: Path) -> None:
    work, base, candidate = prepared(tmp_path)
    built = probe.build_synthetic(work, base, [candidate], "first")
    ref = f"refs/heads/{built.branch}"
    calls: list[str] = []
    renewals = iter([True, True, True, False])
    result = probe.probe_prefix(
        work,
        "fixture/repo",
        base,
        [candidate],
        "second",
        timeout=3600,
        interval=30,
        claim_sha=base,
        claim_pr=candidate.pr,
        dispatch_fn=lambda *args: calls.append("dispatch") or [],
        refresh_fn=lambda *args: next(renewals),
        evaluate_fn=lambda *args: {"state": "green"},
    )
    assert result.state == "error"
    assert git(work, "ls-remote", "origin", ref).split() == [built.sha, ref]
    result = probe.probe_prefix(
        work,
        "fixture/repo",
        base,
        [candidate],
        "third",
        timeout=3600,
        interval=30,
        claim_sha=base,
        claim_pr=candidate.pr,
        dispatch_fn=lambda *args: [],
        refresh_fn=lambda *args: True,
        evaluate_fn=lambda *args: {
            "state": "red",
            "runs": [{"status": "completed", "conclusion": "failure"}],
        },
    )
    assert result.state == "red" and result.sha == built.sha
    assert not git(work, "ls-remote", "origin", ref)


def test_cleanup_does_not_delete_changed_preview(tmp_path: Path) -> None:
    work, base, candidate = prepared(tmp_path)
    built = probe.build_synthetic(work, base, [candidate], "first")
    ref = f"refs/heads/{built.branch}"
    git(work, "push", "-f", "origin", f"{base}:{ref}")
    failures = probe.delete_branch(work, built.branch, built.sha)
    assert failures
    assert git(work, "ls-remote", "origin", ref).split() == [base, ref]
