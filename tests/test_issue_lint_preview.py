"""Exercise actual local command registration against deterministic GitHub inputs."""

import base64
import hashlib
import json
import re
from pathlib import Path

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubNotFoundError

__all__ = ["fake"]


def _config(
    fake: FakeGitHub, repo: str, label: str, *, revision: str = "a" * 40, rank: int = 4
) -> None:
    branch = "trunk"
    owner, name = repo.split("/")
    data = (
        f'[repository]\nowner="{owner}"\nname="{name}"\n[split.priority_labels]\n"{label}"={rank}\n'
    ).encode()
    blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    route = "repos/" + re.escape(repo)
    fake.routes[route + "$"] = {"default_branch": branch}
    fake.routes[route + "/commits/" + branch + "$"] = {"sha": revision}
    fake.routes[route + r"/contents/\.rotisserie/config\.toml\?ref=" + revision + "$"] = {
        "type": "file",
        "path": ".rotisserie/config.toml",
        "encoding": "base64",
        "sha": blob,
        "size": len(data),
        "content": base64.b64encode(data).decode(),
    }


def test_draft_preflight_uses_dependency_parser_and_never_writes(
    fake: FakeGitHub, tmp_path: Path
) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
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


@pytest.mark.parametrize("filed", [False, True])
def test_lint_distinguishes_groom_links_from_dispatch_nonclosing_targets(
    fake: FakeGitHub, tmp_path: Path, filed: bool
) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
    body = "Refs #5.\nPart of #7.\nDo not close #9.\nCloses #9.\nCloses #11.\n"
    if filed:
        fake.routes["issues/12$"] = {"number": 12, "state": "open", "body": body}
        args = ["lint", "issue:12"]
    else:
        draft = tmp_path / "draft.md"
        draft.write_text(body, encoding="utf-8")
        args = ["lint", "--body-file", str(draft)]

    code, out = invoke([*args, "--json"])
    assert code == 0, out
    report = json.loads(out)
    assert report["parents"] == [5, 7]
    assert (
        report["dispatch_nonclosing"]
        == sorted(runtime.module("factory_eligibility").nonclosing_issue_numbers(body))
        == [7, 9]
    )
    assert report["closing"] == 11
    assert all("--method" not in call for call in fake.calls)


def test_filed_self_reference_and_not_planned_are_reported(fake: FakeGitHub) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
    fake.routes["issues/9$"] = {"number": 9, "state": "open", "body": "Depends on #9, #8"}
    fake.routes["issues/8$"] = {"number": 8, "state": "closed", "state_reason": "not_planned"}
    code, out = invoke(["lint", "issue:9", "--json"])
    assert code == 0, out
    data = json.loads(out)
    assert data["static_eligible"] is True
    assert any("itself" in warning for warning in data["warnings"])
    assert any("#8 closed as not planned" in warning for warning in data["warnings"])
    assert data["dependencies"] == [{"issue": 8, "state": "closed-not-planned"}]


def test_priority_diagnostic_uses_selected_repo_not_local_config(
    fake: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "adopter.toml"
    local.write_text(
        '[repository]\nowner="acme"\nname="widgets"\n[split.priority_labels]\n"local:urgent"=4\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ROTISSERIE_CONFIG", str(local))
    _config(fake, "acme/widgets", "local:urgent")
    _config(fake, "other/repo", "other:urgent", revision="b" * 40)
    for repo, label, missing in (
        ("acme/widgets", "local:urgent", False),
        ("other/repo", "other:urgent", False),
        ("other/repo", "local:urgent", True),
    ):
        fake.routes[f"repos/{repo}/issues/9$"] = {
            "number": 9,
            "state": "open",
            "body": "",
            "labels": [{"name": label}],
        }
        code, out = invoke(["lint", "issue:9", "--repo", repo, "--json"])
        assert code == 0, out
        report = json.loads(out)
        assert ("Missing recognized priority label." in report["warnings"]) is missing
        assert report["priority_config_revision"] == ("a" if repo == "acme/widgets" else "b") * 40
    assert all("--method" not in call for call in fake.calls)


def test_no_remote_configuration_does_not_guess_local_priority(fake: FakeGitHub) -> None:
    fake.routes["repos/other/repo/issues/9$"] = {
        "number": 9,
        "state": "open",
        "labels": [{"name": "ralph-priority:high"}],
    }
    fake.routes["repos/other/repo$"] = {"default_branch": "trunk"}
    fake.routes["repos/other/repo/commits/trunk$"] = {"sha": "b" * 40}
    code, out = invoke(["lint", "issue:9", "--repo", "other/repo", "--json"])
    assert code != 0, out
    result = json.loads(out)
    assert "configuration" in result["error"]
    assert "warnings" not in result
    assert "static_eligible" not in result


@pytest.mark.parametrize("problem", ["bad-blob", "bad-rank", "bad-toml"])
def test_untrusted_priority_config_cannot_report_eligibility(
    fake: FakeGitHub, problem: str
) -> None:
    repo = "other/repo"
    _config(fake, repo, "other:urgent", rank=99 if problem == "bad-rank" else 4)
    key = next(k for k in fake.routes if "contents/" in k)
    raw = fake.routes[key]
    assert isinstance(raw, dict)
    if problem == "bad-blob":
        raw["sha"] = "0" * 40
    elif problem == "bad-toml":
        data = b"[not valid TOML"
        raw["content"] = base64.b64encode(data).decode()
        raw["size"] = len(data)
        raw["sha"] = hashlib.sha1(
            f"blob {len(data)}\0".encode() + data, usedforsecurity=False
        ).hexdigest()
    fake.routes[f"repos/{repo}/issues/9$"] = {
        "number": 9,
        "state": "open",
        "labels": [{"name": "other:urgent"}],
    }
    code, out = invoke(["lint", "issue:9", "--repo", repo, "--json"])
    assert code != 0, out
    result = json.loads(out)
    assert "warnings" not in result and "static_eligible" not in result
    assert "configuration" in result["error"]


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("[#12](https://github.com/Acme/Widgets/issues/12)", [12]),
        ("[#12](https://github.com/acme/other/issues/12#issuecomment-42)", []),
        ("#12", [12]),
    ],
)
def test_lint_projects_dependencies_into_selected_repository(
    fake: FakeGitHub, reference: str, expected: list[int]
) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
    fake.routes["issues/9$"] = {
        "number": 9,
        "state": "open",
        "body": f"Depends on {reference}",
        "labels": [{"name": "factory:unowned"}, {"name": "remote:urgent"}],
    }
    fake.routes["issues/12$"] = {"number": 12, "state": "open"}
    code, out = invoke(["lint", "issue:9", "--json"])
    assert code == 0, out
    report = json.loads(out)
    assert report["dependencies"] == [{"issue": n, "state": "open"} for n in expected]
    assert report["static_eligible"] is (not expected)
    assert report["reasons"] == (
        ["unresolved dependencies: #12"] if expected else ["eligible: no static exclusion applies"]
    )
    assert any("issues/12" in arg for call in fake.calls for arg in call) is bool(expected)


def _not_found() -> object:
    raise GitHubNotFoundError("HTTP 404")


@pytest.mark.parametrize(
    ("row", "warning"),
    [
        ({"number": 8, "state": "closed", "state_reason": "not_planned"}, "not planned"),
        ({"number": 8, "state": "open", "pull_request": {}}, "is a pull request"),
        (_not_found, "is missing or unreadable"),
        ({"number": 8, "state": "open"}, None),
        ({"number": 8, "state": "closed", "state_reason": "completed"}, None),
    ],
    ids=["not-planned", "pull-request", "missing", "open-issue", "completed"],
)
def test_lint_verdict_matches_dispatch_for_each_prerequisite(
    fake: FakeGitHub, row: object, warning: str | None
) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
    text = "Depends on #8"
    fake.routes["issues/9$"] = {
        "number": 9,
        "state": "open",
        "body": text,
        "labels": [{"name": "factory:unowned"}, {"name": "remote:urgent"}],
    }
    fake.routes["issues/8$"] = row
    code, out = invoke(["lint", "issue:9", "--json"])
    assert code == 0, out
    report = json.loads(out)
    # Dispatch ranks against open issues only, never pull requests.
    open_issues = {9}
    if isinstance(row, dict) and row["state"] == "open" and "pull_request" not in row:
        open_issues.add(8)
    held = runtime.module("factory_work_policy").body_depends_on_unresolved(
        text, open_issues - {9}, "acme/widgets"
    )
    assert report["static_eligible"] is (not held)
    if warning is None:
        assert not any("#8" in item for item in report["warnings"])
    else:
        assert any(
            warning in item and "factory will not wait" in item for item in report["warnings"]
        )


@pytest.mark.parametrize(
    ("body_text", "targets", "closing"),
    [
        ("Part of #727.\nStill outstanding: CLI; do not close #727 on this PR.", [727], None),
        ("Part of #763.\nRollout is unfinished; do not close #763 or advertise it.", [763], None),
        ("Part of #727.\nKeep #727 open.", [], None),
        ("Part of #727.\nFixes #6", [], 6),
        ("Part of #727.\nDo not close other/repo#727", [], None),
        ("Part of #727.\nDo not close ACME/Widgets#727", [727], None),
        ("Part of #727.\nDo not resolve https://github.com/acme/widgets/issues/727", [727], None),
        ("Part of #727.\nDo not resolve https://github.com/other/repo/issues/727", [], None),
        ("Part of #727.\nCLOSES: #727", [727], None),
        ("Part of #727.\nPart of #763.\nFix #763. Resolve #727. Closed #763.", [727, 763], None),
        ("Refs #727.\nCloses #727", [], None),
    ],
)
def test_native_closing_keyword_conflicts_with_partial_work(
    fake: FakeGitHub, tmp_path: Path, body_text: str, targets: list[int], closing: int | None
) -> None:
    _config(fake, "acme/widgets", "remote:urgent")
    body = tmp_path / "draft.md"
    body.write_text(body_text, encoding="utf-8")
    code, out = invoke(["lint", "--body-file", str(body), "--labels", "remote:urgent", "--json"])
    assert code == 0, out
    report = json.loads(out)
    native_warnings = [w for w in report["warnings"] if "Potential GitHub auto-close" in w]
    assert native_warnings == [
        f"Potential GitHub auto-close: #{target} has a closing keyword and a Part of reference. "
        "This text can close the issue if used in a PR or commit. "
        f"Use 'Keep #{target} open' if the work is partial."
        for target in targets
    ]
    # This advisory never changes the existing canonical factory interpretation.
    assert report["closing"] == runtime.module("factory_eligibility").explicit_closing_issue(
        body_text
    )
    if closing is not None:
        assert report["closing"] == closing
    assert report["static_eligible"] is True
    assert all("--method" not in call for call in fake.calls)
