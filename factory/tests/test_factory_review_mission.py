"""The review stage gets its own read-only mission, contract first.

Regression: the review lane reused the repair mission ("Resume this PR ... fix
closure-critical defects") and buried the output contract after a large
findings dump. Models repaired the PR, the wrapper discarded those edits, and a
second records-only session had to recover the verdict. These tests prove the
review mission is selected, read-only, contract-first and compact.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from tests.shell_split_support import script_text

# Brief wording is not the contract; the instructions are. Assert meaning
# markers so a rename or rephrase does not break these tests. Exact text
# stays only where a machine parses it: lease verdicts, terminal markers,
# labels, and the reviewed head SHA.
CONCEPTS = {
    "independent_review": r"independent[^.]{0,40}\breview\b",
    "read_only": r"\b(read-only|source-only)\b",
    "trusted_green_ci": (
        r"(controller|coordinator)[^.]{0,60}\b(verified|confirmed)\b"
        r"[^.]{0,60}\bCI\b[^.]{0,30}\bpass"
    ),
    "no_run_tests_or_ci": (
        r"do not[^.]{0,80}\b(run|rerun)\b[^.]{0,40}\b(tests?|CI|builds?)\b"
    ),
    "no_poll_checks": r"do not[^.]{0,60}\b(query|poll)\b[^.]{0,40}\bcheck",
    "no_merge_work": (
        r"do not[^.]{0,80}\b(mergeability|rebase|merge)\b"
    ),
    "ci_receipt_not_a_task": (
        r"\breceipt\b[^.]{0,80}\b(do not|not a task|never)\b"
        r"[^.]{0,40}\b(re-verify|poll)"
    ),
    "approval_belongs_to_pr": r"approval belongs to the (pull request|PR)\b",
    "prior_review_context": r"prior review",
    "final_answer_required": r"(mandatory|required)[^.]{0,30}final answer",
    "lease_preflight": r"lease preflight",
    "lease_not_proof": r"not proof[^.]{0,40}\blease\b",
    "empty_findings_still_verdict": r"findings list is empty|no findings",
    "file_record_never_read": (
        r"(record|verdict)[^.]{0,60}\b(file|only written)\b"
        r"[^.]{0,40}\bnever read\b"
    ),
    "no_edit": r"do not[^.]{0,40}\bedit\b",
    "edit_assigned_target": r"\bedit only\b[^.]{0,40}\bassigned\b",
    "migration_allocation": r"migration[^.]{0,120}\ballocation\b",
    "repair_instruction": r"\b(resume this|fix each|edit only)\b",
}


def assert_concept(text: str, name: str) -> None:
    assert re.search(CONCEPTS[name], text, re.IGNORECASE), (
        f"missing brief concept: {name}"
    )


def assert_no_concept(text: str, name: str) -> None:
    assert not re.search(CONCEPTS[name], text, re.IGNORECASE), (
        f"brief must not carry concept: {name}"
    )

ROOT = Path(__file__).resolve().parents[1]
MISSION = ROOT / ".github" / "scripts" / "factory-review-mission.sh"
WORKERS = (
    ROOT / ".github" / "scripts" / "free-model-factory-worker.sh",
    ROOT / ".github" / "scripts" / "free-model-factory-worker-primitives.sh",
    ROOT / ".github" / "scripts" / "nvidia-factory-worker.sh",
    ROOT / ".github" / "scripts" / "omniroute-factory-worker.sh",
)
HEAD = "a" * 40
PR_JSON = (
    '{"title":"Add the widget reducer","body":"Closes #9.\\n\\nWidget work.",'
    '"baseRefName":"main","files":[{"path":"src/widget.py","additions":3,"deletions":1}]}'
)

def _trusted_dir(tmp_path: Path, *, contract: str = "CONTRACT-STUB") -> Path:
    """A staged trusted directory with the reviewer policy scripts."""
    trusted = tmp_path / "trusted"
    trusted.mkdir(exist_ok=True)
    controller = trusted / "factory-review-controller.py"
    controller.write_text("", encoding="utf-8")
    findings = trusted / "factory_review_findings.py"
    findings.write_text(
        "import sys\n"
        "if sys.argv[1] == 'mission':\n"
        f"    print({contract!r})\n",
        encoding="utf-8",
    )
    return trusted


def _run(
    script: str, tmp_path: Path, *, contract: str = "CONTRACT-STUB",
    extra_env: dict[str, str] | None = None,
) -> str:
    trusted = _trusted_dir(tmp_path, contract=contract)
    env = os.environ.copy()
    env.pop("FACTORY_TRUSTED_LEASE_VERDICT", None)
    env.update(
        {
            "GITHUB_REPOSITORY": "acme/widgets",
            "TRUSTED_REVIEW_CONTROLLER": str(trusted / "factory-review-controller.py"),
            "WORKER": "7",
        }
    )
    env.update(extra_env or {})
    completed = subprocess.run(
        ["bash", "-c", f'source "{MISSION}"\n{script}'],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"source failed (exit {completed.returncode}): "
            f"stdout={completed.stdout!r} stderr={completed.stderr!r}"
        )
    return completed.stdout


def _gh_stub() -> str:
    return f"""
gh() {{
  if [[ "$1" == pr && "$2" == view ]]; then
    printf '%s\\n' '{PR_JSON}'
    return 0
  fi
  if [[ "$1" == pr && "$2" == checks ]]; then
    printf '%s\\n' 'build  pass  1m'
    return 0
  fi
  return 0
}}
"""


def test_review_mission_is_read_only_contract_first_and_compact(tmp_path: Path) -> None:
    output = _run(
        _gh_stub()
        + 'factory_issue_acceptance_mission() { printf "ACCEPTANCE-STUB"; }\n'
        + f'factory_review_mission_text 42 "{HEAD}"',
        tmp_path,
    )

    assert_concept(output, "independent_review")
    assert_concept(output, "read_only")
    # Exact: the reviewed head and stubbed contract/acceptance are data the
    # mission must carry verbatim, not wording.
    assert HEAD in output
    assert "CONTRACT-STUB" in output
    assert "ACCEPTANCE-STUB" in output
    assert "src/widget.py (+3/-1)" in output
    assert "build  pass" in output
    # Source-only: trusted green-CI receipt, no reviewer test/CI/poll/merge work.
    assert_concept(output, "trusted_green_ci")
    assert_concept(output, "no_run_tests_or_ci")
    assert_concept(output, "no_poll_checks")
    assert_concept(output, "no_merge_work")
    assert_concept(output, "ci_receipt_not_a_task")
    assert_concept(output, "approval_belongs_to_pr")
    assert_concept(output, "prior_review_context")
    assert_concept(output, "final_answer_required")
    # No review starts without an explicit lease verdict; empty labels are not one.
    assert_concept(output, "lease_preflight")
    assert "LEASE_VERDICT=clear" in output  # exact: machine-parsed marker
    assert_concept(output, "lease_not_proof")
    assert_concept(output, "empty_findings_still_verdict")
    assert_concept(output, "file_record_never_read")
    # A review must not receive the repair task or the edit framing.
    assert_no_concept(output, "repair_instruction")


def test_review_mission_consumes_trusted_lease_verdict_without_calling_store(tmp_path: Path) -> None:
    clear = _run(
        _gh_stub()
        + 'factory_issue_acceptance_mission() { printf "ACCEPTANCE-STUB"; }\n'
        + f'factory_review_mission_text 42 "{HEAD}"',
        tmp_path,
        extra_env={"FACTORY_TRUSTED_LEASE_VERDICT": "clear"},
    )
    assert "LEASE_VERDICT=clear" in clear
    assert "Do not run `baste leases --via github --verdict` or query the store yourself" in clear
    held = _run(
        _gh_stub()
        + 'factory_issue_acceptance_mission() { printf "ACCEPTANCE-STUB"; }\n'
        + f'factory_review_mission_text 42 "{HEAD}"',
        tmp_path,
        extra_env={"FACTORY_TRUSTED_LEASE_VERDICT": "held-by-worker-4"},
    )
    assert "LEASE_VERDICT=held-by-worker-4" in held
    missing = _run(
        _gh_stub()
        + 'factory_issue_acceptance_mission() { printf "ACCEPTANCE-STUB"; }\n'
        + f'factory_review_mission_text 42 "{HEAD}"',
        tmp_path,
    )
    assert "LEASE_VERDICT=unavailable-with-evidence-missing-trusted-verdict" in missing


def test_review_mission_fails_closed_without_the_trusted_contract(tmp_path: Path) -> None:
    output = _run(
        _gh_stub()
        + 'factory_issue_acceptance_mission() { printf "ACCEPTANCE-STUB"; }\n'
        + f'factory_review_mission_text 42 "{HEAD}"',
        tmp_path,
        contract="",
    )

    assert "REVIEW OUTPUT CONTRACT UNAVAILABLE" in output


def test_lane_instruction_is_read_only_only_for_review(tmp_path: Path) -> None:
    review = _run('factory_lane_instruction factory:review', tmp_path)
    repair = _run('factory_lane_instruction factory:changes-requested', tmp_path)

    assert_concept(review, "read_only")
    assert_concept(review, "trusted_green_ci")
    assert_concept(review, "no_edit")
    assert_no_concept(review, "edit_assigned_target")
    assert_concept(repair, "edit_assigned_target")
    # The one shared edit-lane instruction tells workers to allocate the
    # migration version up front instead of colliding and parking later.
    # The baste command name is exact: it is a command, not wording.
    assert "baste migrations" in repair
    assert_concept(repair, "migration_allocation")
    assert "baste migrations" not in review


def test_every_worker_selects_the_review_mission_and_instruction() -> None:
    for worker in WORKERS:
        source = script_text(worker)
        assert (
            'factory_review_lane "${ASSIGNED_PR_STAGE:-}" && '
            'mission="$(factory_review_mission_text'
        ) in source, worker.name
        assert '$(factory_lane_instruction "${ASSIGNED_PR_STAGE:-}")' in source, worker.name
    # The shared primitives own the startup source; nvidia/omniroute source it
    # directly. free-model-factory-worker.sh gets the functions through the
    # primitives it sources at line 78.
    for worker in (
        ROOT / ".github" / "scripts" / "free-model-factory-worker-primitives.sh",
        ROOT / ".github" / "scripts" / "nvidia-factory-worker.sh",
        ROOT / ".github" / "scripts" / "omniroute-factory-worker.sh",
    ):
        assert "factory-review-mission.sh" in script_text(worker), worker.name


def test_review_mission_uses_only_trusted_policy_scripts() -> None:
    source = MISSION.read_text(encoding="utf-8")
    assert 'trusted_dir="$(dirname "${TRUSTED_REVIEW_CONTROLLER:-.github/scripts/x}")"' in source
    assert '"$trusted_dir/factory_review_findings.py" mission' in source
    assert "factory_issue_acceptance_mission" in source
    # Read-only: no edit, commit, push, or label command in the mission builder.
    for forbidden in ("git commit", "git push", "gh api --method PUT", "gh pr edit"):
        assert forbidden not in source


def test_reviewer_is_told_why_the_required_check_is_absent(tmp_path: Path) -> None:
    trusted = _trusted_dir(tmp_path)
    (trusted / "factory_quick_checks.py").write_text(
        "import sys\nprint('PICKED-NOTE', *sys.argv[1:])\n", encoding="utf-8"
    )
    acceptance = "factory_issue_acceptance_mission() { :; }\n"
    mission = f'{acceptance}factory_review_mission_text 42 "{HEAD}"'
    no_checks = _gh_stub().replace("printf '%s\\n' 'build  pass  1m'", ":")

    assert "PICKED-NOTE review-note --pr 42" in _run(no_checks + mission, tmp_path)
    assert "PICKED-NOTE" not in _run(_gh_stub() + mission, tmp_path)
