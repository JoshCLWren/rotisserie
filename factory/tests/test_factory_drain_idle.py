"""An unchanged idle queue costs one inventory, without weakening merge gates."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "factory/.github/scripts"))
idle = importlib.import_module("factory_drain_idle")


def pull(number=1, *labels):
    return {
        "number": number, "updated_at": "2026-12-25T12:00:00Z",
        "head": {"sha": "a" * 40, "ref": f"factory/{number}-work"},
        "labels": [{"name": label} for label in ("factory", *labels)],
        "auto_merge": None,
    }


def saved(memo, rows, now=1000, repo="o/r", runtime="runtime-1"):
    decision = idle.probe(repo, runtime, rows, memo, now)
    memo.write_text(json.dumps(decision))
    return decision


def test_unchanged_idle_ticks_use_one_inventory_and_no_per_pr_reads(tmp_path, monkeypatch):
    rows = [pull(n, "factory:review") for n in range(1, 61)]
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv == [
            "gh", "api", "--paginate", "--slurp", "repos/o/r/pulls?state=open&per_page=100",
        ]
        return SimpleNamespace(stdout=json.dumps([rows]))

    monkeypatch.setattr(idle.subprocess, "run", run)
    monkeypatch.setenv("FACTORY_GH_READ_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("FACTORY_DRAIN_RUNTIME_SHA", "runtime-1")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(idle.time, "time", lambda: 1000)
    monkeypatch.setattr(sys, "argv", ["idle", "probe"])
    idle.main()
    assert output.read_text().splitlines()[-1] == "run_full=true"
    # Only a completed full pass earns the memo.
    assert not (tmp_path / "cache/drain-idle-v1.json").exists()
    monkeypatch.setattr(sys, "argv", ["idle", "complete"])
    idle.main()
    calls.clear()
    for at in (1001, 1200, 1899):
        monkeypatch.setattr(idle.time, "time", lambda: at)
        monkeypatch.setattr(sys, "argv", ["idle", "probe"])
        idle.main()
        assert output.read_text().splitlines()[-1] == "run_full=false"
    assert len(calls) == 3
    # Idle ticks never refresh the maintenance deadline.
    monkeypatch.setattr(idle.time, "time", lambda: 1900)
    idle.main()
    assert output.read_text().splitlines()[-1] == "run_full=true"


@pytest.mark.parametrize("labels", [
    ("factory:ready",), ("factory:approved",), ("factory:migration-wait",),
    ("factory:ready", "do-not-merge"),
])
def test_merge_and_migration_signals_always_require_full_checks(tmp_path, labels):
    memo = tmp_path / "memo"
    rows = [pull(1, *labels)]
    saved(memo, rows)
    assert idle.probe("o/r", "runtime-1", rows, memo, 1001)["run_full"]


def test_attached_native_auto_merge_always_runs_disarm_even_when_held(tmp_path):
    memo = tmp_path / "memo"
    rows = [pull(1, "factory:blocked")]
    rows[0]["auto_merge"] = {"merge_method": "squash"}
    saved(memo, rows)
    assert idle.probe("o/r", "runtime-1", rows, memo, 1001)["run_full"]


@pytest.mark.parametrize("change", ["review", "head", "labels", "new", "closed", "base"])
def test_changed_queue_wakes_approval_promotion_and_maintenance(tmp_path, change):
    memo = tmp_path / "memo"
    rows = [pull()]
    saved(memo, rows)
    if change == "review":
        rows[0]["updated_at"] = "2026-12-25T12:01:00Z"
    elif change == "head":
        rows[0]["head"]["sha"] = "b" * 40
    elif change == "labels":
        rows[0]["labels"].append({"name": "factory:allow-self-review"})
    elif change == "new":
        rows.append(pull(2))
    elif change == "closed":
        rows.clear()
    else:
        rows[0]["base_sha"] = "b" * 40
    assert idle.probe("o/r", "runtime-1", rows, memo, 1001)["run_full"]


@pytest.mark.parametrize("content", ["missing", "invalid", "[]", "null", '{}'])
def test_missing_or_corrupt_memo_never_suppresses_work(tmp_path, content):
    memo = tmp_path / "memo"
    if content != "missing":
        memo.write_text(content)
    assert idle.probe("o/r", "runtime-1", [pull()], memo, 1001)["run_full"]


@pytest.mark.parametrize(("repo", "runtime", "now"), [
    ("other/repo", "runtime-1", 1001), ("o/r", "runtime-2", 1001),
    ("o/r", "runtime-1", 999),
])
def test_memo_is_scoped_to_repository_runtime_and_time(tmp_path, repo, runtime, now):
    memo = tmp_path / "memo"
    saved(memo, [pull()])
    assert idle.probe(repo, runtime, [pull()], memo, now)["run_full"]


@pytest.mark.parametrize("pages", [None, [], {}, [None], [[{}]]])
def test_incomplete_inventory_is_an_error_not_idle(monkeypatch, pages):
    monkeypatch.setattr(idle.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=json.dumps(pages),
    ))
    with pytest.raises(ValueError):
        idle.inventory("o/r")


def test_inventory_failure_cannot_publish_an_idle_decision(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(idle.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        idle.inventory("o/r")


def test_pagination_and_repository_metadata_do_not_hide_or_invent_work(monkeypatch):
    rows = [pull(1), pull(2, "factory:ready")]
    monkeypatch.setattr(idle.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=json.dumps([[rows[0]], [rows[1]]]),
    ))
    first = idle.inventory("o/r")
    rows[0]["head"]["repo"] = {"pushed_at": "later"}
    assert idle.inventory("o/r") == first
    assert len(first) == 2
    # A canonical factory branch also counts without the factory label.
    rows[1]["labels"] = [{"name": "factory:ready"}]
    assert len(idle.inventory("o/r")) == 2


def test_workflow_skips_expensive_idle_sweeps_but_keeps_closure_and_reporting():
    path = ROOT / ".github/workflows/factory-ready-merge-drain.yml"
    steps = yaml.safe_load(path.read_text())["jobs"]["merge-ready"]["steps"]
    named = {step.get("name"): step for step in steps}
    gated = (
        "Resolve existing read-only App client ID", "Verify merge drain API budgets",
        "Settle owner self-review exceptions", "Reconcile serialized migration finalization lane",
        "Recover held or missing workflow runs on factory PR heads",
        "Strip stale approved labels and promote formal approvals",
        "Check main health before merging", "Reconcile factory auto-merge requests",
        "Drain exact-head ready factory PRs", "Remember completed merge maintenance",
    )
    probe = named["Check for changed or ready merge work"]
    for name in gated:
        assert "steps.idle_probe.outputs.run_full == 'true'" in named[name]["if"]
        assert steps.index(probe) < steps.index(named[name])
    assert "if" not in named["Close issues of recently merged factory PRs"]
    assert named["Report GitHub CLI request usage"]["if"] == "${{ always() }}"
    assert "always()" not in named["Remember completed merge maintenance"]["if"]
    assert "continue-on-error" not in probe
    assert "factory-review-controller.py" in named["Drain exact-head ready factory PRs"]["run"]
