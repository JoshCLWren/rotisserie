"""Run extracted workflow steps against a no-network fixture of trusted inputs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

FACTORY = Path(__file__).resolve().parents[1]
WORKFLOW = FACTORY.parent / ".github/workflows/free-model-factory-run.yml"
SCRIPTS = FACTORY / ".github/scripts"

PREPARE = "Verify original active claim and live target"
RESERVE = "Reserve provider/model pair(s)"
LANE = "Resolve executor slot policy"

FILES = {
    PREPARE: "free-model-factory-validate-assignment.sh",
    RESERVE: "free-model-factory-reserve-models.sh",
    LANE: "free-model-factory-resolve-lane.sh",
}

FAKE_PYTHON = r"""#!/bin/bash
set -eu
printf '%s\n' "$*" >> "$RUNNER_TEMP/calls"
case "$1" in
  */factory-work-controller.py) cat >/dev/null; printf '%s\n' "$VALIDATED";;
  */factory_worker_slots.py) printf '%s\n' "$SLOT";;
  -) cat >/dev/null;;
  */factory_state_operations.py)
    case "$2" in
      export-model-exclusions) echo '{"excluded":[]}';;
      export-candidate-health) echo '{"models":[]}';;
      export-fleet-failover-sources) echo '["opencode-free"]';;
      *) exit 91;;
    esac;;
  */factory_review_model_guard.py) echo '["model-a"]';;
  */factory_self_heal.py) echo '["model-a","model-b"]';;
  */factory_model_reservation.py)
    test "$RESERVATION_RESULT" != fail || exit 9
    printf '%s\n' "$RESERVATION_RESULT";;
  */factory_provider_registry.py) echo '{"configured":true,"reason":"fixture","configure_adapter":true}';;
  *) exit 92;;
esac
"""


def run_fixture(
    tmp_path: Path, step: str, overrides: dict[str, str] | None = None, body: str | None = None
) -> tuple[int, str, str, str, str, str]:
    """Only fake python and a source-only OIDC shim are installed in the fixture."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    scripts = tmp_path / ".github/scripts"
    scripts.mkdir(parents=True)
    for filename in FILES.values():
        (scripts / filename).write_text((SCRIPTS / filename).read_text())
    (scripts / "factory_opencode_go_oidc.sh").write_text("factory_opencode_go_oidc(){ return 1; }\n")
    fake = tmp_path / "python3"
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "RUNNER_TEMP": str(tmp_path), "HOME": str(tmp_path),
        "GITHUB_REPOSITORY": "owner/fixture", "GITHUB_RUN_ID": "42",
        "GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "FACTORY_WORKER": "12", "REQUESTED_WORKER": "12",
        "REQUESTED_MODEL": "auto", "REQUESTED_PROVIDER": "auto",
        "FACTORY_ASSIGNMENT": '{"kind":"issue","claim_id":"fixture-claim"}',
        "VALIDATED": '{"kind":"issue","operator_forced":false,"lease_verdict":"clear"}',
        "SLOT": json.dumps({"worker": "12", "source": "opencode-free", "minute": "3",
                            "scheduler": "fixture", "display_name": "worker"}),
        "EXCLUSIONS_JSON": "{}", "FLEET_SOURCES_JSON": '["opencode-free"]',
        "REVIEW_AUTHORS_JSON": "[]",
        "RESERVATION_RESULT": '{"pairs":[{"mode":"exact","model":"fixture"}]}',
    }
    env.update(overrides or {})
    if body is None:
        data = yaml.safe_load(WORKFLOW.read_text())
        body = next(s["run"] for job in data["jobs"].values() for s in job["steps"] if s.get("name") == step)
    proc = subprocess.run(["/bin/bash", "-c", body], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=10, check=False)

    def read(name: str) -> str:
        p = tmp_path / name
        return p.read_text() if p.is_file() else ""

    return proc.returncode, proc.stdout, proc.stderr, read("output"), read("summary"), read("calls")


def test_free_model_run_only_invokes_extracted_steps() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            body = step.get("run", "")
            assert len(body.splitlines()) <= 50, step.get("name")
            if step.get("name") in FILES:
                assert body == f"bash .github/scripts/{FILES[step['name']]}"


@pytest.mark.parametrize("overrides,expected_code,expected_keys", [
    ({"VALIDATED": '{"kind":"none","detail":"not executable"}'}, 0, {"skip": "true"}),
    ({}, 0, {"exclusions": '{"excluded":[]}', "candidate_health": '{"models":[]}',
              "fleet_sources": '["opencode-free"]', "review_authors": "[]",
              "lease_verdict": "clear"}),
    ({"FACTORY_ASSIGNMENT": '{"kind":"pr","stage":"factory:review","number":7,"claim_id":"fixture-claim"}'},
     0, {"exclusions": '{"excluded":[]}', "candidate_health": '{"models":[]}',
         "fleet_sources": '["opencode-free"]', "review_authors": '["model-a","model-b"]',
         "lease_verdict": "clear"}),
    ({"VALIDATED": '{"kind":"pr","lease_verdict":"clear","review_ci":{"repo":"owner/fixture","pr":7,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","state":"passed"}}'},
     0, {"exclusions": '{"excluded":[]}', "candidate_health": '{"models":[]}',
         "fleet_sources": '["opencode-free"]', "review_authors": "[]",
         "lease_verdict": "clear",
         "review_ci": '{"repo":"owner/fixture","pr":7,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","state":"passed"}'}),
    ({"VALIDATED": '{"kind":"issue","operator_forced":false}'}, 1, {}),
    ({"REQUESTED_PROVIDER":"wrong-source"}, 1, {"lease_verdict": "clear"}),
])
def test_validate_assignment_step(tmp_path: Path, overrides: dict[str,str], expected_code: int,
                                  expected_keys: dict[str,str]) -> None:
    code, stdout, stderr, output, summary, calls = run_fixture(tmp_path, PREPARE, overrides)
    assert code == expected_code, stderr
    assert dict(line.split("=",1) for line in output.splitlines()) == expected_keys
    if "skip" in expected_keys:
        assert "not executable" in stdout and "skip_reason=not executable" in summary
        assert len(calls.splitlines()) == 1


@pytest.mark.parametrize("result,expected", [
    ('{"pairs":[{"mode":"exact","model":"fixture"}]}',
     {"reserved_pairs": '[{"mode":"exact","model":"fixture"}]', "reserved_mode":"exact"}),
    ("fail", {"reserved_pairs": "[]", "reserved_mode":"none"}),
    ('{"invalid":[]}', {"reserved_pairs":"[]", "reserved_mode":"none"}),
])
def test_reserve_pair_outputs(tmp_path: Path, result: str, expected: dict[str,str]) -> None:
    code, stdout, stderr, output, _, calls = run_fixture(tmp_path, RESERVE, {"RESERVATION_RESULT":result})
    assert code == 0, stderr
    assert dict(line.split("=",1) for line in output.splitlines()) == expected
    assert "--claim-id fixture-claim" in calls
    if expected["reserved_mode"] == "none":
        assert "No provider/model pair was reserved" in stdout


@pytest.mark.parametrize("source,overrides,reason", [
    ("opencode-free", {}, "Go-service-account-oidc-unavailable-try-fleet"),
    ("opencode-free", {"REQUESTED_MODEL":"exact"}, "exact-Go-request-requires-valid-OIDC"),
    ("openrouter-free", {}, "catalog-discovery-at-execution"),
    ("omniroute-free", {}, "omniroute-unconfigured"),
    ("fixture-provider", {}, "fixture"),
])
def test_lane_policy_outputs(tmp_path: Path, source: str, overrides: dict[str,str], reason: str) -> None:
    overrides = {**overrides, "SLOT":json.dumps({"worker":"12", "source":source, "minute":"3",
                                                  "scheduler":"fixture","display_name":"worker"})}
    code, _, stderr, output, _, _ = run_fixture(tmp_path, LANE, overrides)
    assert code == 0, stderr
    values = dict(line.split("=",1) for line in output.splitlines())
    assert values["source"] == source and values["reason"] == reason
    assert values["worker"] == "12" and values["branch_suffix"] == source
    assert values["configured"] == (
        "false" if reason in ("exact-Go-request-requires-valid-OIDC", "omniroute-unconfigured") else "true"
    )
