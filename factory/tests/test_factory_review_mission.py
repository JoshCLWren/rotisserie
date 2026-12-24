"""The review stage gets its own read-only mission, contract first.

Regression: the review lane reused the repair mission ("Resume this PR ... fix
closure-critical defects") and buried the output contract after a large
findings dump. Models repaired the PR, the wrapper discarded those edits, and a
second records-only session had to recover the verdict. These tests prove the
review mission is selected, read-only, contract-first and compact.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tests.shell_split_support import script_text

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


def _run(script: str, tmp_path: Path, *, contract: str = "CONTRACT-STUB") -> str:
    trusted = _trusted_dir(tmp_path, contract=contract)
    env = os.environ.copy()
    env.update(
        {
            "GITHUB_REPOSITORY": "acme/widgets",
            "TRUSTED_REVIEW_CONTROLLER": str(trusted / "factory-review-controller.py"),
            "WORKER": "7",
        }
    )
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

    assert "INDEPENDENT SEMANTIC REVIEW" in output
    assert "READ-ONLY" in output
    assert HEAD in output
    assert "CONTRACT-STUB" in output
    assert "ACCEPTANCE-STUB" in output
    assert "src/widget.py (+3/-1)" in output
    assert "build  pass" in output
    # Source-only: trusted green-CI receipt, no reviewer test/CI/poll/merge work.
    assert "controller verified all required CI passed" in output
    assert "do not run or rerun builds, tests or CI" in output
    assert "do not query or poll check state" in output
    assert "do not assess mergeability, rebase, or merge" in output
    assert "controller-verified receipt; do not re-verify or poll" in output
    assert "approval belongs to the pull request" in output
    assert "Prior review context" in output
    assert "MANDATORY FINAL ANSWER" in output
    # No review starts without an explicit lease verdict; empty labels are not one.
    assert "LEASE PREFLIGHT" in output
    assert "LEASE_VERDICT=clear" in output
    assert "NOT proof that no lease exists" in output
    assert "even when the findings list is empty" in output
    assert "a record only written to a file is never read" in output
    # A review must not receive the repair task or the edit framing.
    assert "Resume this PR" not in output
    assert "fix each OPEN one in code" not in output
    assert "Edit only the assigned target" not in output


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

    assert "read-only" in review
    assert "source-only" in review
    assert "controller verified all required CI passed" in review
    assert "Do not edit repository files" in review
    assert "run focused validation" not in review
    assert "Edit only the assigned target" in repair
    # The one shared edit-lane instruction tells workers to allocate the
    # migration version up front instead of colliding and parking later.
    assert "baste migrations" in repair
    assert "allocation scheme" in repair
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
