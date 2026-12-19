"""Exercise the adopter's trusted reservation and executor selection without inference."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

FACTORY = Path(__file__).resolve().parents[1]
SCRIPTS = FACTORY / ".github/scripts"
WORKFLOW = FACTORY.parent / ".github/workflows/free-model-factory-run.yml"
sys.path.insert(0, str(SCRIPTS))
from factory_worker_slots import worker_id  # noqa: E402
from tests.shell_split_support import entry_plus_modules, primitives_text

SOURCE = "opencode-free"
MODEL = "sample-offer-free"
RUNTIME = f"opencode-go/{MODEL}"
SIBLING = "another-free-offer"


def _model(price: int | None = 0) -> dict:
    return {
        "type": "chat", "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": {"price": price, "cache": {}}, "output": {"price": 0}}},
    }


def _catalog(price: int | None = 0) -> dict:
    return {"opencode-go": {"models": {MODEL: _model(price), SIBLING: _model()}}}


def _run_step(job: str, name: str, env: dict) -> tuple[subprocess.CompletedProcess, dict]:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
    code = next(step["run"] for step in steps if step.get("name") == name)
    output = Path(env["GITHUB_OUTPUT"])
    output.write_text("")
    proc = subprocess.run(["bash", "-c", code], cwd=FACTORY, env=env, capture_output=True,
                          text=True, timeout=12, check=False)
    return proc, dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)


def _env(tmp_path: Path, catalog: dict, *, until: int | None = None) -> dict:
    now = int(time.time())
    worker = worker_id(SOURCE, 0)
    exclusions = json.dumps({
        SOURCE: [MODEL], "@redline_checked_sources": [SOURCE],
        f"@redline_soft:{SOURCE}": [MODEL],
    })
    boost = {"source": SOURCE, "model": RUNTIME, "until": now + 600 if until is None else until}
    assignment = {"worker": worker, "claim_id": "one", "kind": "issue"}
    if until is None or until > now:
        assignment["redline"] = boost
    sources = json.dumps([SOURCE])
    (tmp_path / "factory-fleet-catalogs.json").write_text(json.dumps({SOURCE: catalog}))
    # Fixture the authenticated catalog transport, not cost/route policy, and refuse all
    # other HTTP endpoints. Never inherit provider tokens, store credentials or CI auth.
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))
    (tmp_path / "sitecustomize.py").write_text(
        "import io, os, urllib.request\n"
        "from pathlib import Path\n"
        "def offline(request, **kw):\n"
        "    assert request.full_url == 'https://opencode.ai/console/api/v1/models'\n"
        "    res = io.BytesIO(Path(os.environ['TEST_GO_CATALOG']).read_bytes())\n"
        "    res.status = 200\n"
        "    return res\n"
        "urllib.request.urlopen = offline\n"
    )
    return {
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1",
        "TEST_GO_CATALOG": str(tmp_path / "catalog.json"), "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "outputs"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "GITHUB_REPOSITORY": "owner/product",
        "GITHUB_RUN_ID": "123", "WORKER": worker, "FACTORY_WORKER": worker,
        "SOURCE": SOURCE, "LANE_BRANCH_SUFFIX": SOURCE, "REQUESTED_PROVIDER": "auto",
        "REQUESTED_MODEL": "auto", "REVIEW_AUTHORS_JSON": "[]",
        "FACTORY_CANDIDATE_HEALTH": '{"models":[]}',
        "FACTORY_STATE_SQLITE": str(tmp_path / "store.sqlite"),
        "FACTORY_ASSIGNMENT": json.dumps(assignment),
        "FACTORY_REPO_VARS": json.dumps({
            "FACTORY_MODEL_CONCURRENCY": "1", "FACTORY_BOOSTED_MODELS": json.dumps([boost]),
        }),
        "EXCLUSIONS_JSON": exclusions, "FACTORY_MODEL_EXCLUSIONS": exclusions,
        "FLEET_SOURCES_JSON": sources, "FACTORY_FLEET_SOURCES": sources,
    }


def _reserve(env: dict) -> list:
    proc, data = _run_step("validate_assignment", "Reserve provider/model pair(s)", env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(data["reserved_pairs"])


def _select(env: dict, pairs: list) -> tuple[subprocess.CompletedProcess, dict]:
    return _run_step("factory", "Select execution candidate at dispatch time", {
        **env, "FACTORY_RESERVED_PAIRS": json.dumps(pairs), "FACTORY_RESERVED_MODE": "exact",
        "OPENCODE_API_KEY": "offline-fixture",
    })


def _launch(env: dict, pairs: list, selected: dict) -> subprocess.CompletedProcess:
    # Execute the real correction entry point, not just the first-attempt loop.
    # Stub OIDC transport and the final inference process only. This intentionally
    # calls the same shell functions the fast-check retry calls after an initial run.
    worker = entry_plus_modules(SCRIPTS / "free-model-factory-worker.sh", "free-model-factory-worker")
    primitives = primitives_text(SCRIPTS / "free-model-factory-worker-primitives.sh")

    def fun(source: str, name: str) -> str:
        match = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", source, re.M | re.S)
        assert match, name
        return match.group(0)

    init = worker.split("FACTORY_REDLINE_ATTEMPT=0", 1)[1].split("factory_verify_redline()", 1)[0]
    shell = """
        set -euo pipefail
        log() { echo "$*"; }
        record_terminal_outcome() { echo "$*"; }
        factory_opencode_go_refresh() { return 0; }
        mark_worker_via_task() { :; }
        factory_review_findings_mission() { :; }
        factory_review_lane() { return 1; }
        trusted_completion_action_line() { return 1; }
        factory_lane_instruction() { :; }
        python3() {
          case "$1" in *factory_duplicate_context.py) return 0;; esac
          command python3 "$@"
        }
        timeout() { echo reached-execution; }
        tee() { cat; }
    """
    shell += "\nFACTORY_REDLINE_ATTEMPT=0" + init + "\n" + fun(worker, "factory_verify_redline")
    shell += "\n" + fun(primitives, "run_agent").replace("run_agent()", "legacy_run_agent()", 1)
    shell += "\n" + fun(worker, "run_agent") + '\nrun_agent pr 42 850\n'
    return subprocess.run(["bash", "-c", shell], cwd=FACTORY, env={
        **env, "FACTORY_RESERVED_PAIRS": json.dumps(pairs), "FACTORY_RESERVED_MODE": "exact",
        "OPENCODE_API_KEY": "offline-fixture", "FACTORY_TRUSTED_FAILOVER_DIR": str(SCRIPTS),
        "FACTORY_FAST_CHECK_FEEDBACK_FILE": str(Path(env["RUNNER_TEMP"]) / "fast-check.log"),
        "EXPECTED_HEAD": "1" * 40, "WORKER_ID": env["FACTORY_WORKER"],
        "ASSIGNED_PR_STAGE": "factory:changes-requested", "SOURCE": selected["source"],
        "MODEL": selected["model"], "RUNTIME_MODEL": selected["used_model"],
    }, capture_output=True, text=True, timeout=8, check=False)


def test_redline_reaches_dispatch_and_refuses_to_stack_or_substitute(tmp_path: Path) -> None:
    env = _env(tmp_path, _catalog())
    pairs = _reserve(env)
    assert [(p["mode"], p["source"], p["runtime_model"]) for p in pairs] == [
        ("exact", SOURCE, RUNTIME)
    ]
    proc, selected = _select(env, pairs)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (selected["source"], selected["used_model"]) == (SOURCE, RUNTIME)
    launch = _launch(env, pairs, selected)
    assert launch.returncode == 0 and "reached-execution" in launch.stdout, launch.stderr
    # A real concurrent SQLite reservation occupies the only slot. Another claim must
    # not silently take the idle same-provider sibling or a wildcard instead.
    second = {**json.loads(env["FACTORY_ASSIGNMENT"]), "claim_id": "two"}
    assert not _reserve({**env, "FACTORY_ASSIGNMENT": json.dumps(second)})


@pytest.mark.parametrize("price", [1, None])
def test_free_offer_must_still_be_free_at_execution(tmp_path: Path, price: int | None) -> None:
    env = _env(tmp_path, _catalog())
    pairs = _reserve(env)
    assert pairs and pairs[0]["runtime_model"] == RUNTIME
    proc, selected = _select(env, pairs)
    assert proc.returncode == 0, proc.stderr
    Path(env["TEST_GO_CATALOG"]).write_text(json.dumps(_catalog(price)))
    launch = _launch(env, pairs, selected)
    assert launch.returncode != 0 and "reached-execution" not in launch.stdout


def test_matching_bare_id_in_sibling_provider_is_not_the_boost(tmp_path: Path) -> None:
    catalog = _catalog(price=1)
    catalog["opencode"] = {"models": {MODEL: _model()}}
    assert not _reserve(_env(tmp_path, catalog))


def test_expired_boost_restores_ordinary_rotation(tmp_path: Path) -> None:
    pairs = _reserve(_env(tmp_path, _catalog(), until=1))
    assert pairs and pairs[0]["runtime_model"] == f"opencode-go/{SIBLING}"


@pytest.mark.parametrize("hard_stop", ["provider-disabled", "account-denied", "model-quota", "unknown"])
def test_no_redline_reservation_under_hard_or_unknown_admission(tmp_path: Path, hard_stop: str) -> None:
    env = _env(tmp_path, _catalog())
    exclusions = json.loads(env["EXCLUSIONS_JSON"])
    if hard_stop == "provider-disabled":
        env["FACTORY_REPO_VARS"] = json.dumps({
            **json.loads(env["FACTORY_REPO_VARS"]), "FACTORY_DISABLED_PROVIDERS": SOURCE,
        })
    elif hard_stop == "account-denied":
        exclusions["@redline_blocked_sources"] = [SOURCE]
    elif hard_stop == "model-quota":
        del exclusions[f"@redline_soft:{SOURCE}"]
    else:
        del exclusions["@redline_checked_sources"]
    env["EXCLUSIONS_JSON"] = env["FACTORY_MODEL_EXCLUSIONS"] = json.dumps(exclusions)
    assert not _reserve(env)


def test_queued_exact_assignment_cannot_fall_back_after_its_boost_expires(tmp_path: Path) -> None:
    env = _env(tmp_path, _catalog(), until=1)
    variables = json.loads(env["FACTORY_REPO_VARS"])
    stale = json.loads(variables["FACTORY_BOOSTED_MODELS"])[0]
    # The queued assignment still contains the original exact redline marker.
    env["FACTORY_ASSIGNMENT"] = json.dumps({**json.loads(env["FACTORY_ASSIGNMENT"]), "redline": stale})
    assert not _reserve(env)


def test_workflow_defaults_and_hidden_agents_share_one_exact_model(tmp_path: Path) -> None:
    # The configuration step receives the runtime and job-level reservation only.
    # Do not lend it the worker step's assignment, source, key or store token.
    env = _env(tmp_path, _catalog())
    pairs = _reserve(env)
    assert len(pairs) == 1 and pairs[0]["redline"] is True
    cfg = tmp_path / ".config/opencode/opencode.json"
    cfg.parent.mkdir(parents=True)
    preserve = {"action": "tool.use", "resource": "shell:git push *", "effect": "deny"}
    cfg.write_text(json.dumps({"agents": {"compaction": {"model": "example/sibling"}},
                               "policies": [preserve]}))
    result, _ = _run_step("factory", "Use the selected model for OpenCode defaults and subagents", {
        key: env[key] for key in ("PATH", "HOME", "GITHUB_OUTPUT", "RUNNER_TEMP")
    } | {"FACTORY_RESERVED_PAIRS": json.dumps(pairs), "RUNTIME_MODEL": RUNTIME})
    assert result.returncode == 0, result.stderr
    config = json.loads(cfg.read_text())
    assert config["model"] == RUNTIME
    assert all(config["agents"][k]["model"] == RUNTIME for k in ("title", "summary", "compaction"))
    assert preserve in config["policies"]
    denied = {(p["action"], p["resource"]) for p in config["policies"] if p["effect"] == "deny"}
    assert {("provider.use", "*"), ("tool.use", "subagent:*"), ("websearch.use", "*")} <= denied
