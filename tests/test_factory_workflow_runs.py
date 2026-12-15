"""``baste runs`` with no item: repository-wide workflow runs since a time (#233).

The per-item form (``runs pr:N``, label-claim controller runs) is unchanged; the
repository-wide form replaces the manual ``gh run list`` chain. These tests pin
the parsing, the server-side ``created>=``/status filters, bounded pagination,
and the contract the web control rooms send.
"""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from rotisserie import cli, control_contract
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import workflow_runs

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=2)
ROOT = Path(__file__).resolve().parents[1]


def raw_run(
    run_id: int,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    created: str = "2026-12-15T11:00:00Z",
    updated: str = "2026-12-15T11:03:05Z",
    name: str | None = "ci",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "display_title": "Fix the thing",
        "event": "push",
        "status": status,
        "conclusion": conclusion,
        "head_branch": "main",
        "head_sha": "204f55d4" + "0" * 32,
        "created_at": created,
        "updated_at": updated,
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": 2,
    }
    if name is not None:
        row["name"] = name
    return row


class FakeGitHub:
    """Scripted ``repo_api``: canned pages keyed by the ``page=`` parameter."""

    def __init__(self, pages: dict[int, list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def repo_api(self, path: str) -> Any:
        self.calls.append(path)
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        return {"workflow_runs": self.pages.get(page, []), "total_count": 99}


def list_with(fake: FakeGitHub, **kwargs: Any) -> list[workflow_runs.WorkflowRun]:
    return workflow_runs.list_runs(cast(GitHub, fake), since=SINCE, **kwargs)


def test_parse_run_names_duration_and_the_running_state() -> None:
    done = workflow_runs.parse_run(raw_run(7))
    assert done.workflow == "ci"
    assert done.workflow_file == "ci.yml"
    assert done.conclusion == "success"
    assert done.duration_seconds == 185
    assert done.run_attempt == 2
    running = workflow_runs.parse_run(raw_run(8, status="in_progress", conclusion=None))
    assert running.conclusion == ""
    assert running.duration_seconds is None
    unnamed = workflow_runs.parse_run(raw_run(9, name=None))
    assert unnamed.workflow == "ci.yml"


def test_list_runs_filters_by_since_and_status_client_side() -> None:
    fake = FakeGitHub(
        {
            1: [
                raw_run(3, conclusion="failure"),
                raw_run(2, created="2026-12-15T09:00:00Z"),  # before SINCE
                raw_run(1),
            ]
        }
    )
    found = list_with(fake, status="failure")
    assert [run.id for run in found] == [3]
    assert fake.calls[0].startswith(
        "actions/runs?status=failure&created=%3E%3D2026-12-15T10:00:00Z"
    )


def test_list_runs_paginates_until_the_limit_is_met_then_stops() -> None:
    fake = FakeGitHub(
        {
            1: [raw_run(30, conclusion="failure"), raw_run(29), raw_run(28, conclusion="failure")],
            2: [raw_run(27, conclusion="failure")],
        }
    )
    found = list_with(fake, limit=3, status="failure")
    assert [run.id for run in found] == [30, 28, 27]
    assert len(fake.calls) == 2
    assert "per_page=3&page=1" in fake.calls[0]
    assert "per_page=3&page=2" in fake.calls[1]


def test_list_runs_uses_the_workflow_endpoint_when_one_is_named() -> None:
    fake = FakeGitHub({1: [raw_run(5)]})
    assert [run.id for run in list_with(fake, workflow="ci.yml")] == [5]
    assert fake.calls[0].startswith("actions/workflows/ci.yml/runs?created=%3E%3D")


def test_list_runs_never_fetches_past_the_page_cap() -> None:
    class Endless(FakeGitHub):
        def repo_api(self, path: str) -> Any:
            self.calls.append(path)
            page = int(path.rsplit("page=", 1)[1].split("&")[0])
            # Every row is filtered out by status, so only the cap can stop this.
            return {"workflow_runs": [raw_run(page * 10 + i) for i in range(5)]}

    fake = Endless({})
    assert list_with(fake, limit=5, status="failure") == []
    assert len(fake.calls) == workflow_runs.MAX_PAGES


@pytest.mark.parametrize("limit", [0, 101, True])
def test_list_runs_rejects_an_unbounded_limit(limit: object) -> None:
    with pytest.raises(ValueError, match="--limit"):
        workflow_runs.list_runs(cast(GitHub, FakeGitHub({})), since=SINCE, limit=cast(int, limit))


def test_list_runs_rejects_an_unknown_status() -> None:
    with pytest.raises(ValueError, match="unknown status"):
        list_with(FakeGitHub({}), status="bogus")


def test_parser_defaults_to_the_repository_wide_view() -> None:
    arguments = cli.parser().parse_args(["factory", "runs"])
    assert arguments.factory_command == "runs"
    assert arguments.what is None
    assert arguments.since == "24h"
    assert arguments.limit is None
    per_item = cli.parser().parse_args(["factory", "runs", "pr:5"])
    assert per_item.what == "pr:5"


class Out(io.StringIO):
    def isatty(self) -> bool:
        return False


class Transport:
    """Scripted `gh` transport: page 1 is the canned rows, later pages empty."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.paths: list[str] = []

    def __call__(self, args: Sequence[str]) -> str:
        path = next(item for item in args if item.startswith("repos/"))
        self.paths.append(path)
        assert "actions/runs?" in path, path
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        return json.dumps({"workflow_runs": self.rows if page == 1 else []})


def invoke_runs(
    monkeypatch: pytest.MonkeyPatch, transport: Transport, argv: list[str]
) -> tuple[int, str]:
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: transport(args)
    )
    arguments = cli.parser().parse_args(["factory", "--repo", "acme/widgets", *argv])
    out = Out()
    code = commands.main(arguments, env={"TERM": "xterm"}, stdout=out, stdin=Out(), executable="sh")
    return code, out.getvalue()


def test_runs_lists_recent_workflow_runs_in_text_and_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = datetime.now(UTC)

    def stamp(minutes: int) -> str:
        return (base - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows = [
        raw_run(192387, conclusion="failure", created=stamp(30), updated=stamp(27)),
        raw_run(192386, status="in_progress", conclusion=None, created=stamp(5)),
    ]
    transport = Transport(rows)
    code, out = invoke_runs(monkeypatch, transport, ["runs", "--since", "2h", "--limit", "2"])
    assert code == 0
    assert "Workflow runs in acme/widgets since" in out
    assert "192387 ci (push) failure · main@204f55d4 · 3m 00s" in out
    assert "192386 ci (push) in_progress (still running)" in out
    assert "https://github.com/acme/widgets/actions/runs/192387" in out
    assert "created=%3E%3D" in transport.paths[0]
    assert "per_page=2" in transport.paths[0]

    code, out = invoke_runs(
        monkeypatch, Transport(rows), ["runs", "--since", "2h", "--status", "failure", "--json"]
    )
    assert code == 0
    data = json.loads(out)
    assert data["command"] == "runs"
    assert data["status"] == "failure"
    assert data["count"] == 1
    assert data["runs"][0]["duration_seconds"] == 180
    assert data["runs"][0]["head_sha"].startswith("204f55d4")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["runs", "--limit", "101"], "--limit must be between 1 and 100"),
        (["runs", "--since", "bogus"], "--since takes"),
        (["runs", "--since", "99d", "--workflow", "../evil"], "--workflow takes"),
        (["runs", "pr:5", "--limit", "21"], "--limit must be between 1 and 20"),
    ],
)
def test_runs_refuses_bad_arguments_before_any_read(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str
) -> None:
    def forbidden(args: Sequence[str]) -> str:
        raise AssertionError(f"no GitHub read expected, got {args}")

    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: forbidden(args)
    )
    arguments = cli.parser().parse_args(["factory", "--repo", "acme/widgets", *argv])
    stream = Out()
    code = commands.main(
        arguments, env={"TERM": "xterm"}, stdout=stream, stdin=Out(), executable="sh"
    )
    assert code == 2
    assert message in stream.getvalue()


def test_runs_with_no_matches_says_so_and_points_at_a_longer_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out = invoke_runs(monkeypatch, Transport([]), ["runs"])
    assert code == 0
    assert "No workflow runs were created in this window." in out
    assert "baste runs --since 7d" in out


def test_the_control_contract_builds_the_repository_wide_runs_read() -> None:
    assert control_contract.read_command("runs", {}) == ["runs", "--since", "24h"]
    assert control_contract.read_command(
        "runs", {"since": "3d", "status": "failure", "limit": "50", "workflow": "ci.yml"}
    ) == ["runs", "--since", "3d", "--status", "failure", "--limit", "50", "--workflow", "ci.yml"]
    # The per-item form the item panel sends is unchanged.
    assert control_contract.read_command("runs", {"target": "issue:8"}) == ["runs", "issue:8"]
    assert control_contract.RUN_STATUSES == frozenset(workflow_runs.STATUSES)


@pytest.mark.parametrize(
    "query",
    [
        {"target": "main"},
        {"target": "pr:1", "since": "2h"},
        {"status": "bogus"},
        {"limit": "0"},
        {"limit": "101"},
        {"workflow": "../evil"},
        {"since": "5w"},
    ],
)
def test_the_control_contract_refuses_unbounded_or_ambiguous_runs(query: dict[str, str]) -> None:
    with pytest.raises(control_contract.InvalidRequest):
        control_contract.read_command("runs", query)


def test_both_control_rooms_have_a_workflow_runs_control() -> None:
    page = (ROOT / "src" / "rotisserie" / "web_ui.html").read_text(encoding="utf-8")
    script = (ROOT / "src" / "rotisserie" / "web_ui.js").read_text(encoding="utf-8")
    assert 'id="workflow-runs-read"' in page
    assert 'get("runs",{since:"24h"})' in script
