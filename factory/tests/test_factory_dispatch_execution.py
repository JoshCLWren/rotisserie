"""Executable dispatch batch, roster chain, successor and rescue coverage."""

from pathlib import Path

import pytest

from tests.roster_dispatch_source import roster_dispatch_source
from tests.workflow_files import adopter_view, own_steps


WORKFLOW = (
    Path(__file__).resolve().parents[2]
    / ".github"
    / "workflows"
    / "fixed-model-factory-dispatch.yml"
)
SUCCESSOR = WORKFLOW.with_name("fixed-model-factory-roster-successor.yml")


def _run_dispatch_batch(responses: dict[str, str], workers: list[str]) -> list[str]:
    """Execute the workflow's real assignment loop with stubbed controller and gh."""
    import json
    import os
    import subprocess

    script = roster_dispatch_source()
    function = (
        "dispatch_assigned_worker() {"
        + script.split("dispatch_assigned_worker() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    loop = (
        "while IFS= read -r worker; do"
        + script.split("while IFS= read -r worker; do", 1)[1].split(
            "done < <(jq -r '.[]' <<< \"$workers\")", 1
        )[0]
        + "done < <(jq -r '.[]' <<< \"$workers\")\n"
    )
    cases = "\n".join(f"    {w}) printf '%s\\n' '{r}' ;;" for w, r in responses.items())
    stub = f"""
controller=controller.py
dispatched_count=0
dispatch_failures=0
budget_deferred=false
budget_unreadable=false
workers='{json.dumps(workers)}'
GITHUB_REPOSITORY=acme/widgets
GITHUB_RUN_ID=12
python3() {{
  if [[ "$2" == assign ]]; then
    case "$4" in
{cases}
    esac
  fi
}}
gh() {{
  if [[ "$2" == rate_limit ]]; then echo 5000; return 0; fi
  printf 'HTTP/2.0 200 OK\\n\\n{{"workflow_run_id":123,"html_url":"https://github.com/acme/widgets/actions/runs/123"}}\\n'
}}
"""
    result = subprocess.run(
        ["bash", "-c", "set -Eeuo pipefail\n" + stub + function + loop],
        env={**os.environ},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [
        line.split()[1].rstrip(":")
        for line in result.stdout.splitlines()
        if line.startswith("Factory ") and ": accepted shared claim" in line
    ]


def _run_entry_dispatch(tmp_path: Path, response: str, status: int) -> tuple[str, list[str], int]:
    """Exercise the actual dispatcher function with a synthetic POST outcome."""
    import os
    import shlex
    import subprocess

    script = roster_dispatch_source()
    body = script.split("dispatch_assigned_worker() {", 1)[1]
    function = "dispatch_assigned_worker() {" + body.split("\n}", 1)[0] + "\n}\n"
    log = tmp_path / "calls"
    setup = f"""
controller=controller.py
dispatched_count=0
python3() {{
  if [[ "$2" == assign ]]; then
    printf '%s\\n' '{{"kind":"pr","number":5340,"claim_id":"claim-original"}}'
  else
    printf 'python:%s\\n' "$*" >> {shlex.quote(str(log))}
  fi
}}
gh() {{
  printf 'gh:%s\\n' "$*" >> {shlex.quote(str(log))}
  printf '%s\\n' {shlex.quote(response)}
  return {status}
}}
sleep() {{ :; }}
"""
    result = subprocess.run(
        ["bash", "-c", "set -Eeuo pipefail\n" + setup + function + "dispatch_assigned_worker 6"],
        env={**os.environ, "GITHUB_REPOSITORY": "acme/widgets", "GITHUB_RUN_ID": "12"},
        text=True,
        capture_output=True,
        check=False,
    )
    return result.stdout + result.stderr, log.read_text().splitlines(), result.returncode


def test_entry_ambiguous_ack_does_not_retry_or_release(tmp_path: Path) -> None:
    # The POST reached GitHub but the response was lost. A later controller
    # round must encounter the preserved shared lease, not a reoffered target.
    output, calls, status = _run_entry_dispatch(tmp_path, "", 1)
    assert status == 1
    assert sum(call.startswith("gh:") for call in calls) == 1
    assert not any(" release " in call for call in calls)
    assert "claim-original" in output
    assert "unknown" in output.lower()


def test_entry_http_rejection_releases_only_original_claim(tmp_path: Path) -> None:
    output, calls, status = _run_entry_dispatch(tmp_path, "HTTP/2.0 422 Unprocessable Entity", 1)
    assert status == 1
    assert sum(call.startswith("gh:") for call in calls) == 1
    assert "rejected dispatch" in output
    assert any(
        call
        == "python:controller.py release --worker 6 --claim-id claim-original --reason pre-session-abort-run-12"
        for call in calls
    )


def test_entry_accepted_records_claim_without_releasing(tmp_path: Path) -> None:
    output, calls, status = _run_entry_dispatch(
        tmp_path,
        'HTTP/2.0 200 OK\n\n{"workflow_run_id":123,"html_url":"https://github.com/acme/widgets/actions/runs/123"}',
        0,
    )
    assert status == 0
    assert sum(call.startswith("gh:") for call in calls) == 1
    assert "accepted shared claim claim-original" in output
    assert any(
        "note-dispatched --worker 6 --claim-id claim-original --run-id 123" in call
        for call in calls
    )
    assert not any(" release " in call for call in calls)


def test_entry_server_error_is_unknown_and_keeps_claim(tmp_path: Path) -> None:
    output, calls, status = _run_entry_dispatch(tmp_path, "HTTP/2.0 503 Service unavailable", 1)
    assert status == 1 and "unknown" in output.lower()
    assert sum(call.startswith("gh:") for call in calls) == 1
    assert not any(" release " in call for call in calls)
    assert any("factory_active_workers.py forget" in call for call in calls)


def test_entry_204_records_claim_and_defers_run_discovery(tmp_path: Path) -> None:
    output, calls, status = _run_entry_dispatch(tmp_path, "HTTP/2.0 204 No Content", 0)
    assert status == 0 and "accepted shared claim claim-original" in output
    assert sum(call.startswith("gh:") for call in calls) == 1
    assert any(
        "note-dispatched --worker 6 --claim-id claim-original --run-id " in call for call in calls
    )
    assert not any(" release " in call for call in calls)


def test_busy_workers_do_not_end_batch_before_free_workers() -> None:
    """Leased/paused workers say nothing about the pool; later free workers still run."""
    busy = '{"kind": "none", "reason": "worker_unavailable"}'
    work = '{"kind": "pr", "number": 5340, "claim_id": "claim-original"}'
    dispatched = _run_dispatch_batch(
        {"6": busy, "7": busy, "8": busy, "9": busy, "10": work},
        ["6", "7", "8", "9", "10"],
    )
    assert dispatched == ["10"]


@pytest.mark.parametrize("reason", ["budget_low", "budget_exhausted"])
def test_a_refused_budget_ends_the_batch(reason: str) -> None:
    """Trying the next worker would only be refused again and spend more requests."""
    refused = f'{{"kind": "none", "reason": "{reason}"}}'
    work = '{"kind": "pr", "number": 5340, "claim_id": "claim-original"}'
    assert _run_dispatch_batch({"6": refused, "7": work}, ["6", "7"]) == []


def test_unverified_retry_history_ends_the_batch() -> None:
    unavailable = '{"kind":"none","reason":"retry_history_unavailable"}'
    work = '{"kind":"pr","number":5340,"claim_id":"claim-original"}'
    assert _run_dispatch_batch({"6": unavailable, "7": work}, ["6", "7"]) == []
    import yaml

    workflow = yaml.safe_load(adopter_view(WORKFLOW.name))
    chain = next(
        step for step in own_steps(workflow["jobs"]["dispatch"])
        if step.get("id") == "chain"
    )
    assert "steps.dispatch_workers.outputs.retry_history_deferred != 'true'" in chain["if"]


def test_workers_without_work_never_end_the_batch() -> None:
    """Workers that find nothing never stop a later worker from claiming work."""
    empty = '{"kind": "none", "reason": "no_work"}'
    legacy = '{"kind": "none"}'
    work = '{"kind": "pr", "number": 5340, "claim_id": "claim-original"}'
    dispatched = _run_dispatch_batch(
        {"6": empty, "7": legacy, "8": empty, "9": work},
        ["6", "7", "8", "9"],
    )
    assert dispatched == ["9"]


def _run_chain_step(
    tmp_path: Path, gh_body: str = "", check: bool = True, **outputs: str
) -> tuple[str, str]:
    import os
    import subprocess

    import yaml

    workflow = yaml.safe_load(adopter_view(WORKFLOW.name))
    step = next(
        step
        for step in own_steps(workflow["jobs"]["dispatch"])
        if step.get("name") == "Queue roster successor outside assignment lease lock"
    )
    log = tmp_path / "gh.log"
    gh = tmp_path / "gh"
    gh.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log}"\n{gh_body}')
    gh.chmod(0o755)
    (tmp_path / "factory-discovery.json").write_text('{"issues": [], "prs": []}')
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "acme/widgets",
        "DISPATCHED_COUNT": "",
        "DISPATCH_FAILED": "",
        "UNAVAILABLE_COUNT": "",
        "BUDGET_DEFERRED": "false",
        "BUDGET_UNREADABLE": "false",
        "QUOTA_DEFERRED": "",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        **outputs,
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, text=True, capture_output=True, check=check
    )
    return result.stdout, log.read_text() if log.exists() else ""


def test_unavailable_workers_keep_the_roster_chain(tmp_path: Path) -> None:
    out, calls = _run_chain_step(
        tmp_path, DISPATCHED_COUNT="0", DISPATCH_FAILED="false", UNAVAILABLE_COUNT="6"
    )
    assert "worker(s) were unavailable; chaining roster successor" in out
    assert "fixed-model-factory-roster-successor.yml" in calls


def test_a_tick_with_no_unavailable_worker_and_no_work_ends_the_chain(tmp_path: Path) -> None:
    out, calls = _run_chain_step(
        tmp_path, DISPATCHED_COUNT="0", DISPATCH_FAILED="false", UNAVAILABLE_COUNT="0"
    )
    assert "Trustworthy zero-work tick" in out
    assert calls == ""


def test_dispatch_loop_counts_unavailable_workers() -> None:
    workflow = roster_dispatch_source()
    assert "unavailable_count=$(( ${unavailable_count:-0} + 1 ))" in workflow
    assert 'echo "unavailable_count=${unavailable_count}" >> "$GITHUB_OUTPUT"' in workflow


def _run_successor_step(tmp_path: Path, failures: int) -> tuple[int, str, str]:
    import os
    import subprocess

    import yaml

    workflow = yaml.safe_load(adopter_view(SUCCESSOR.name))
    script = own_steps(workflow["jobs"]["wait_and_wake"])[0]["run"]
    log, count = tmp_path / "gh.log", tmp_path / "count"
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" > "{count}"\n'
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'(( n > {failures} )) || {{ echo "HTTP 500" >&2; exit 1; }}\n'
    )
    sleep = tmp_path / "sleep"
    sleep.write_text(
        f'#!/usr/bin/env bash\nprintf "sleep %s\\n" "$*" >> "{tmp_path / "sleep.log"}"\n'
    )
    for tool in (gh, sleep):
        tool.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "acme/widgets",
        "DELAY_SECONDS": "240",
    }
    result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True)
    sleeps = (tmp_path / "sleep.log").read_text() if (tmp_path / "sleep.log").exists() else ""
    return result.returncode, log.read_text(), sleeps


def test_roster_successor_retries_a_transient_dispatch_failure(tmp_path: Path) -> None:
    code, calls, sleeps = _run_successor_step(tmp_path, failures=2)
    assert code == 0
    assert calls.count("workflow run fixed-model-factory-dispatch.yml") == 3
    assert sleeps.split() == ["sleep", "240", "sleep", "15", "sleep", "30"]


def test_roster_successor_keeps_retrying_through_one_quota_reset(tmp_path: Path) -> None:
    code, calls, sleeps = _run_successor_step(tmp_path, failures=10)
    assert code == 0
    assert calls.count("workflow run fixed-model-factory-dispatch.yml") == 11
    assert sleeps.split()[:5] == ["sleep", "240", "sleep", "15", "sleep"]
    assert sleeps.split().count("300") == 7


def test_roster_successor_gives_up_after_sixty_five_minutes(tmp_path: Path) -> None:
    code, calls, sleeps = _run_successor_step(tmp_path, failures=99)
    waits = [int(n) for n in sleeps.split() if n != "sleep"][1:]
    assert code != 0
    assert sum(waits) <= 3900
    assert calls.count("workflow run fixed-model-factory-dispatch.yml") == len(waits) + 1 == 16


def test_successor_timeout_covers_the_longest_delay_and_retry_window() -> None:
    import yaml

    job = yaml.safe_load(adopter_view(SUCCESSOR.name))["jobs"]["wait_and_wake"]
    assert job["timeout-minutes"] * 60 > 3700 + 3900


def test_merge_drain_meters_its_github_calls() -> None:
    import yaml

    steps = yaml.safe_load(
        WORKFLOW.with_name("factory-ready-merge-drain.yml").read_text(encoding="utf-8")
    )["jobs"]["merge-ready"]["steps"]
    names = [step.get("name") for step in steps]
    meter = names.index("Install REST-backed factory GitHub reads")
    assert meter > names.index("Ensure GitHub CLI supports JSON PR checks")
    assert names[-2:] == ["Report GitHub CLI request usage", "Remove the factory store token"]
    assert all(part in steps[meter]["run"] for part in ("rest-shim.sh", "FACTORY_GH_CALL_LOG"))


def test_chain_and_review_wakeup_dispatches_retry() -> None:
    dispatch = adopter_view(WORKFLOW.name)
    wakeup = WORKFLOW.with_name("factory-pr-review-wakeup.yml").read_text(encoding="utf-8")
    assert (
        dispatch.count(
            "dispatch_with_retry gh workflow run fixed-model-factory-roster-successor.yml"
        )
        == 2
    )
    assert "dispatch_with_retry gh workflow run fixed-model-factory-dispatch.yml" in wakeup


def test_dispatcher_chain_retries_successor_dispatch_without_sleeping(tmp_path: Path) -> None:
    count = tmp_path / "count"
    fail_twice = (
        f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" > "{count}"; (( n > 2 ))\n'
    )
    out, calls = _run_chain_step(
        tmp_path, fail_twice, DISPATCHED_COUNT="1", DISPATCH_FAILED="false"
    )
    assert calls.count("workflow run fixed-model-factory-roster-successor.yml") == 3
    assert "attempt 2/3" in out


def test_failed_successor_dispatch_hands_its_delay_to_the_rescue_job(tmp_path: Path) -> None:
    _run_chain_step(
        tmp_path, "exit 1\n", check=False, DISPATCHED_COUNT="1", DISPATCH_FAILED="false"
    )
    assert (tmp_path / "output").read_text() == "rescue_delay=240\n"


def test_queued_successor_needs_no_rescue(tmp_path: Path) -> None:
    _run_chain_step(tmp_path, DISPATCHED_COUNT="1", DISPATCH_FAILED="false")
    assert not (tmp_path / "output").exists()


def _run_rescue_job(tmp_path: Path, failures: int, delay: str = "240") -> tuple[int, str, str]:
    import os
    import subprocess

    import yaml

    workflow = yaml.safe_load(adopter_view(WORKFLOW.name))
    job = workflow["jobs"]["chain_rescue"]
    assert job["needs"] == "dispatch"
    assert "concurrency" not in job
    script = own_steps(job)[0]["run"]
    count, log = tmp_path / "count", tmp_path / "gh.log"
    gh, sleep = tmp_path / "gh", tmp_path / "sleep"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" > "{count}"\n'
        f'printf "%s\\n" "$*" >> "{log}"\n(( n > {failures} ))\n'
    )
    sleep.write_text(f'#!/usr/bin/env bash\nprintf "%s " "$*" >> "{tmp_path / "sleeps"}"\n')
    for tool in (gh, sleep):
        tool.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "acme/widgets",
        "RESCUE_DELAY": delay,
    }
    result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True)
    sleeps = (tmp_path / "sleeps").read_text() if (tmp_path / "sleeps").exists() else ""
    return result.returncode, log.read_text() if log.exists() else "", sleeps


def test_rescue_job_backs_off_until_the_successor_is_queued(tmp_path: Path) -> None:
    code, calls, sleeps = _run_rescue_job(tmp_path, failures=2)
    assert code == 0
    assert calls.count("workflow run fixed-model-factory-roster-successor.yml") == 3
    assert "-f delay_seconds=240" in calls
    assert sleeps.split() == ["15", "30", "60"]


def test_rescue_job_gives_up_after_four_attempts(tmp_path: Path) -> None:
    code, calls, _ = _run_rescue_job(tmp_path, failures=9)
    assert code != 0
    assert calls.count("workflow run") == 4


def test_rescue_job_rejects_an_out_of_range_delay(tmp_path: Path) -> None:
    code, calls, _ = _run_rescue_job(tmp_path, failures=0, delay="9999")
    assert code != 0
    assert calls == ""


def test_adopters_without_a_store_or_push_token_can_run() -> None:
    import yaml

    workflow = yaml.safe_load(adopter_view(WORKFLOW.name))
    dispatch = workflow["jobs"]["dispatch"]
    assert "secrets.FACTORY_TURSO_URL != ''" in workflow["env"]["FACTORY_STATE_REQUIRED"]
    init = next(s for s in own_steps(dispatch) if s.get("name") == "Initialize the factory store")
    assert init["run"].index("skipping its bootstrap") < init["run"].index("bootstrap --repo")
    run = WORKFLOW.with_name("free-model-factory-run.yml").read_text(encoding="utf-8")
    assert "PR_REBASE_TOKEN: ${{ secrets.PR_REBASE_TOKEN || github.token }}" in run
    assert "token: ${{ secrets.PR_REBASE_TOKEN || github.token }}" in run
    on = yaml.safe_load(run).get(True) or yaml.safe_load(run)["on"]
    assert on["workflow_call"]["secrets"]["PR_REBASE_TOKEN"]["required"] is False
