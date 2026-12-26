"""Every claim release reaches the store once, against the exact claim that ended."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import factory_release_receipts as receipts
import factory_turso_leases as leases
import pytest
import yaml

from tests import turso_support as support
from tests.workflow_files import own_steps

ROOT = Path(__file__).resolve().parents[1]
CLAIM = ROOT / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
HEAD = "a" * 40


@pytest.fixture(params=support.kinds())
def store(request, tmp_path, monkeypatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as pair:
        yield pair


def held(repo: str, *numbers: int) -> tuple[str, str]:
    worker = support.uncapped_workers(1)[0]
    token = leases.acquire_lease(repo, worker, list(numbers))
    assert token
    return worker, token


def line(worker: str, fields: str) -> str:
    return f"[factory:{worker}][source:opencode-free][model:a/b] FACTORY_RELEASE: {fields}\n"


def test_parse_reads_only_this_workers_own_lines() -> None:
    log = (
        "2026-12-26T21:00:00.1Z " + line("7", "issue-76:1797998270:agent-failed-handoff")
        + line("7", f"pr-12:1797998271:review-agent-failed:sha={HEAD}:stage=factory:review:conflicted=1")
        + line("7", "issue-76:1797998270:agent-failed-handoff")
        + line("17", "issue-77:1797998270:agent-failed-handoff")
        + "the model said " + line("7", "issue-78:1797998270:agent-failed-handoff")
        + line("7", "issue-79:1797998270:agent-failed-handoff extra words")
    )
    assert receipts.parse(log, "7") == [
        receipts.Release("issue", 76, 1797998270, "agent-failed-handoff"),
        receipts.Release("pr", 12, 1797998271, "review-agent-failed", HEAD, "factory:review", True),
    ]


def test_persist_records_only_targets_the_live_claim_holds_and_ignores_repeats(store) -> None:
    _, repo = store
    worker, token = held(repo, 76, 12)
    now = int(time.time())
    releases = [
        receipts.Release("issue", 76, now, "agent-failed-handoff"),
        receipts.Release("pr", 12, now, "review-agent-failed", HEAD, "factory:review", False),
        receipts.Release("issue", 99, now, "agent-failed-handoff"),
    ]
    assert receipts.persist(repo, worker, token, "123", releases) == 2
    assert receipts.persist(repo, worker, token, "123", releases) == 2
    rows = receipts.read(repo, now - 60)
    assert [(r["kind"], r["number"], r["epoch"], r["reason"]) for r in rows] == [
        ("issue", 76, now, "agent-failed-handoff"),
        ("pr", 12, now, "review-agent-failed"),
    ]
    assert (rows[1]["sha"], rows[1]["stage"], rows[1]["conflicted"]) == (HEAD, "factory:review", 0)
    assert (rows[1]["worker"], rows[1]["claim"], rows[1]["run"]) == (worker, token, "123")
    assert [r["number"] for r in receipts.read(repo, now - 60, number=12)] == [12]
    assert receipts.read(repo, now + 60) == []


def test_an_ended_claim_cannot_record_against_its_successor(store) -> None:
    _, repo = store
    worker, token = held(repo, 76)
    assert leases.release_lease(repo, worker, token, "finished")
    _, newer = held(repo, 76)
    release = receipts.Release("issue", 76, int(time.time()), "agent-failed-handoff")
    assert receipts.persist(repo, worker, token, "123", [release]) == 0
    assert receipts.read(repo, 0) == []
    assert leases.worker_claim(repo, worker) == (newer, [76])


def test_a_failed_write_is_raised_and_the_claim_stays(store, monkeypatch) -> None:
    db, repo = store
    worker, token = held(repo, 76)

    def refuse(*_args, **_kwargs):
        raise RuntimeError("write refused")

    release = receipts.Release("issue", 76, int(time.time()), "agent-failed-handoff")
    with monkeypatch.context() as patch:
        patch.setattr(db, "batch", refuse)
        with pytest.raises(RuntimeError, match="write refused"):
            receipts.persist(repo, worker, token, "123", [release])
    assert leases.worker_claim(repo, worker) == (token, [76])


@pytest.mark.parametrize("bad_job", [False, True])
def test_trusted_cleanup_reads_only_the_exact_completed_job(store, monkeypatch, bad_job) -> None:
    _, repo = store
    worker, token = held(repo, 76)
    for key, value in {
        "GITHUB_REPOSITORY": repo,
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "FACTORY_WORKER": worker,
        "FACTORY_ASSIGNMENT": json.dumps({"kind": "issue", "number": 76, "claim_id": token}),
    }.items():
        monkeypatch.setenv(key, value)
    seen: list[str] = []
    job = {
        "name": "rotisserie / run / factory", "status": "completed", "id": 456, "run_id": 123,
        "run_attempt": 1 if bad_job else 2,
    }

    def api(path: str, *, raw: bool = False) -> str:
        seen.append(path)
        if raw:
            return line(worker, f"issue-76:{int(time.time())}:agent-failed-handoff")
        return json.dumps({"total_count": 1, "jobs": [job]})

    monkeypatch.setattr(receipts, "gh_api", api)
    if bad_job:
        with pytest.raises(RuntimeError, match="exact completed factory job"):
            receipts.main()
        assert receipts.read(repo, 0) == [] and len(seen) == 1
        return
    receipts.main()
    assert [r["reason"] for r in receipts.read(repo, 0)] == ["agent-failed-handoff"]
    assert seen == [
        f"repos/{repo}/actions/runs/123/attempts/2/jobs?per_page=100",
        f"repos/{repo}/actions/jobs/456/logs",
    ]


def test_an_unrecorded_release_keeps_the_claim(tmp_path: Path) -> None:
    """The cleanup step stops before the controller release when recording fails."""
    import factory_worker_slots

    workflow = yaml.safe_load(
        (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    )
    release = own_steps(workflow["jobs"]["release_post_session_lease"])[3]
    scripts = tmp_path / ".github/scripts"
    scripts.mkdir(parents=True)
    for name in ("factory_worker_slots.py", "factory_provider_registry.py"):
        (scripts / name).write_text((ROOT / ".github/scripts" / name).read_text())
    (scripts / "factory_release_receipts.py").write_text("raise SystemExit(42)\n")
    (scripts / "factory-work-controller.py").write_text("raise SystemExit(99)\n")
    token = tmp_path / "token"
    token.write_text("test-only")
    result = subprocess.run(
        ["bash", "-c", release["run"]], cwd=tmp_path, capture_output=True, text=True, check=False,
        env={
            **os.environ,
            "FACTORY_WORKER": sorted(slot.worker for slot in factory_worker_slots.slots())[0],
            "GITHUB_RUN_ID": "43455638659",
            "RUNNER_TEMP": str(tmp_path),
            "FACTORY_TURSO_TOKEN_FILE": str(token),
            "FACTORY_ASSIGNMENT": '{"kind":"issue","claim_id":"test-claim"}',
        },
    )
    assert result.returncode == 42 and result.stdout == ""


@pytest.mark.parametrize("assigned", [True, False])
def test_the_worker_logs_the_release_and_never_comments(assigned: bool) -> None:
    """An assigned failed issue leaves its labels to the trusted step."""
    script = """
source "$1"
current_stage() { echo factory:building; }
replace_labels() { echo "relabeled:$*"; }
log() { echo "[factory:7][source:s][model:m] $1"; }
gh() { echo "ERROR gh $*"; }
FACTORY_ASSIGNMENT=$2
release_target 76 factory:building agent-failed-handoff issue
"""
    output = subprocess.check_output(
        ["bash", "-c", script, "_", str(CLAIM), '{"claim_id":"c"}' if assigned else ""], text=True
    )
    [logged] = receipts.parse(output, "7")
    assert (logged.kind, logged.number, logged.reason) == ("issue", 76, "agent-failed-handoff")
    assert "ERROR gh" not in output
    assert ("relabeled:76 factory:unowned factory:building" in output) is not assigned
