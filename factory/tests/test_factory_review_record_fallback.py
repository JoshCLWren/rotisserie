"""A reviewer that writes the findings record to a file is still parsed.

Observed in run 48652664932: ``poolside/laguna-xs-2.1`` wrote a valid record to
``/tmp/factory-review-findings-<worker>-pr<pr>-review.json`` and printed the
acceptance record but not the findings line, so the review failed with
"did not produce an authoritative terminal verdict". The wrapper now makes a
model-written record visible to the controller, which still validates the exact
head, diff anchors and blockers.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/factory-semantic-verdict.sh"
HEAD = "a" * 40
WORKER = "900042"
PR = "4242"
RECORD = Path(f"/tmp/factory-review-findings-{WORKER}-pr{PR}-review.json")


def _run(tmp_path: Path, log_text: str, record: object | None):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    policy = trusted / "factory_review_findings.py"
    policy.write_text(
        "import sys\n"
        "path = sys.argv[sys.argv.index('--log') + 1]\n"
        "if 'FACTORY_REVIEW_FINDINGS_V1=' in open(path).read():\n"
        "    print('{\"verdict\":\"approve\"}')\n"
        "else:\n"
        "    sys.exit(3)\n",
        encoding="utf-8",
    )
    log = tmp_path / f"opencode-factory-{WORKER}.sanitized.log"
    log.write_text(log_text, encoding="utf-8")
    RECORD.unlink(missing_ok=True)
    if record is not None:
        RECORD.write_text(json.dumps(record), encoding="utf-8")
    env = dict(
        os.environ,
        TRUSTED_REVIEW_CONTROLLER=str(trusted / "factory-review-controller.py"),
        GITHUB_REPOSITORY="acme/widgets",
    )
    script = f"gh() {{ printf '[]'; }}\nfactory_line_review_decision {log} {PR} {HEAD}"
    try:
        completed = subprocess.run(
            ["bash", "-c", f"source {HELPER}; {script}"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
    finally:
        RECORD.unlink(missing_ok=True)
    return completed, log


def test_model_written_record_is_visible_to_the_controller(tmp_path: Path) -> None:
    record = {"head": HEAD, "findings": [], "blockers": []}

    completed, log = _run(tmp_path, "reviewed the diff\nFACTORY_GATE_READY\n", record)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "approve"
    assert log.read_text().count("FACTORY_REVIEW_FINDINGS_V1=") == 1


def test_a_printed_record_is_not_duplicated(tmp_path: Path) -> None:
    printed = f'FACTORY_REVIEW_FINDINGS_V1={json.dumps({"head": HEAD, "findings": [], "blockers": []})}\n'
    record = {"head": HEAD, "findings": [], "blockers": []}

    completed, log = _run(tmp_path, printed + "FACTORY_GATE_READY\n", record)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "approve"
    assert log.read_text().count("FACTORY_REVIEW_FINDINGS_V1=") == 1


def test_a_non_object_record_file_is_not_accepted(tmp_path: Path) -> None:
    completed, log = _run(tmp_path, "reviewed the diff\n", ["not", "an", "object"])

    assert completed.returncode != 0
    assert "FACTORY_REVIEW_FINDINGS_V1=" not in log.read_text()


def test_a_record_for_another_head_does_not_hide_the_assigned_head() -> None:
    import factory_review_findings as findings

    text = (
        f'FACTORY_REVIEW_FINDINGS_V1={json.dumps({"head": "b" * 40, "findings": []})}\n'
        f'FACTORY_REVIEW_FINDINGS_V1={json.dumps({"head": HEAD, "findings": []})}\n'
    )
    record, error = findings.parse_record(text, head=HEAD)

    assert error == ""
    assert record is not None
    assert record.head == HEAD


def test_two_records_for_the_assigned_head_are_still_ambiguous() -> None:
    import factory_review_findings as findings

    first = {"head": HEAD, "findings": []}
    second = {
        "head": HEAD,
        "findings": [
            {"path": "src/a.py", "line": 1, "severity": "blocking", "body": "fix"}
        ],
    }
    text = (
        f"FACTORY_REVIEW_FINDINGS_V1={json.dumps(first)}\n"
        f"FACTORY_REVIEW_FINDINGS_V1={json.dumps(second)}\n"
    )
    record, error = findings.parse_record(text, head=HEAD)

    assert record is None
    assert "more than one" in error


def test_a_record_for_only_another_head_is_rejected() -> None:
    import factory_review_findings as findings

    text = f'FACTORY_REVIEW_FINDINGS_V1={json.dumps({"head": "b" * 40, "findings": []})}\n'
    record, error = findings.parse_record(text, head=HEAD)

    assert record is None
    assert "not" in error
