"""Trusted cleanup and retry counting use one exact failed-handoff receipt."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import factory_failed_handoff_receipts as receipts
import factory_turso_events as events
import factory_turso_leases as leases
import factory_work_policy as policy
import pytest
import yaml
from factory_work_policy_base import MARKER_PREFIX

from tests import turso_support as support
from tests.workflow_files import own_steps


@pytest.fixture
def store(tmp_path, monkeypatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as pair:
        yield pair


def claim(store):
    db, repo = store
    worker = support.uncapped_workers(1)[0]
    token = leases.acquire_lease(repo, worker, [76])
    assert token
    events.record_lifecycle(repo, "123", worker, "started", token)
    return db, repo, worker, token


def test_failed_comment_still_counts_once_and_marker_is_deduplicated(store):
    db, repo, worker, token = claim(store)
    now = int(time.time())
    receipts.persist(repo, worker, token, "123", 76, now)
    receipts.persist(repo, worker, token, "123", 76, now)
    records = receipts.read(repo, now - 60)
    assert (
        len(
            policy.parse_no_diff_attempts_from_comments([], now_epoch=now, durable_failures=records)
        )
        == 1
    )
    marker = {
        "author_association": "OWNER",
        "body": (
            f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-76:{worker}:{now}:"
            f"agent-failed-handoff:claim={token} -->"
        ),
    }
    assert (
        len(
            policy.parse_no_diff_attempts_from_comments(
                [marker], now_epoch=now, durable_failures=records
            )
        )
        == 1
    )
    assert leases.worker_claim(repo, worker) == (token, [76])


def test_retirement_applies_to_both_receipt_and_comment(store):
    _, repo, worker, token = claim(store)
    now = int(time.time())
    receipts.persist(repo, worker, token, "123", 76, now - 2)
    record = receipts.read(repo, now - 60)
    reset = {
        "author_association": "OWNER",
        "body": (
            f"<!-- {MARKER_PREFIX}-factory-no-progress-retired-v1:issue-76:pr-11:"
            f"sha-{'a' * 40}:epoch-{now - 1} -->"
        ),
    }
    assert not policy.parse_no_diff_attempts_from_comments(
        [reset], now_epoch=now, durable_failures=record
    )


def test_failed_receipt_write_retains_claim(store, monkeypatch):
    db, repo, worker, token = claim(store)

    def refuse(*args, **kwargs):
        raise RuntimeError("write refused")

    with monkeypatch.context() as patch:
        patch.setattr(db, "batch", refuse)
        with pytest.raises(RuntimeError, match="write refused"):
            receipts.persist(repo, worker, token, "123", 76)
    assert leases.worker_claim(repo, worker) == (token, [76])


def test_successor_cannot_receive_old_run_receipt(store):
    db, repo, worker, token = claim(store)
    assert leases.release_lease(repo, worker, token, "finished")
    newer = leases.acquire_lease(repo, worker, [76])
    assert newer and newer != token
    with pytest.raises(RuntimeError, match="receipt"):
        receipts.persist(repo, worker, token, "123", 76)
    assert leases.worker_claim(repo, worker) == (newer, [76])


def test_provider_outage_does_not_count(store):
    db, repo, worker, token = claim(store)
    tag = f"[factory:{worker}][source:opencode-free][model:a/b] "
    log = (
        f"Factory {worker} assigned dynamic provider slot: "
        "source=opencode-free configured=true\n"
        f"{tag}checked out issue #76 on factory/work at {'a' * 40}\n"
        f"{tag}agent exit status 1 for issue #76\n"
        f"{tag}FACTORY_TERMINAL_OUTCOME: class=provider_quota detail=provider refused\n"
        f"{tag}issue #76 agent failed without persisted changes; "
        "releasing the lease (non-attributable-failure-handoff)\n"
    )
    receipts.record_for_log(repo, worker, token, "123", 76, log)
    assert receipts.read(repo, 0) == []


def test_actual_attributable_log_creates_receipt(store):
    _, repo, worker, token = claim(store)
    tag = f"[factory:{worker}][source:opencode-free][model:a/b] "
    log = (
        f"Factory {worker} assigned dynamic provider slot: "
        "source=opencode-free configured=true\n"
        f"{tag}checked out issue #76 on factory/work at {'a' * 40}\n"
        f"{tag}agent exit status 1 for issue #76\n"
        f"{tag}FACTORY_TERMINAL_OUTCOME: class=unknown_failure detail=failed\n"
        f"{tag}issue #76 agent failed without persisted changes; "
        "releasing the lease (agent-failed-handoff)\n"
        f"{tag}FACTORY_FAILED_ISSUE_HANDOFF: claim={token} issue=76 epoch={int(time.time())}\n"
    )
    receipts.record_for_log(repo, worker, token, "123", 76, log)
    assert len(receipts.read(repo, 0)) == 1


@pytest.mark.parametrize("accepted", [False, True])
def test_token_bound_worker_never_releases_failed_issue_labels(accepted):
    import subprocess
    from pathlib import Path

    script = """
source "$1"
current_stage() { echo factory:building; }
replace_labels() { echo "ERROR: premature release"; }
log() { echo "$*"; }
gh() { echo "$*"; test "$accepted" = yes; }
FACTORY_MARKER_PREFIX=widgets WORKER_ID=test
FACTORY_ASSIGNMENT='{"claim_id":"a1234567-1234-1234-1234-123456789012"}'
accepted=$2
release_target 76 factory:building agent-failed-handoff issue
echo "result:$?"
"""
    path = (
        Path(__file__).resolve().parents[1]
        / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
    )
    result = subprocess.check_output(
        ["bash", "-c", script, "_", str(path), "yes" if accepted else "no"], text=True
    )
    assert "ERROR: premature release" not in result
    assert (
        "FACTORY_FAILED_ISSUE_HANDOFF: claim=a1234567-1234-1234-1234-123456789012 issue=76"
        in result
    )
    assert result.strip().endswith("result:0" if accepted else "result:1")


@pytest.mark.parametrize("bad_job", [False, True])
def test_trusted_cleanup_reads_exact_completed_attempt_and_never_uses_wrong_job(
    store, monkeypatch, bad_job
):
    import json

    _, repo, worker, token = claim(store)
    for key, value in {
        "GITHUB_REPOSITORY": repo,
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "FACTORY_WORKER": worker,
        "FACTORY_ASSIGNMENT": json.dumps({"kind": "issue", "number": 76, "claim_id": token}),
    }.items():
        monkeypatch.setenv(key, value)
    seen = []

    def api(path, *, raw=False):
        seen.append(path)
        if not raw:
            return json.dumps(
                {
                    "total_count": 1,
                    "jobs": [
                        {
                            "name": "rotisserie / run / factory",
                            "status": "completed",
                            "id": 456,
                            "run_id": 123,
                            "run_attempt": 1 if bad_job else 2,
                        }
                    ],
                }
            )
        tag = f"[factory:{worker}][source:opencode-free][model:a/b] "
        return (
            f"Factory {worker} assigned dynamic provider slot: "
            "source=opencode-free configured=true\n"
            f"{tag}checked out issue #76 on factory/work at {'a' * 40}\n"
            f"{tag}agent exit status 1 for issue #76\n"
            f"{tag}FACTORY_TERMINAL_OUTCOME: class=unknown_failure detail=failed\n"
            f"{tag}issue #76 agent failed without persisted changes; "
            "releasing the lease (agent-failed-handoff)\n"
            f"{tag}FACTORY_FAILED_ISSUE_HANDOFF: claim={token} issue=76 epoch={int(time.time())}\n"
        )

    monkeypatch.setattr(receipts, "gh_api", api)
    if bad_job:
        with pytest.raises(RuntimeError, match="exact completed factory job"):
            receipts.main()
        assert receipts.read(repo, 0) == []
        assert len(seen) == 1
    else:
        receipts.main()
        assert len(receipts.read(repo, 0)) == 1
        assert seen == [
            f"repos/{repo}/actions/runs/123/attempts/2/jobs?per_page=100",
            f"repos/{repo}/actions/jobs/456/logs",
        ]


def test_post_session_failed_receipt_prevents_release(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    )
    release = own_steps(workflow["jobs"]["release_post_session_lease"])[3]
    scripts = tmp_path / ".github/scripts"
    scripts.mkdir(parents=True)
    for name in ("factory_worker_slots.py", "factory_provider_registry.py"):
        (scripts / name).write_text((root / ".github/scripts" / name).read_text())
    (scripts / "factory_failed_handoff_receipts.py").write_text("raise SystemExit(42)\n")
    (scripts / "factory-work-controller.py").write_text("raise SystemExit(99)\n")
    import factory_worker_slots

    worker = sorted(slot.worker for slot in factory_worker_slots.slots())[0]
    dsn = tmp_path / "restricted-dsn"
    dsn.write_text("test-only-connection")
    result = subprocess.run(
        ["bash", "-c", release["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "FACTORY_WORKER": worker,
            "GITHUB_RUN_ID": "43455638659",
            "RUNNER_TEMP": str(tmp_path),
            "FACTORY_TURSO_TOKEN_FILE": str(dsn),
            "FACTORY_ASSIGNMENT": '{"kind":"issue","claim_id":"test-claim"}',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 42
    assert result.stdout == ""
    assert not (tmp_path / "review-release.json").exists()
