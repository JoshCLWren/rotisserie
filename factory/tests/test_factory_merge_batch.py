"""Batch merge drain: combined validation, stop-on-red, per-merge CAS.

Issue #525: ready candidates land with one main validation cycle instead of
one per merge, by validating the synthetic combined tree first and landing
sequentially only while the validated prefix stays green.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from tests.workflow_files import adopter_view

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
    assert probes == [5, 1, 2]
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


def test_pending_prefix_lands_only_confirmed_green_prefix() -> None:
    states = {3: "red", 1: "green", 2: "pending"}
    landed, _, action = drive(batch(1, 2, 3), lambda k: Result(k, states[k]))
    assert landed == [1]
    assert action.stopped_at_pr == 2


def test_single_candidate_needs_no_synthetic_probe() -> None:
    def probe(k: int) -> Result:
        raise AssertionError("single candidate must use the legacy path")

    landed, probes, _ = drive(batch(7), probe)
    assert landed == [7]
    assert probes == []


def test_red_at_full_batch_lands_green_prefix_only() -> None:
    states = {3: "red", 1: "green", 2: "green"}
    landed, probes, action = drive(batch(1, 2, 3), lambda k: Result(k, states[k]))
    assert landed == [1, 2]
    assert probes == [3, 1, 2]
    assert action.stopped_at_pr == 3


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


def test_synthetic_tree_merges_batch_in_order(git_repo: tuple[Path, str]) -> None:
    work, base = git_repo
    built = MODULE.build_synthetic(work, base, [cand(1), cand(2)], "run1")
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
    built = MODULE.build_synthetic(work, base, [cand(1), cand(3)], "run2")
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
    built = MODULE.build_synthetic(work, base, [cand(1), cand(2)], "stale-run")
    assert built.conflict_at is None
    assert _git(work, "show", f"{built.sha}:a.txt") == "a"
    # Self-healed and left clean: no drain-batch refs survive the build.
    assert _git(work, "for-each-ref", "--format=%(refname)", "refs/drain-batch/") == ""


def test_reprobe_after_non_fast_forward_head_change_in_same_repo(
    git_repo: tuple[Path, str],
) -> None:
    work, base = git_repo
    first = MODULE.build_synthetic(work, base, [cand(1), cand(2)], "reprobe")
    assert _git(work, "show", f"{first.sha}:a.txt") == "a"
    # PR #1's head is rewritten (non-fast-forward) in the same checkout, a
    # stale same-name synthetic remote branch exists, and a stale local ref
    # still points at a divergent commit: the re-probe must still succeed.
    divergent = _divergent(work, base, {"z.txt": "z\n"}, "divergent")
    _git(work, "checkout", "-q", base)
    _commit(work, {"c.txt": "c2\n", "shared.txt": "pr1v2\n"}, "pr1v2")
    _git(work, "push", "-q", "-f", "origin", "HEAD:refs/pull/1/head")
    _git(work, "checkout", "-q", "main")
    _git(work, "reset", "-q", "--hard", base)
    _git(work, "update-ref", "refs/drain-batch/1", divergent)
    stale_branch = f"factory-drain-batch/reprobe-{base[:12]}-p2"
    _git(work, "push", "-q", "-f", "origin", f"{divergent}:refs/heads/{stale_branch}")
    built = MODULE.build_synthetic(work, base, [cand(1), cand(2)], "reprobe")
    assert built.conflict_at is None
    assert _git(work, "show", f"{built.sha}:c.txt") == "c2"
    assert _git(work, "show", f"{built.sha}:shared.txt") == "pr1v2"
    assert _git(work, "show", f"{built.sha}:b.txt") == "b"


# --- probe polling -------------------------------------------------------------


def _built(conflict_at: int | None = None) -> object:
    return MODULE.Built(sha="c" * 40, branch="factory-drain-batch/x", conflict_at=conflict_at)


def test_probe_polls_until_green_and_refreshes_claim(tmp_path: Path) -> None:
    states = iter(["pending", "pending", "green"])
    calls: list[str] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: calls.append("dispatch") or [],
        refresh_fn=lambda *a: calls.append("refresh") or True,
        evaluate_fn=lambda repo, sha: {"state": next(states)},
        delete_fn=lambda *a: calls.append("delete"),
        sleep_fn=lambda s: None,
    )
    assert result.state == "green" and result.prefix_len == 2
    assert calls[0] == "dispatch" and calls[-1] == "delete"
    assert calls.count("refresh") == 3


def test_probe_timeout_is_inconclusive_never_green(tmp_path: Path) -> None:
    ticks = iter([0.0, 10_000.0])
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        evaluate_fn=lambda repo, sha: {"state": "pending"},
        delete_fn=lambda *a: None,
        sleep_fn=lambda s: None,
        monotonic_fn=lambda: next(ticks),
    )
    assert result.state == "timeout"


def test_probe_conflict_reports_candidate_without_dispatch(tmp_path: Path) -> None:
    dispatched: list[object] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2, 3),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(conflict_at=2),
        dispatch_fn=lambda *a: dispatched.append(1) or [],
        delete_fn=lambda *a: None,
    )
    assert result.state == "conflict" and result.prefix_len == 2
    assert dispatched == []


def test_probe_claim_loss_is_error_not_green(tmp_path: Path) -> None:
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        refresh_fn=lambda *a: False,
        evaluate_fn=lambda repo, sha: {"state": "green"},
        delete_fn=lambda *a: None,
    )
    assert result.state == "error"


def test_refresh_claim_renews_in_place_instead_of_releasing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent drain in the release/acquire gap must not abort the probe."""
    probe = sys.modules["factory_merge_probe"]
    held = {"owner": "self"}

    def read_claim(repo: str, sha: str) -> dict[str, str]:
        return {
            "created": "2977-01-15T08:00:00+00:00",
            "message": "factory merge claim: pr=1 run=7",
        }

    def release_claim(repo: str, sha: str) -> bool:
        held["owner"] = "other"  # the gap: another drain takes it
        return True

    def acquire_claim(repo: str, sha: str, pr: int) -> bool:
        if held["owner"] != "none":
            return False
        held["owner"] = "self"
        return True

    def renew_claim(repo: str, sha: str, pr: int) -> bool:
        return held["owner"] == "self"

    monkeypatch.setattr(probe.mh, "read_claim", read_claim)
    monkeypatch.setattr(probe.mh, "release_claim", release_claim)
    monkeypatch.setattr(probe.mh, "acquire_claim", acquire_claim)
    monkeypatch.setattr(probe.mh, "renew_claim", renew_claim)
    assert probe.refresh_claim("o/r", SHA, 1) is True
    assert held["owner"] == "self"


def test_probe_waits_for_a_green_preview_across_claim_renewals(tmp_path: Path) -> None:
    """A still-running merge-preview CI is polled to its verdict, not abandoned."""
    states = iter(["pending", "pending", "pending", "pending", "pending", "green"])
    renewals: list[int] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=600,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        refresh_fn=lambda *a: renewals.append(1) or True,
        evaluate_fn=lambda repo, sha: {"state": next(states)},
        delete_fn=lambda *a: None,
        sleep_fn=lambda s: None,
    )
    assert result.state == "green" and result.prefix_len == 2
    assert len(renewals) == 6


def test_delete_branch_surfaces_real_failures_but_not_already_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = sys.modules["factory_merge_probe"]

    def fake_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("push",):
            return subprocess.CompletedProcess(
                list(args), 1, "", "remote: permission denied\nerror: failed to delete"
            )
        return subprocess.CompletedProcess(list(args), 1, "", "error: branch 'x' not found")

    monkeypatch.setattr(probe, "_git", fake_git)
    failures = MODULE.delete_branch(tmp_path, "factory-drain-batch/x")
    assert (
        failures and "factory-drain-batch/x" in failures[0] and "permission denied" in failures[-1]
    )

    def absent_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        text = "remote ref does not exist" if args[:1] == ("push",) else "branch not found"
        return subprocess.CompletedProcess(list(args), 1, "", text)

    monkeypatch.setattr(probe, "_git", absent_git)
    assert MODULE.delete_branch(tmp_path, "factory-drain-batch/x") == []


def test_probe_surfaces_synthetic_branch_cleanup_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        evaluate_fn=lambda repo, sha: {"state": "green"},
        delete_fn=lambda *a: ["could not delete synthetic branch: denied"],
        sleep_fn=lambda s: None,
    )
    assert result.state == "green"  # verdict stands; cleanup failure is surfaced, not hidden
    assert "denied" in capsys.readouterr().err


# --- CLI round trip ------------------------------------------------------------


def test_cli_plan_next_probe_record_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    candidates = tmp_path / "candidates.tsv"
    candidates.write_text("1\th1\tfactory:ready\n2\th2\tfactory:ready\n", encoding="utf-8")
    assert (
        MODULE.main(
            ["plan", "--candidates", str(candidates), "--main-state", "green", "--batch-size", "5"]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert [row["pr"] for row in plan["batch"]] == [1, 2]
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(plan), encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text("[]", encoding="utf-8")
    assert MODULE.main(["next", "--batch", str(batch_file), "--results", str(results)]) == 0
    assert json.loads(capsys.readouterr().out)["prefix_len"] == 2
    MODULE._append_result(results, MODULE.ProbeResult(prefix_len=2, state="green"))
    assert MODULE.main(["next", "--batch", str(batch_file), "--results", str(results)]) == 0
    landed = json.loads(capsys.readouterr().out)
    assert landed["action"] == "land" and landed["landed_prefix_len"] == 2


# --- workflow contract ---------------------------------------------------------


def test_drain_wires_batch_planner_probe_and_cas_landing() -> None:
    drain = adopter_view("factory-ready-merge-drain.yml")
    for needle in (
        '"$batch_script" plan',
        '"$batch_script" next',
        '"$batch_script" probe',
        '"$batch_script" step',
        "factory_merge_batch.py",
        "attempt_exact_head_merge",
        "--match-head-commit",
    ):
        assert needle in drain, needle
    landing = drain[drain.index("Batch landing:") : drain.index("One verification dispatch")]
    assert landing.index('"$batch_script" step') < landing.index('attempt_exact_head_merge "$pr"')
    # No per-merge verification dispatch inside the landing loop: exactly
    # the single-candidate finish_merge and the one batch-end dispatch.
    assert "after-merge" not in landing
    assert drain.count("after-merge --repo") == 2
    # Candidate checks are defined before the merge attempt (gate first).
    assert drain.index("authorized --pr") < drain.index('gh pr merge "$pr"')
    assert drain.index("gates --pr") < drain.index('gh pr merge "$pr"')
