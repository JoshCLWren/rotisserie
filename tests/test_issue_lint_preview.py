"""Exercise actual local command registration against deterministic GitHub inputs."""

import json
from pathlib import Path

from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

__all__ = ["fake"]


def test_draft_preflight_uses_dependency_parser_and_never_writes(
    fake: FakeGitHub, tmp_path: Path
) -> None:
    body = tmp_path / "draft.md"
    body.write_text("Part of #7.\nDepends on #4, #5\n\nFixes #6\n", encoding="utf-8")
    fake.routes["issues/4$"] = {"number": 4, "state": "closed"}
    fake.routes["issues/5$"] = {"number": 5, "state": "open"}
    code, out = invoke(
        ["lint", "--body-file", str(body), "--labels", "factory,ralph-priority:high", "--json"]
    )
    assert code == 0, out
    report = json.loads(out)
    assert report["parents"] == [7]
    assert report["closing"] == 6
    assert report["dependencies"] == [
        {"issue": 4, "state": "closed"},
        {"issue": 5, "state": "open"},
    ]
    assert report["static_eligible"] is False
    assert any("unresolved dependencies: #5" in r for r in report["reasons"])
    assert all("--method" not in call for call in fake.calls)


def test_filed_self_reference_and_not_planned_are_reported(fake: FakeGitHub) -> None:
    fake.routes["issues/9$"] = {"number": 9, "state": "open", "body": "Depends on #9, #8"}
    fake.routes["issues/8$"] = {"number": 8, "state": "closed", "state_reason": "not_planned"}
    code, out = invoke(["lint", "issue:9", "--json"])
    assert code == 0, out
    data = json.loads(out)
    assert data["static_eligible"] is False
    assert any("itself" in warning for warning in data["warnings"])
    assert data["dependencies"] == [{"issue": 8, "state": "closed-not-planned"}]
