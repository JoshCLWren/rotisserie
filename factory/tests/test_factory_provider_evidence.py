"""Provider capacity evidence across the fixed-model, dynamic and shell classifiers.

Quota and throttle classes must come from real provider error evidence (a
provider error line, a provider JSON error body or a session that ended on a
rate-limit retry), never from prose, code or tool output in the agent log.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
FIXTURES = ROOT / "tests/fixtures/opencode_logs"
REAL_LOGS = Path("/mnt/extra/josh/local-factory/logs")
sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fixed = _load("provider_evidence_fixed", "classify-fixed-model-run.py")
dynamic = _load("provider_evidence_dynamic", "factory_dynamic_outcome.py")

BASE = (
    "Factory 32 locked: source=omniroute-opencode model=oc/big-pickle "
    "runtime=omniroute/oc/big-pickle minute=:15 scheduler=slot-15 configured=true\n"
)
RED = "\x1b[91m\x1b[1mError: \x1b[0m"
RETRY_ONLY = ["ci6021", "cf6011", "i5435", "pr5342e", "pr5457a"]
CODE_LINES = ["pr5347n", "pr5339b", "splitA"]
CAPACITY = {"provider_throttle", "provider_quota"}
FALSE_POSITIVES = ["pr5460a", "pr5298m", "reconready", "pr6075r"]
MISSING = {"model_unavailable", "model_retired_410"}


def session(body: str, exit_status: int = 1, extra: str = "") -> str:
    worker, source, model = "10001", "generic-gateway", "synthetic/review-model"
    tag = f"[factory:{worker}][source:{source}][model:{model}]"
    return (
        f"Factory {worker} assigned dynamic provider slot: source={source} configured=true\n"
        f"  FACTORY_RUNTIME_MODEL: {source}/{model}\n"
        f"{tag} checked out pr #34 on factory/work\n"
        f"{body}\n{extra}"
        f"{tag} agent exit status {exit_status} for pr #34\n"
    )


def shell_outcome(tmp_path: Path, log_text: str, *, failover_dir: bool = True) -> tuple[str, str]:
    """Run record_agent_failure_outcome on a log and return (class, stderr)."""
    # tmp_path.name is truncated and repeats across xdist workers, so the shared
    # /tmp log path must be keyed by the full per-worker tmp_path instead.
    worker = f"evidence-{hashlib.sha256(str(tmp_path).encode()).hexdigest()[:16]}"
    log = Path(f"/tmp/opencode-factory-{worker}.log")
    outcome = tmp_path / "outcome"
    log.write_text(log_text)
    env_line = f'FACTORY_TRUSTED_FAILOVER_DIR="{SCRIPTS}"\n' if failover_dir else "unset FACTORY_TRUSTED_FAILOVER_DIR\n"
    try:
        result = subprocess.run(
            ["bash", "-c", 'SOURCE=nvidia MODEL=m/x\nWORKER="$1"\nTERMINAL_OUTCOME_FILE="$2"\n'
             + env_line + (SCRIPTS / "factory-worker-outcome.sh").read_text()
             + "\nrecord_agent_failure_outcome 1\n", "_", worker, str(outcome)],
            capture_output=True, text=True, check=False,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin"},
        )
        assert result.returncode == 0, result.stderr
        return outcome.read_text().split("\t")[0], result.stderr
    finally:
        log.unlink(missing_ok=True)


def all_paths(tmp_path: Path, log_text: str) -> dict[str, str]:
    return {
        "fixed": fixed.classify(BASE + log_text + "\nProcess completed with exit code 1\n").outcome_class,
        "dynamic": dynamic.classify(session(log_text))["outcome_class"],
        "shell": shell_outcome(tmp_path, log_text)[0],
    }


# --- retry-only rate-limit endings (real log excerpts) -------------------------

@pytest.mark.parametrize("name", RETRY_ONLY)
def test_retry_only_ending_is_throttle_on_every_path(tmp_path: Path, name: str) -> None:
    text = (FIXTURES / f"retry_only_{name}.log").read_text()
    assert all_paths(tmp_path, text) == {
        "fixed": "provider_throttle", "dynamic": "provider_throttle", "shell": "provider_throttle",
    }


@pytest.mark.parametrize("name", RETRY_ONLY)
@pytest.mark.skipif(not REAL_LOGS.is_dir(), reason="real opencode logs not available")
def test_real_logs_keep_main_throttle_outcome(tmp_path: Path, name: str) -> None:
    path = REAL_LOGS / f"{name}.log"
    if not path.is_file():
        pytest.skip(f"{path} not available")
    text = path.read_text(errors="replace")
    assert fixed.classify(BASE + text).outcome_class == "provider_throttle"
    assert dynamic.classify(session(text))["outcome_class"] == "provider_throttle"


def test_terminal_retry_before_no_change_wrapper_stays_throttle() -> None:
    retry = "! retrying (attempt 7): Rate limit exceeded. Please try again later."
    tag = "[factory:10001][source:generic-gateway][model:synthetic/review-model]"
    log = session(retry, 1, extra=f"{tag} no useful changes for pr #34\n")
    assert dynamic.classify(log)["outcome_class"] == "provider_throttle"


def test_retry_that_recovered_is_not_throttle() -> None:
    log = (
        "! retrying (attempt 2): Rate limit exceeded. Please try again later.\n"
        "I fixed the bug and ran the tests.\n"
    )
    assert fixed.classify(BASE + log).outcome_class != "provider_throttle"


# --- JSON error bodies --------------------------------------------------------

UNTYPED = json.dumps({"error": {"message": "Rate limit exceeded: free-models-per-day", "code": 429}})
NESTED = json.dumps({"type": "error", "error": {"name": "APIError", "data": {
    "message": "Too many things", "statusCode": 429}}})
NESTED_QUOTA = json.dumps({"type": "error", "error": {"name": "APIError", "data": {
    "message": "Free usage limit reached", "statusCode": 429}}})
TYPED = json.dumps({"type": "error", "error": {"message": "Rate limit exceeded"}})


@pytest.mark.parametrize(("body", "expected"), [
    (UNTYPED, "provider_quota"),
    (NESTED, "provider_throttle"),
    (NESTED_QUOTA, "provider_quota"),
    (TYPED, "provider_throttle"),
])
def test_provider_json_error_bodies_classify_on_every_path(tmp_path: Path, body: str, expected: str) -> None:
    assert set(all_paths(tmp_path, body).values()) == {expected}


@pytest.mark.parametrize("body", [
    json.dumps({"type": "tool", "output": "Error: HTTP 429 Too Many Requests"}),
    json.dumps({"type": "text", "text": "free-models-per-day documentation"}),
])
def test_non_error_json_events_are_not_evidence(tmp_path: Path, body: str) -> None:
    assert not CAPACITY & set(all_paths(tmp_path, body).values())


# --- model retirement and absence need provider evidence ----------------------

PROSE = [
    "HTTPException: 404 raised by the route under test",
    "The docs list HTTP 429 and 410 Gone.",
    "assert response.status_code == 404  # 404 Not Found",
    "This model was not found in the fixtures; unknown model ids return HTTP 410.",
]


@pytest.mark.parametrize("line", PROSE)
def test_prose_never_retires_or_hides_a_model(tmp_path: Path, line: str) -> None:
    for path, outcome in all_paths(tmp_path, line).items():
        assert outcome not in MISSING | CAPACITY, (path, outcome)


@pytest.mark.parametrize(("line", "shell_expected"), [
    (RED + "Provider request failed with HTTP 410: gone", "model_retired_410"),
    (RED + "Provider request failed with HTTP 404: not found", "model_unavailable"),
])
def test_provider_error_lines_still_retire_or_hide_a_model(
    tmp_path: Path, line: str, shell_expected: str,
) -> None:
    # Only the trusted shell worker distinguishes a permanent 410 retirement.
    assert all_paths(tmp_path, line) == {
        "fixed": "model_unavailable", "dynamic": "model_unavailable", "shell": shell_expected,
    }


# --- code lines are not provider errors ----------------------------------------

@pytest.mark.parametrize("name", CODE_LINES)
def test_rate_limit_error_code_lines_do_not_throttle(tmp_path: Path, name: str) -> None:
    text = (FIXTURES / f"code_ratelimit_{name}.log").read_text()
    assert not CAPACITY & set(all_paths(tmp_path, text).values())


@pytest.mark.parametrize("line", [
    "AssertionError: expected 429",
    "ComicVineRateLimitError: When the provider is throttled",
    "error handling is documented under HTTP 429",
])
def test_error_class_names_and_prose_are_not_evidence(tmp_path: Path, line: str) -> None:
    assert not CAPACITY & set(all_paths(tmp_path, line).values())


def test_plain_error_line_is_tool_output_once_opencode_colours_its_errors(tmp_path: Path) -> None:
    log = RED + "No changes to apply\nError: HTTP 429 Too Many Requests\n"
    assert not CAPACITY & set(all_paths(tmp_path, log).values())


# --- real provider errors keep working ------------------------------------------

@pytest.mark.parametrize(("line", "expected"), [
    ("Error: Free usage limit reached. Connect a provider or subscribe.", "provider_quota"),
    (RED + "Free usage limit reached. Connect a provider or subscribe.", "provider_quota"),
    ("Error: Rate limit exceeded. Please try again later.", "provider_throttle"),
    (RED + "Provider request failed with HTTP 429: {\"status\":429,\"title\":\"Too Many Requests\"}",
     "provider_throttle"),
    ("Error: Too Many Requests", "provider_throttle"),
    ("AI_APICallError: Rate limit exceeded", "provider_throttle"),
    ("APIError: 429 Too Many Requests", "provider_throttle"),
])
def test_real_provider_errors_still_classify(tmp_path: Path, line: str, expected: str) -> None:
    assert set(all_paths(tmp_path, line).values()) == {expected}


# --- shell fallback when the trusted helper is unavailable ----------------------

@pytest.mark.parametrize("line", ["README: daily usage limit", "! retrying (attempt 3): Rate limit exceeded."])
def test_missing_trusted_helper_never_benches_from_raw_log(tmp_path: Path, line: str) -> None:
    outcome, stderr = shell_outcome(tmp_path, line + "\n", failover_dir=False)
    assert outcome == "unknown_failure"
    assert "provider error extraction unavailable" in stderr


# --- real false positives found by sweeping every local log ---------------------

@pytest.mark.parametrize("name", FALSE_POSITIVES)
def test_dumps_source_and_gh_output_are_not_capacity_or_missing_model(tmp_path: Path, name: str) -> None:
    text = (FIXTURES / f"false_positive_{name}.log").read_text()
    # Plain, and inside a log OpenCode coloured, where only its red errors count.
    coloured = "\x1b[93m\x1b[1m! \x1b[0mretrying (attempt 2): ok\nrecovered\n" + text
    for log in (text, coloured):
        assert not (CAPACITY | MISSING) & set(all_paths(tmp_path, log).values())


def test_real_red_model_unavailable_error_is_missing_on_the_shell_path(tmp_path: Path) -> None:
    text = (FIXTURES / "real_model_unavailable_pr6304.log").read_text()
    assert shell_outcome(tmp_path, text)[0] == "model_unavailable"


def test_indented_status_dump_is_not_evidence_but_a_flush_line_is(tmp_path: Path) -> None:
    assert not CAPACITY & set(all_paths(tmp_path, "  response: {\n    status: 429,\n  }").values())
    assert set(all_paths(tmp_path, "status: 429").values()) == {"provider_throttle"}


def test_wrapper_lookalikes_are_not_trusted_evidence(tmp_path: Path) -> None:
    for line in ("model invocation failed: HTTP 404", "Pinned OmniRoute model is not currently exposed: x"):
        assert not MISSING & set(all_paths(tmp_path, line).values())


@pytest.mark.parametrize("line", [
    "The docs explain model policy rejected requests.",
    "Example checkout failed because the runner environment was missing.",
    "Source fixture: HTTP 503 Service Unavailable",
    "A tool printed: provider error or gateway timeout",
    "Docs mention STREAM_READINESS_TIMEOUT and stream readiness timeout",
    json.dumps({"type": "tool", "output": "Error: HTTP 503 Service Unavailable"}),
    RED + "No changes to apply\nError: HTTP 503 Service Unavailable",
])
def test_shell_noncapacity_prose_does_not_blame_provider_or_environment(tmp_path: Path, line: str) -> None:
    assert shell_outcome(tmp_path, line)[0] == "unknown_failure"


@pytest.mark.parametrize(("line", "expected"), [
    (RED + "HTTP 503 Service Unavailable", "provider_failure"),
    (RED + "stream connection readiness timeout", "provider_failure"),
    ("Error: STREAM_READINESS_TIMEOUT", "provider_failure"),
    (RED + "model policy rejected request", "model_policy_violation"),
    ("Error: no space left on device", "environment_failure"),
])
def test_shell_noncapacity_diagnostic_retains_failure_class(tmp_path: Path, line: str, expected: str) -> None:
    assert shell_outcome(tmp_path, line)[0] == expected


@pytest.mark.parametrize("line", [
    "Error: HTTP 503 Service Unavailable",
    "Error: model policy rejected request",
    "Error: checkout failed",
])
def test_missing_helper_does_not_classify_noncapacity_from_raw_log(tmp_path: Path, line: str) -> None:
    outcome, stderr = shell_outcome(tmp_path, line, failover_dir=False)
    assert outcome == "unknown_failure"
    assert "provider error extraction unavailable" in stderr
