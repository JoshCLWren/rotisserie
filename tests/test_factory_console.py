"""Shared console fakes and the baseline front-end independence contract."""

from __future__ import annotations

import base64
import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fake_raw import raw_response  # type: ignore[import-not-found]

from rotisserie import cli
from rotisserie.factory_console import commands, runtime
from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj
from rotisserie.factory_console.tracker import Clock

REPO = "acme/widgets"
START = datetime(2026, 11, 21, 23, 0, tzinfo=UTC)
WORKER = runtime.module("factory_worker_slots").worker_id("opencode-free", 1)


class FakeClock(Clock):
    def __init__(self) -> None:
        self.current = START
        self.sleeps = 0
        self.on_sleep: Callable[[int], None] | None = None
        super().__init__(now=lambda: self.current, sleep=self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.current += timedelta(seconds=seconds)
        if self.on_sleep is not None:
            self.on_sleep(self.sleeps)


@dataclass
class FakeGitHub:
    """Routes ``gh`` invocations to scripted responses and records them."""

    routes: dict[str, JSON | Callable[[], JSON]] = field(default_factory=dict)
    texts: dict[str, str | Callable[[], str]] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    dispatch_output: str = f"https://github.com/{REPO}/actions/runs/900\n"
    error: Exception | None = None
    dispatch_error: Exception | None = None
    # Artifacts ``gh run download --name NAME`` writes, by artifact name.
    artifacts: dict[str, object] = field(default_factory=dict)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if self.error is not None:
            raise self.error
        if argv[0] == "workflow":
            if self.dispatch_error is not None:
                raise self.dispatch_error
            return self.dispatch_output
        if argv[0] == "api":
            path = next(
                item
                for index, item in enumerate(argv[1:], start=1)
                if not item.startswith("-")
                and argv[index - 1] not in ("-f", "-F", "--method", "-X")
                and item not in ("GET", "POST")
            )
            if "--allow-escape-sequences" in argv:
                for prefix, text in self.texts.items():
                    if path.endswith(prefix):
                        return text() if callable(text) else text
                return ""
            raw = any("Accept: application/vnd.github.raw" in item for item in argv)
            for prefix, value in self.routes.items():
                if re.search(prefix, path):
                    found = value() if callable(value) else value
                    return str(raw_response(argv if raw else [], found))
            return json.dumps({})
        if argv[:2] == ["run", "cancel"]:
            return ""
        if argv[:2] == ["run", "download"]:
            name = argv[argv.index("--name") + 1]
            if name not in self.artifacts:
                raise GitHubError(f"no artifact matches {name}")
            artifact = self.artifacts[name]
            content = artifact() if callable(artifact) else artifact
            folder = Path(argv[argv.index("--dir") + 1]) / name
            folder.mkdir(parents=True)
            (folder / "result.json").write_text(json.dumps(content))
            return ""
        if argv[:2] == ["variable", "list"]:
            return "[]"
        if argv[:2] == ["variable", "set"]:
            return ""
        if argv[:2] == ["pr", "view"]:
            return json.dumps(self.routes.get("pr-view", {}))
        if argv[:2] == ["issue", "list"]:
            return json.dumps(self.routes.get("issue-list", []))
        if argv[:2] == ["pr", "list"]:
            return json.dumps(self.routes.get("pr-list", []))
        if argv[:2] == ["pr", "checks"]:
            checks = self.routes.get("pr-checks", [])
            return json.dumps(checks() if callable(checks) else checks)
        if argv[:2] == ["secret", "list"]:
            return json.dumps(self.routes.get("secret-list", []))
        return "[]"

    def dispatch_inputs(self) -> dict[str, str]:
        call = next(call for call in self.calls if call[0] == "workflow")
        return dict(
            call[index + 1].split("=", 1) for index, item in enumerate(call) if item == "-f"
        )


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    return gh


class TTY(io.StringIO):
    def __init__(self, text: str = "", tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"

    def isatty(self) -> bool:
        return self._tty


def invoke(
    argv: list[str],
    *,
    clock: FakeClock | None = None,
    stdin: str = "",
    tty: bool = False,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    parser = cli.parser()
    arguments = parser.parse_args(["factory", "--repo", REPO, *argv])
    out = TTY(tty=tty)
    code = commands.main(
        arguments,
        env=env or {"TERM": "xterm"},
        stdout=out,
        stdin=TTY(stdin, tty=tty),
        clock=clock or FakeClock(),
        executable="sh",
    )
    return code, out.getvalue()


HEAD_SHA = "c" * 40


def open_issue(number: int, *labels: str, body: str = "", title: str = "") -> Obj:
    return {
        "number": number,
        "title": title or f"Issue {number}",
        "body": body,
        "labels": [{"name": label} for label in labels],
        "createdAt": "2026-11-01T00:00:00Z",
        "updatedAt": "2026-11-20T00:00:00Z",
    }


def factory_pr(number: int, issue: int, *labels: str) -> Obj:
    return {
        "number": number,
        "title": f"Fix #{issue}",
        "body": "",
        "labels": [{"name": label} for label in labels],
        "headRefName": f"factory/12-{issue}-change",
        "headRefOid": "d" * 40,
        "createdAt": "2026-11-10T00:00:00Z",
        "updatedAt": "2026-11-20T00:00:00Z",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "isCrossRepository": False,
    }


def why_routes(
    fake: FakeGitHub,
    issues: list[Obj],
    prs: list[Obj] | None = None,
    *,
    stage: str | None = "legacy",
    blockers: dict[int, list[JSON]] | None = None,
) -> None:

    fake.routes["issue-list"] = list[JSON](issues)
    fake.routes["pr-list"] = list[JSON](prs or [])
    fake.routes.update({"issues/comments": [[]], "commits/HEAD$": {"sha": HEAD_SHA}})
    fake.routes["graphql"] = {
        "data": {
            "repository": {
                f"i{row['number']}": {
                    "blockedBy": {
                        "nodes": [
                            {**edge, "state": str(edge["state"]).upper()}
                            for edge in (blockers or {}).get(int(str(row["number"])), [])
                            if isinstance(edge, dict)
                        ],
                        "pageInfo": {"hasNextPage": False},
                    }
                }
                for row in issues
            }
        }
    }
    if stage is not None:
        control = {
            "schema_version": 1,
            "stage": stage,
            "lane": {"name": "issue-intake", "subjects": ["label:factory:unowned"]},
        }
        fake.routes["contents/.github/factory-rotisserie-control.json"] = {
            "content": base64.b64encode(json.dumps(control).encode()).decode()
        }
    for number, rows in (blockers or {}).items():
        fake.routes[f"issues/{number}/dependencies/blocked_by"] = rows


def stats_snapshot(*models: tuple[str, str, int, int, Obj]) -> Obj:

    entries: list[JSON] = [
        {
            "source": source,
            "model": model,
            "health": health,
            "windows": {
                "7d": {"runs": runs, "delivered": delivered, "failed": runs - delivered},
                "24h": {"runs": 0, "delivered": 0, "failed": 0},
            },
        }
        for source, model, runs, delivered, health in models
    ]
    payload: Obj = {"generated_at": "2026-11-21T22:50:00Z", "models": entries, "providers": []}
    payload["model_exclusions"] = {"generated_at": payload["generated_at"], "sources": {}}
    return {"content": base64.b64encode(json.dumps(payload).encode()).decode()}


HEALTHY: Obj = {"status": "healthy"}


LIVE_MODELS: dict[str, frozenset[str] | None] = {}


@pytest.fixture(autouse=True)
def live_catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, frozenset[str] | None]:
    """Never read this machine's OpenCode CLI or the network in tests."""
    from rotisserie.factory_console.service import catalog

    LIVE_MODELS.clear()
    monkeypatch.setattr(catalog, "live_models", lambda provider: LIVE_MODELS.get(provider.key))
    monkeypatch.setattr(catalog, "opencode_catalog", lambda: [])
    return LIVE_MODELS


def unstick_routes(fake: FakeGitHub, prs: list[Obj], issues: list[Obj] | None = None) -> None:
    why_routes(fake, issues or [open_issue(41, "factory:unowned")], prs)
    fake.routes["secret-list"] = [{"name": "OPENCODE_GO_CLIENT_ID"}, {"name": "NVIDIA_API_KEY"}]
    fake.routes["contents/factory-stats.json"] = stats_snapshot(
        ("opencode-free", "hy4-flash-free", 10, 2, HEALTHY),
        ("opencode-free", "nemotron-3.5-lightning-free", 10, 5, HEALTHY),
        # Best rate, but its provider is not set up here.
        ("z-ai", "glm-9", 4, 4, HEALTHY),
        # Paused right now.
        (
            "nvidia",
            "moonshotai/kimi-k3.1-pro",
            10,
            9,
            {"status": "cooling", "cooldown_until": "2026-11-22T05:00:00Z"},
        ),
    )


def backlog(*specs: tuple[int, str, str]) -> list[Obj]:
    prs = []
    for number, stage, owner in specs:
        pr = factory_pr(number, 900 + number, stage, owner)
        if stage == "factory:conflict":
            pr["labels"] = [{"name": "factory:review"}, {"name": owner}]
            pr["mergeable"] = "CONFLICTING"
        prs.append(pr)
    return prs


FULL_BACKLOG = backlog(
    (301, "factory:review", "factory:unowned"),
    (302, "factory:ci", "factory:unowned"),
    (303, "factory:changes-requested", "factory:unowned"),
    (304, "factory:conflict", "factory:unowned"),
    (305, "factory:review", f"factory:{WORKER}"),
    (306, "factory:review", "factory:unowned"),
    (307, "factory:review", "factory:unowned"),
)


def test_service_layer_stays_front_end_neutral() -> None:
    """Web, TUI and MCP front ends reuse the service; it must never print or prompt."""
    import ast
    from pathlib import Path

    paths = sorted(Path(commands.__file__).parent.with_name("service").glob("*.py"))
    assert paths
    for path in paths:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module not in ("rotisserie.factory_console.ui", "argparse"), path.name
                assert not node.module.startswith("rotisserie.factory_console.commands"), path.name
            if isinstance(node, ast.Import):
                assert all(alias.name != "argparse" for alias in node.names), path.name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in ("print", "input"), f"{path.name} calls {node.func.id}"


MAIN_FILE = "native/svc/src/shared.rs"


FMT_LOG = (
    f"Diff in /home/runner/work/w/w/{MAIN_FILE}:12:\n##[error]Process completed with exit code 1.\n"
)


def failing_check(
    name: str = "rust-roll",
    *,
    files: tuple[str, ...] = (MAIN_FILE,),
    summary: str = "cargo fmt --check wants changes in shared.rs",
    completed: str = "2026-11-22T12:00:00Z",
    run: int = 7000,
) -> Any:
    from rotisserie.factory_console.service.checks import FailingCheck

    return FailingCheck(
        name, f"https://github.com/{REPO}/actions/runs/{run}/job/{run + 1}", "formatting",
        summary, files, completed,
    )  # fmt: skip


def main_check(conclusion: str, ran_at: str, files: tuple[str, ...] = (MAIN_FILE,)) -> Any:
    from rotisserie.factory_console.service.baseline import MainCheck

    return MainCheck("rust-roll", conclusion, "e" * 40, "u", ran_at, "s", files)


def change(when: str, pr: int | None = 5629) -> Any:
    from rotisserie.factory_console.service.baseline import Change

    return Change(MAIN_FILE, "f" * 40, when, "add shared code", pr)


def baseline_routes(fake: FakeGitHub, prs: dict[int, str], *, changed_at: str) -> None:
    """PRs whose rust-roll fails in MAIN_FILE; prs maps PR number to its own changed file."""
    fake.routes[f"repos/{REPO}$"] = {"default_branch": "main"}
    for number, own in prs.items():
        for row in cast(list[Obj], fake.routes.get("pr-list") or []):
            if row.get("number") == number:
                row["headRefOid"] = f"{number:040d}"
        fake.routes[f"pulls/{number}$"] = {"head": {"sha": f"{number:040d}"}}
        fake.routes[f"pulls/{number}/files"] = [{"filename": own, "status": "modified"}]
        check_run: Obj = {
            "id": 10 + number,
            "name": "rust-roll",
            "conclusion": "failure",
            "html_url": f"https://github.com/{REPO}/actions/runs/70{number}/job/{10 + number}",
            "completed_at": "2026-11-22T12:00:00Z",
        }
        fake.routes[f"commits/{number:040d}/check-runs"] = {"check_runs": [check_run]}
        fake.texts[f"actions/jobs/{10 + number}/logs"] = FMT_LOG
        fake.routes[f"actions/runs/70{number}$"] = {"workflow_id": 55}
    fake.routes[r"actions/workflows/55/runs"] = {"workflow_runs": []}
    commit: Obj = {
        "sha": "f" * 40,
        "commit": {"message": "add shared code", "committer": {"date": changed_at}},
    }
    fake.routes[r"commits\?sha=main&path="] = [commit]
    fake.routes[r"commits/f{40}/pulls"] = [{"number": 5629, "merged_at": changed_at}]


def sync_rows(*specs: tuple[int, str], extra: str = "factory") -> list[JSON]:
    rows: list[JSON] = []
    for number, owner in specs:
        row = factory_pr(number, 900 + number, "factory:review", owner, extra)
        row["baseRefName"] = "main"
        rows.append(row)
    return rows


def label_posts(fake: FakeGitHub) -> list[list[str]]:
    return [call for call in fake.calls if any(part.endswith("/labels") for part in call)]


BRIDGE_CLAIM = "11111111-1111-4111-8111-111111111111"


def bridge_routes(fake: FakeGitHub, *, status: str = "completed") -> None:
    fake.routes["^user$"] = {"login": "alice"}
    fake.routes["actions/runs/900$"] = {"status": status, "conclusion": "success"}


def offer(target: str, action: str, *, held: bool = False) -> dict[str, object]:
    return {
        "rank": 1,
        "target": target,
        "action": action,
        "status": "held" if held else "candidate",
        "title": f"Work on {target}",
        "hold_reasons": ["held by a worker"] if held else [],
    }


def frontier_snapshot(*offers: dict[str, object], authority: bool = True) -> dict[str, object]:
    return {
        "generated_at": "2026-11-21T23:00:00Z",
        "authoritative_claim_available": authority,
        "authority_note": "" if authority else "Neon unavailable",
        "offers": list(offers),
    }
