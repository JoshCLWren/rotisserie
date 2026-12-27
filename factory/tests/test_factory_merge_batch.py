"""Batch merge drain: combined validation, stop-on-red, per-merge CAS.

Issue #525: ready candidates land with one main validation cycle instead of
one per merge, by validating the synthetic combined tree first and landing
sequentially only while the validated prefix stays green.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
SCRIPT = SCRIPTS / "factory_merge_batch.py"
SHA = "a" * 40


def load_module() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("factory_merge_batch", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


def cand(pr: int, *labels: str) -> object:
    return MODULE.Candidate(pr=pr, head=f"{pr:040d}", labels=tuple(labels))


def batch(*prs: int) -> list[object]:
    return [cand(pr) for pr in prs]


def drive(candidates: list[object], probe_fn: object) -> tuple[list[int], list[int], object]:
    """Mirror the drain loop: ask next_action, probe, record, repeat."""
    results: dict[int, str] = {}
    probes: list[int] = []
    for _ in range(20):
        action = MODULE.next_action(candidates, results)
        if action.kind == "land":
            landed = [c.pr for c in candidates[: action.landed_len]]
            return landed, probes, action
        result = probe_fn(action.prefix_len)
        probes.append(action.prefix_len)
        results[result.prefix_len] = result.state
    raise AssertionError("planner did not terminate")


class Result:
    def __init__(self, prefix_len: int, state: str) -> None:
        self.prefix_len = prefix_len
        self.state = state


# --- planning: ordering, bounds, lanes ---------------------------------------


def test_form_batch_preserves_oldest_first_order_and_bounds_size() -> None:
    plan = MODULE.form_batch(batch(30, 10, 20, 40, 50, 60), "green", 3)
    assert [c.pr for c in plan.batch] == [30, 10, 20]


def test_form_batch_red_main_admits_only_main_repair_lane() -> None:
    candidates = [cand(1), cand(2, "main-breakage"), cand(3), cand(4, "main-breakage")]
    plan = MODULE.form_batch(candidates, "red", 5)
    assert [c.pr for c in plan.batch] == [2, 4]


@pytest.mark.parametrize("state", ["pending", "unverified"])
def test_form_batch_pending_or_unverified_main_admits_nothing(state: str) -> None:
    assert MODULE.form_batch(batch(1, 2), state, 5).batch == []


def test_batch_size_parsing_bounds_and_fails_closed() -> None:
    assert MODULE.parse_batch_size(None) == MODULE.DEFAULT_BATCH_SIZE
    assert MODULE.parse_batch_size("") == MODULE.DEFAULT_BATCH_SIZE
    assert MODULE.parse_batch_size("999") == MODULE.MAX_BATCH_SIZE
    with pytest.raises(ValueError):
        MODULE.parse_batch_size("zero")
    with pytest.raises(ValueError):
        MODULE.parse_batch_size("0")


def test_timeout_parsing_is_clamped() -> None:
    assert MODULE.parse_timeout(None) == MODULE.DEFAULT_TIMEOUT_SECONDS
    assert MODULE.parse_timeout("999999") == MODULE.MAX_TIMEOUT_SECONDS
    assert MODULE.parse_timeout("1") == MODULE.MIN_TIMEOUT_SECONDS


# --- landing decisions: one cycle, stop-on-red, conflict, single -------------


def test_full_batch_green_lands_all_with_one_validation() -> None:
    landed, probes, action = drive(batch(1, 2, 3, 4, 5), lambda k: Result(k, "green"))
    assert landed == [1, 2, 3, 4, 5]
    assert probes == [5]  # one validation cycle for five candidates
    assert action.stopped_at_pr is None


def test_first_red_stops_landing_and_nothing_past_it_lands() -> None:
    # Prefix 3 would be green again (a later fix-up), but landing past the
    # first red is forbidden regardless: land only the proven prefix.
    states = {5: "red", 1: "green", 2: "red", 3: "green", 4: "green"}

    def probe(k: int) -> Result:
        return Result(k, states[k])

    landed, probes, action = drive(batch(1, 2, 3, 4, 5), probe)
    assert landed == [1]
    assert probes == [5, 1]
    assert action.stopped_at_pr == 2


def test_conflict_at_candidate_stops_after_validated_prefix() -> None:
    def probe(k: int) -> Result:
        if k == 5:
            return Result(3, "conflict")  # building the full tree fails at #3
        return Result(k, "green")

    landed, probes, action = drive(batch(1, 2, 3, 4, 5), probe)
    assert landed == [1, 2]
    assert probes == [5, 2]
    assert action.stopped_at_pr == 3


def test_pending_full_validation_lands_nothing() -> None:
    landed, probes, action = drive(batch(1, 2, 3), lambda k: Result(k, "pending"))
    assert landed == []
    assert probes == [3]
    assert action.stopped_at_pr == 1


@pytest.mark.parametrize("state", ["red", "pending", "unverified", "timeout", "error"])
def test_unproven_oldest_prefix_never_lands(state: str) -> None:
    states = {4: "red", 1: state}
    landed, probes, action = drive(batch(1, 2, 3, 4), lambda k: Result(k, states[k]))
    assert landed == []
    assert probes == [4, 1]
    assert action.stopped_at_pr == 1


def test_single_candidate_needs_no_synthetic_probe() -> None:
    def probe(k: int) -> Result:
        raise AssertionError("single candidate must use the legacy path")

    landed, probes, _ = drive(batch(7), probe)
    assert landed == [7]
    assert probes == []


def test_red_batch_lands_first_green_prefix_without_another_probe() -> None:
    # The incident: a four-PR red batch, then singleton green. A wider
    # probe is not required to land that exact validated oldest candidate.
    states = {4: "red", 1: "green"}
    landed, probes, action = drive(batch(8118, 8133, 8136, 8148),
                                   lambda k: Result(k, states[k]))
    assert landed == [8118]
    assert probes == [4, 1]
    assert action.stopped_at_pr == 8133


# --- per-merge CAS step --------------------------------------------------------


@pytest.fixture
def fake_main(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    state: dict[str, object] = {
        "sha": SHA,
        "claim": {"created": "2977-01-15T08:00:00+00:00", "message": ""},
        "stale": False,
    }
    monkeypatch.setattr(MODULE.mh, "main_sha", lambda repo: state["sha"])
    monkeypatch.setattr(MODULE.mh, "read_claim", lambda repo, sha: state["claim"])
    monkeypatch.setattr(MODULE.mh, "claim_is_stale", lambda created, now, ttl=900: state["stale"])
    return state


def test_batch_step_allows_only_held_claim_on_expected_main(fake_main: dict) -> None:
    step = MODULE.batch_step
    assert step("o/r", SHA, SHA, 1)["allow"] is True
    moved = step("o/r", SHA, "b" * 40, 1)
    assert moved["allow"] is False and "moved" in str(moved["reason"])
    fake_main["claim"] = None
    assert step("o/r", SHA, SHA, 1)["allow"] is False
    fake_main["claim"] = {"created": "", "message": ""}
    fake_main["stale"] = True
    assert step("o/r", SHA, SHA, 1)["allow"] is False


# --- synthetic tree: real git, combined content, exact conflict point --------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def git_repo(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git(work, "config", "user.name", "test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-q", "-b", "main")
    base = _commit(work, {"shared.txt": "base\n"}, "base")
    _git(work, "push", "-q", "origin", "main")
    # PR 1: adds a.txt, edits shared. PR 2: adds b.txt. PR 3: rival edit.
    # Each PR branches from base (never stacked), like real PR heads.
    for ref, files, message in (
        ("refs/pull/1/head", {"a.txt": "a\n", "shared.txt": "pr1\n"}, "pr1"),
        ("refs/pull/2/head", {"b.txt": "b\n"}, "pr2"),
        ("refs/pull/3/head", {"shared.txt": "pr3\n"}, "pr3"),
    ):
        _commit(work, files, message)
        _git(work, "push", "-q", "origin", f"HEAD:{ref}")
        _git(work, "checkout", "-q", "main")
        _git(work, "reset", "-q", "--hard", base)
    return work, base


def live_cand(work: Path, pr: int) -> object:
    head = _git(work, "ls-remote", "origin", f"refs/pull/{pr}/head").split()[0]
    return MODULE.Candidate(pr=pr, head=head)


def test_probe_refuses_replaced_reviewed_head(git_repo: tuple[Path, str]) -> None:
    work, base = git_repo
    with pytest.raises(MODULE.mh.GitHubError, match="moved before integration"):
        MODULE.build_synthetic(work, base, [cand(1)], "stale-head")


def test_synthetic_tree_merges_batch_in_order(git_repo: tuple[Path, str]) -> None:
    work, base = git_repo
    built = MODULE.build_synthetic(work, base, [live_cand(work, 1), live_cand(work, 2)], "run1")
    assert built.conflict_at is None and built.branch.startswith("factory-drain-batch/")
    shown = _git(work, "show", f"{built.sha}:a.txt")
    assert shown == "a"
    assert _git(work, "show", f"{built.sha}:b.txt") == "b"
    assert _git(work, "show", f"{built.sha}:shared.txt") == "pr1"
    # The trusted checkout never switched branches.
    assert _git(work, "branch", "--show-current") == "main"


def test_synthetic_tree_reports_exact_conflicting_candidate(
    git_repo: tuple[Path, str],
) -> None:
    work, base = git_repo
    built = MODULE.build_synthetic(work, base, [live_cand(work, 1), live_cand(work, 3)], "run2")
    assert built.conflict_at == 2
    assert built.sha == ""


def _divergent(work: Path, base: str, files: dict[str, str], message: str) -> str:
    _git(work, "checkout", "-q", base)
    sha = _commit(work, files, message)
    _git(work, "checkout", "-q", "main")
    _git(work, "reset", "-q", "--hard", base)
    return sha


def test_stale_synthetic_refs_from_prior_batch_do_not_block_new_batch(
    git_repo: tuple[Path, str],
) -> None:
    work, base = git_repo
    divergent = _divergent(work, base, {"z.txt": "z\n"}, "divergent")
    # Leftovers of a crashed/abandoned prior batch, incl. a PR not in this one.
    _git(work, "update-ref", "refs/drain-batch/1", divergent)
    _git(work, "update-ref", "refs/drain-batch/99", divergent)
    built = MODULE.build_synthetic(work, base, [live_cand(work, 1), live_cand(work, 2)], "stale-run")
    assert built.conflict_at is None
    assert _git(work, "show", f"{built.sha}:a.txt") == "a"
    # Self-healed and left clean: no drain-batch refs survive the build.
    assert _git(work, "for-each-ref", "--format=%(refname)", "refs/drain-batch/") == ""


def test_reprobe_after_non_fast_forward_head_change_in_same_repo(
    git_repo: tuple[Path, str],
) -> None:
    work, base = git_repo
    first = MODULE.build_synthetic(work, base, [live_cand(work, 1), live_cand(work, 2)], "reprobe")
    assert _git(work, "show", f"{first.sha}:a.txt") == "a"
    # PR #1's head is rewritten (non-fast-forward), and a stale local ref
    # still points at a divergent commit. A new candidate must get a new
    # preview identity, without replacing the earlier preview.
    divergent = _divergent(work, base, {"z.txt": "z\n"}, "divergent")
    _git(work, "checkout", "-q", base)
    _commit(work, {"c.txt": "c2\n", "shared.txt": "pr1v2\n"}, "pr1v2")
    _git(work, "push", "-q", "-f", "origin", "HEAD:refs/pull/1/head")
    _git(work, "checkout", "-q", "main")
    _git(work, "reset", "-q", "--hard", base)
    _git(work, "update-ref", "refs/drain-batch/1", divergent)
    built = MODULE.build_synthetic(work, base, [live_cand(work, 1), live_cand(work, 2)], "reprobe")
    assert built.conflict_at is None
    assert built.branch != first.branch and built.sha != first.sha
    assert _git(work, "ls-remote", "origin", f"refs/heads/{first.branch}").split()[0] == first.sha
    assert _git(work, "show", f"{built.sha}:c.txt") == "c2"
    assert _git(work, "show", f"{built.sha}:shared.txt") == "pr1v2"
    assert _git(work, "show", f"{built.sha}:b.txt") == "b"
