"""Fail-closed CI inventories through the existing trusted completion path."""

import pytest

from tests.test_factory_verification_controller import assign, dependent_blocked, env, execute


@pytest.mark.parametrize(
    "fault",
    ["truncated-runs", "missing-run-count", "malformed-run", "truncated-jobs",
     "invalid-job-id", "foreign-run-job", "stale-attempt-job", "malformed-job", "boolean-attempt", "duplicate-job-id", "duplicate-run-id"],
)
def test_incomplete_or_unattributed_ci_cannot_close_verification_child(env, monkeypatch, fault):
    _, _, host, _ = env
    original = host.api

    def api(path, *args, **kwargs):
        response = original(path, *args, **kwargs)
        if path.startswith("actions/workflows/ci.yml/runs?"):
            if fault == "truncated-runs":
                response["total_count"] = 2
            elif fault == "missing-run-count":
                response.pop("total_count")
            elif fault == "duplicate-run-id":
                response["total_count"] = 2
                response["workflow_runs"].append(dict(response["workflow_runs"][0]))
            elif fault == "malformed-run":
                response["total_count"] = 2
                response["workflow_runs"].append({"id": 103})
        elif path == "actions/runs/101/jobs?per_page=100":
            job = response["jobs"][0]
            if fault == "truncated-jobs":
                response["total_count"] = 2
            elif fault == "invalid-job-id":
                job.pop("id")
            elif fault == "foreign-run-job":
                job["run_id"] = 100
            elif fault == "stale-attempt-job":
                job["run_attempt"] = 2
            elif fault == "boolean-attempt":
                job["run_attempt"] = True
            elif fault == "duplicate-job-id":
                response["total_count"] = 2
                response["jobs"].append(dict(job, name="Other job"))
            elif fault == "malformed-job":
                response["total_count"] = 2
                response["jobs"].append(None)
        return response

    monkeypatch.setattr(host, "api", api)
    result = execute(env, assign(env))
    assert result["status"] == "capability-blocked"
    assert host.close_calls == 0 and host.row["state"] == "open"
    assert dependent_blocked(host)
    assert not result["merge_credit"] and not result["deployment_credit"]
