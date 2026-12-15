from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from rotisserie import web
from rotisserie.factory_console.github import GitHub, Obj
from rotisserie.factory_console.service import failures
from rotisserie.factory_console.tracker import Tracker

REPO = "acme/widgets"
PICK = "Select execution candidate at dispatch time"
PERSIST = "Persist trusted worker outcome in the store"
REVIEW_ERROR = (
    "No reviewer model: 1 model(s) outside exclusions are eligible and all 1 authored this PR "
    "(2 author model(s) recorded); the review waits for a non-author model"
)


class Hub:
    """Worker runs, jobs, annotations and persist logs, as the Actions API returns them."""

    repo = REPO

    def __init__(self) -> None:
        self.routes: list[str] = []
        self.runs = [
            {
                "id": 1,
                "conclusion": "failure",
                "display_title": "Factory 7 · auto · fixed-model entry",
                "html_url": "https://github.com/acme/widgets/actions/runs/1",
                "updated_at": "2026-11-24T12:00:00Z",
            },
            {
                "id": 2,
                "conclusion": "failure",
                "display_title": "Factory 7 · auto · fixed-model entry",
                "html_url": "https://github.com/acme/widgets/actions/runs/2",
                "updated_at": "2026-11-24T11:00:00Z",
            },
            {"id": 3, "conclusion": "success", "display_title": "Factory 8 · auto"},
        ]

    def repo_api(self, route: str) -> Any:
        self.routes.append(route)
        if route.startswith("actions/workflows/"):
            return {"workflow_runs": self.runs}
        if route.startswith("check-runs/"):
            job = int(route.split("/")[1])
            message = REVIEW_ERROR if job == 11 else "Process completed with exit code 1."
            return [{"annotation_level": "failure", "message": message}]
        run = int(route.split("/")[2])
        return {
            "jobs": [
                {
                    "id": run * 10 + 1,
                    "name": "rotisserie / run / factory",
                    "conclusion": "failure",
                    "steps": [
                        {"name": "Set up job", "conclusion": "success"},
                        {"name": PICK, "conclusion": "failure"},
                    ],
                },
                {
                    "id": run * 10 + 2,
                    "name": f"rotisserie / {PERSIST}",
                    "conclusion": "success" if run == 1 else "failure",
                    "steps": [],
                },
            ]
        }

    def text(self, route: str) -> str:
        job = int(route.split("/")[2])
        if job == 12:
            return (
                f"2026-11-24T12:00:01Z [factory-outcome] no_capacity: No capacity: {REVIEW_ERROR}\n"
                '2026-11-24T12:00:01Z [factory-outcome-class] {"class":"no_capacity",'
                '"source":"nvidia","model":"","target":"pr:5671","kind":"review",'
                '"selection":"nvidia / lab/m: explore: 0 trials in 7d"}\n'
            )
        return (
            "2026-11-24T11:00:01Z [factory-outcome] failed: No verified saved code or PR "
            "delivery; worker failed: control_plane_failure\n"
        )


def test_failed_runs_carry_step_error_class_provider_target_and_link() -> None:
    hub = Hub()
    github = cast(GitHub, hub)
    start = datetime(2026, 11, 24, 2, 0, tzinfo=UTC)
    found = failures.worker_failures(github, start, tracker=Tracker(github))
    assert "created=%3E%3D2026-11-24T02:00:00Z" in hub.routes[0]
    assert [row.run_id for row in found] == [1, 2]
    first, second = found
    assert (first.job, first.step) == ("run / factory", PICK)
    assert first.error == REVIEW_ERROR
    assert first.outcome_class == "no_capacity"
    assert first.target == "pr:5671"
    assert first.selection == "nvidia / lab/m: explore: 0 trials in 7d"
    assert first.url == "https://github.com/acme/widgets/actions/runs/1"
    assert first.provider
    assert second.outcome_class == "control_plane_failure"
    assert second.target == ""
    assert second.selection == ""
    groups = failures.group(found)
    assert len(groups) == 1
    assert groups[0].to_dict()["classes"] == {"no_capacity": 1, "control_plane_failure": 1}


def test_first_failed_step_prefers_the_worker_job() -> None:
    jobs: list[Any] = [
        {"name": PERSIST, "steps": [{"name": "Classify", "conclusion": "failure"}]},
        {"name": "run / factory", "steps": [{"name": PICK, "conclusion": "failure"}]},
    ]
    assert failures.first_failed_step(jobs) == ("run / factory", PICK)
    assert failures.first_failed_step([{"name": "x", "conclusion": "timed_out"}]) == ("x", "")


def _cli(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, hub: Hub | None = None
) -> tuple[int, str]:
    from rotisserie import cli
    from rotisserie.factory_console import commands
    from rotisserie.factory_console.tracker import Clock

    hub = hub or Hub()
    monkeypatch.setattr(GitHub, "repo_api", lambda _self, route: hub.repo_api(route))
    monkeypatch.setattr(GitHub, "text", lambda _self, route: hub.text(route))
    out = io.StringIO()
    code = commands.main(
        cli.parser().parse_args(["factory", "--repo", REPO, *argv]),
        env={"TERM": "dumb"},
        stdout=out,
        stdin=io.StringIO(),
        clock=Clock(now=lambda: datetime(2026, 11, 24, 13, 0, tzinfo=UTC), sleep=lambda _: None),
        executable="sh",
    )
    return code, out.getvalue()


def test_failures_command_prints_groups_and_run_links(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["failures", "--since", "10h"], monkeypatch)
    assert code == 0
    assert f"2×  run / factory > {PICK}" in text
    assert f"error 1×  {REVIEW_ERROR[:160]}" in text
    assert "recorded as: 1 no capacity, 1 factory setup problem" in text
    assert "pr:5671  no_capacity  https://github.com/acme/widgets/actions/runs/1" in text


def test_failures_command_json(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["--json", "failures"], monkeypatch)
    data = json.loads(text.strip().splitlines()[-1])
    assert code == 0
    assert data["count"] == 2
    assert data["groups"][0]["step"] == PICK
    assert data["groups"][0]["runs"][0]["target"] == "pr:5671"


def test_failures_json_payload_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["--json", "failures"], monkeypatch)
    data = json.loads(text.strip().splitlines()[-1])
    payload = {key: data[key] for key in ("since", "count", "groups")}
    assert code == 0
    assert payload == {
        "since": "2026-11-24T03:00:00+00:00",
        "count": 2,
        "groups": [
            {
                "job": "run / factory",
                "step": PICK,
                "count": 2,
                "errors": {REVIEW_ERROR: 1, "(no error annotation)": 1},
                "classes": {"no_capacity": 1, "control_plane_failure": 1},
                "causes": {"no_capacity": 1, "control_plane_failure": 1},
                "runs": [
                    {
                        "run_id": 1,
                        "url": "https://github.com/acme/widgets/actions/runs/1",
                        "finished_at": "2026-11-24T12:00:00Z",
                        "worker": "7",
                        "job": "run / factory",
                        "step": PICK,
                        "error": REVIEW_ERROR,
                        "outcome_class": "no_capacity",
                        "provider": "NVIDIA published API models",
                        "model": "",
                        "target": "pr:5671",
                        "selection": "nvidia / lab/m: explore: 0 trials in 7d",
                        "kind": "review",
                    },
                    {
                        "run_id": 2,
                        "url": "https://github.com/acme/widgets/actions/runs/2",
                        "finished_at": "2026-11-24T11:00:00Z",
                        "worker": "7",
                        "job": "run / factory",
                        "step": PICK,
                        "error": "",
                        "outcome_class": "control_plane_failure",
                        "provider": "",
                        "model": "",
                        "target": "",
                        "selection": "",
                        "kind": "",
                    },
                ],
            }
        ],
    }


class IssueHub(Hub):
    """The same failures plus one run whose recorded target is an issue."""

    def __init__(self) -> None:
        super().__init__()
        self.runs = [
            *self.runs,
            {
                "id": 4,
                "conclusion": "failure",
                "display_title": "Factory 7 · auto · fixed-model entry",
                "html_url": "https://github.com/acme/widgets/actions/runs/4",
                "updated_at": "2026-11-24T10:00:00Z",
            },
        ]

    def text(self, route: str) -> str:
        if int(route.split("/")[2]) == 42:
            return (
                "2026-11-24T10:00:01Z [factory-outcome-class] "
                '{"class":"work_failure","source":"nvidia","model":"","target":"issue:6884",'
                '"kind":"implement"}\n'
            )
        return super().text(route)


def test_failure_target_matches_exactly_or_either_prefix() -> None:
    pull = failures.FailureTarget("pr", 5671)
    assert pull.matches("pr:5671")
    assert not pull.matches("issue:5671")
    assert not pull.matches("pr:56710")
    bare = failures.FailureTarget("", 5671)
    assert bare.matches("pr:5671")
    assert bare.matches("issue:5671")
    assert not bare.matches("pr:56710")
    assert not bare.matches("")


def test_failures_filters_to_one_pull_request(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["failures", "--since", "10h", "pr:5671"], monkeypatch)
    assert code == 0
    assert "Failed worker runs for pr:5671 since" in text
    assert "actions/runs/1" in text
    assert "actions/runs/2" not in text


def test_failures_filters_to_one_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["failures", "issue:6884"], monkeypatch, hub=IssueHub())
    assert code == 0
    assert "Failed worker runs for issue:6884 since" in text
    assert "actions/runs/4" in text
    assert "actions/runs/1" not in text


def test_failures_bare_number_says_which_target_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, text = _cli(["failures", "5671"], monkeypatch)
    assert code == 0
    assert "Failed worker runs for pr:5671 since" in text
    assert "actions/runs/1" in text


def test_failures_says_when_the_item_had_no_failed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, text = _cli(["failures", "issue:9999"], monkeypatch)
    assert code == 0
    assert "No failed worker runs for issue:9999 in this window" in text
    assert "No worker run failed in this window" not in text


def test_failures_refuses_an_unrecognized_item(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["failures", "not-an-item"], monkeypatch)
    assert code == 2
    assert "pr:N, issue:N or a bare item number" in text


def test_runs_window_reports_when_the_page_bound_truncated() -> None:
    class Pages:
        def __init__(self, per_page: int) -> None:
            self.per_page = per_page
            self.pages: list[int] = []

        def repo_api(self, route: str) -> Any:
            page = int(route.rsplit("page=", 1)[1])
            self.pages.append(page)
            return {"workflow_runs": [{"id": page * 100 + index} for index in range(self.per_page)]}

    full = Pages(100)
    sampled = failures.runs_window(cast(GitHub, full), "w.yml", "2026-11-24T00:00:00Z", pages=2)
    assert len(sampled.runs) == 200
    assert sampled.truncated is True
    assert full.pages == [1, 2]

    short = Pages(99)
    complete = failures.runs_window(cast(GitHub, short), "w.yml", "2026-11-24T00:00:00Z", pages=3)
    assert len(complete.runs) == 99
    assert complete.truncated is False
    assert short.pages == [1]


def test_failures_command_says_when_the_run_window_was_sampled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = Hub()
    window = failures.RunWindow(cast(list[Obj], list(hub.runs[:2])), truncated=True)
    monkeypatch.setattr(failures, "runs_window", lambda *_a, **_k: window)
    code, text = _cli(["failures"], monkeypatch)
    assert code == 0
    assert "Sampled the newest 2 worker runs" in text
    code, text = _cli(["--json", "failures"], monkeypatch)
    data = json.loads(text.strip().splitlines()[-1])
    assert code == 0
    assert data["sampled_runs"] == 2
    assert data["truncated"] is True


@pytest.mark.parametrize(
    ("query", "expected"),
    [({}, ["failures", "--since", "10h"]), ({"since": "2d"}, ["failures", "--since", "2d"])],
)
def test_web_ui_may_read_failures(query: dict[str, str], expected: list[str]) -> None:
    assert web.read_command("failures", query) == expected


@pytest.mark.parametrize("query", [{"since": "10h;rm"}, {"limit": "9"}])
def test_web_ui_failures_refuses_other_arguments(query: dict[str, str]) -> None:
    with pytest.raises(web.InvalidRequest):
        web.read_command("failures", query)


def test_rows_serialize_for_json_output() -> None:
    hub = Hub()
    rows = failures.worker_failures(
        cast(GitHub, hub), datetime(2026, 11, 24, tzinfo=UTC), tracker=Tracker(cast(GitHub, hub))
    )
    text = json.dumps([group.to_dict() for group in failures.group(rows)])
    assert "pr:5671" in text


@pytest.mark.parametrize(
    "error",
    [
        "Exact requested model could not be selected; no provider fallback",
        "Every available model authored this PR; the review stays queued for another model",
        "OpenRouter daily free allowance used up; resets at Nov 22, 6:00 PM CT",
    ],
)
def test_capacity_refusals_recorded_as_setup_problems_count_as_no_capacity(error: str) -> None:
    row = failures.WorkerFailure(
        1, "u", "2026-11-24T18:55:00Z", "7", "run / factory", PICK, error,
        "control_plane_failure", "NVIDIA", "", "pr:5671",
    )  # fmt: skip
    entry = failures.group([row])[0]
    assert entry.to_dict()["classes"] == {"control_plane_failure": 1}
    assert entry.to_dict()["causes"] == {"no_capacity": 1}


QUOTA_ERROR = "provider quota exhausted; daily free allowance used up, resets at midnight"


class RunsHub(Hub):
    """Failed runs sharing one step, each with its own annotation and persist log."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__()
        self.by_run = {index + 1: error for index, error in enumerate(errors)}
        self.runs = [
            {
                "id": run_id,
                "conclusion": "failure",
                "display_title": "Factory 7 · auto · fixed-model entry",
                "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
                "updated_at": "2026-11-24T12:00:00Z",
            }
            for run_id in self.by_run
        ]

    def repo_api(self, route: str) -> Any:
        if route.startswith("check-runs/"):
            job = int(route.split("/")[1])
            return [{"annotation_level": "failure", "message": self.by_run[(job - 1) // 10]}]
        return super().repo_api(route)

    def text(self, route: str) -> str:
        run_id = (int(route.split("/")[2]) - 2) // 10
        recorded: dict[str, object] = {
            "class": "provider_quota",
            "source": "nvidia",
            "model": "lab/m",
            "target": f"pr:{run_id}",
            "kind": "implement",
        }
        if run_id % 2:
            recorded["selection"] = "nvidia / lab/m: explore: 0 trials in 7d"
        return f"2026-11-24T12:00:01Z [factory-outcome-class] {json.dumps(recorded)}\n"


def test_failures_same_error_group_prints_prose_once_and_every_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, text = _cli(["failures", "--since", "10h"], monkeypatch, hub=RunsHub([QUOTA_ERROR] * 10))
    lines = text.strip().splitlines()
    assert code == 0
    assert text.count(QUOTA_ERROR) == 1
    assert f"error 10×  {QUOTA_ERROR}" in text
    assert f"10×  run / factory > {PICK}" in text
    for run_id in range(1, 11):
        assert f"actions/runs/{run_id}" in text
    assert len([line for line in lines if "actions/runs/" in line]) == 10
    unselected = next(line for line in lines if "actions/runs/2" in line)
    assert "lab/m" in unselected
    assert len(lines) == 16


def test_failures_heterogeneous_group_prints_each_distinct_error_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors = [
        "alpha quota exhausted resets soon",
        "bravo throttle cools down shortly",
        "charlie provider refused the request",
        "delta budget spent until tomorrow",
        "echo capacity full in this region",
    ]
    code, text = _cli(["failures", "--since", "10h"], monkeypatch, hub=RunsHub(errors))
    assert code == 0
    for error in errors:
        assert text.count(error) == 1
        assert f"error 1×  {error}" in text
    for run_id in range(1, 6):
        assert f"actions/runs/{run_id}" in text


def test_failures_single_run_group_keeps_its_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = _cli(["failures", "--since", "10h"], monkeypatch, hub=RunsHub([QUOTA_ERROR]))
    lines = text.strip().splitlines()
    assert code == 0
    assert text.count(QUOTA_ERROR) == 1
    assert f"1×  run / factory > {PICK}" in text
    assert f"error 1×  {QUOTA_ERROR}" in text
    assert "recorded as: 1 provider out of quota" in text
    run_lines = [line for line in lines if "actions/runs/1" in line]
    assert len(run_lines) == 1
    assert "pr:1" in run_lines[0]
