"""READY semantic recovery: the first-pass log the trusted controller reads must end up approvable."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import factory_review_findings as findings
import pytest
from pytest import MonkeyPatch
from tests.test_factory_line_review import FILES, FakeGitHub, review, wire
from tests.test_factory_review_gate import REVIEWED_HEAD

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
HELPER = SCRIPTS / "factory-semantic-verdict.sh"
CONTROLLER = SCRIPTS / "factory-review-controller.py"
ACCEPTANCE = (
    'FACTORY_ACCEPTANCE_V1={"issue":7,"head":"' + REVIEWED_HEAD + '","issue_digest":"d",'
    '"items":[{"id":"A1","status":"pass","file":"app/run.py","evidence":"e","test":"t"}]}'
)
CLEAN = findings.PREFIX + json.dumps({"head": REVIEWED_HEAD, "findings": [], "blockers": []})
BLOCKER = findings.PREFIX + json.dumps(
    {
        "head": REVIEWED_HEAD,
        "findings": [],
        "blockers": [{"reason": "acceptance-unmet", "body": "missing", "fix": "add it"}],
    }
)
READY, NOT_READY, BLOCKED = "FACTORY_GATE_READY", "FACTORY_GATE_NOT_READY", "FACTORY_GATE_BLOCKED"


def recover(tmp_path: Path, primary: str, recovery: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the real factory_recovery_verdict against a fake gh listing the changed files."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\ncat <<'JSON'\n" + json.dumps([FILES]) + "\nJSON\n")
    gh.chmod(0o755)
    (tmp_path / "primary.log").write_text(primary)
    (tmp_path / "recovery.log").write_text(recovery)
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"source {HELPER!s}; factory_recovery_verdict {tmp_path}/primary.log "
            f"{tmp_path}/recovery.log 7 {REVIEWED_HEAD} {CONTROLLER} "
            f"{SCRIPTS}/factory_issue_acceptance.py ''",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "acme/widgets",
            "TRUSTED_REVIEW_CONTROLLER": str(CONTROLLER),
        },
    )
    return result, (tmp_path / "primary.log").read_text()


def gate_verdict(tmp_path: Path, log_text: str) -> dict[str, Any]:
    """The trusted findings check, run on the first-pass log exactly as the controller does."""
    log = tmp_path / "gate.log"
    log.write_text(log_text)
    files = tmp_path / "files.json"
    files.write_text(json.dumps([FILES]))
    out = subprocess.run(
        ["python3", str(SCRIPTS / "factory_review_findings.py"), "check", "--log", str(log),
         "--head", REVIEWED_HEAD, "--files", str(files)],
        text=True, capture_output=True, check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)  # type: ignore[no-any-return]


def assert_controller_approves(monkeypatch: MonkeyPatch, first_pass_log: str) -> None:
    module, transitions, _posted = wire(monkeypatch, first_pass_log, FakeGitHub())
    result = review(module, "approve")
    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"


def test_ready_without_record_recovers_and_the_controller_approves(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """The #6387/#6451 shape: first pass READY + acceptance, no findings record."""
    result, primary = recover(
        tmp_path, f"{ACCEPTANCE}\n{READY}\n", f"{CLEAN}\n{ACCEPTANCE}\n{READY}\n"
    )
    assert result.stdout.strip() == "approve", result.stderr
    assert gate_verdict(tmp_path, primary)["verdict"] == "approve"
    assert_controller_approves(monkeypatch, primary)


def test_ready_with_record_but_no_acceptance_recovers_and_the_controller_approves(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    result, primary = recover(tmp_path, f"{CLEAN}\n{READY}\n", f"{ACCEPTANCE}\n{READY}\n")
    assert result.stdout.strip() == "approve", result.stderr
    assert "FACTORY_ACCEPTANCE_V1=" in primary
    assert gate_verdict(tmp_path, primary)["verdict"] == "approve"
    assert_controller_approves(monkeypatch, primary)


@pytest.mark.parametrize("marker", [NOT_READY, BLOCKED, "FACTORY_GATE_REJECT"])
def test_recovery_cannot_approve_over_a_first_pass_that_was_not_ready(
    tmp_path: Path, marker: str
) -> None:
    for first, recovery in (
        (f"{CLEAN}\n{marker}\n", f"{ACCEPTANCE}\n{READY}\n"),
        (f"{ACCEPTANCE}\n{marker}\n", f"{CLEAN}\n{ACCEPTANCE}\n{READY}\n"),
    ):
        case = tmp_path / str(abs(hash(first)))
        case.mkdir()
        result, primary = recover(case, first, recovery)
        assert result.stdout.strip() == ""
        assert result.returncode != 0
        assert primary == first


def test_recovery_that_is_not_ready_cannot_approve_a_ready_first_pass(tmp_path: Path) -> None:
    result, _ = recover(tmp_path, f"{ACCEPTANCE}\n{READY}\n", f"{CLEAN}\n{BLOCKED}\n")
    assert result.stdout.strip() == ""


def test_no_record_anywhere_fails_closed(tmp_path: Path) -> None:
    result, primary = recover(tmp_path, f"{ACCEPTANCE}\n{READY}\n", f"{ACCEPTANCE}\n{READY}\n")
    assert result.stdout.strip() == ""
    assert result.returncode != 0
    assert findings.PREFIX not in primary


def test_recovery_never_overwrites_a_malformed_first_pass_record(tmp_path: Path) -> None:
    first = f"{findings.PREFIX}{{not json\n{ACCEPTANCE}\n{READY}\n"
    result, primary = recover(tmp_path, first, f"{CLEAN}\n{ACCEPTANCE}\n{READY}\n")
    assert result.stdout.strip() == ""
    assert primary == first


def test_blocked_recovery_with_a_valid_blocker_still_repairs(tmp_path: Path) -> None:
    result, primary = recover(tmp_path, f"{ACCEPTANCE}\n{READY}\n", f"{BLOCKER}\n{BLOCKED}\n")
    assert result.stdout.strip() == "repair", result.stderr
    assert gate_verdict(tmp_path, primary)["verdict"] == "repair"
