"""startup_failure alert: runs GitHub refused to start, grouped by workflow and event."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from rotisserie.factory_console.github import GitHubError, Obj
from rotisserie.factory_console.service import alerts, failures, startup_failures, turning
from rotisserie.factory_console.tracker import Clock

NOW = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)


def run(
    name: str, event: str, minutes_ago: int, run_id: int, conclusion: str = "startup_failure"
) -> Obj:
    created = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "id": run_id,
        "name": name,
        "event": event,
        "conclusion": conclusion,
        "created_at": created,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


class Hub:
    repo = "o/r"

    def __init__(self, runs: list[Obj] | None = None, error: str = "") -> None:
        self.runs = runs or []
        self.error = error
        self.paths: list[str] = []

    def repo_api(self, path: str, **_: object) -> object:
        self.paths.append(path)
        if path.startswith("actions/runs"):
            if self.error:
                raise GitHubError(self.error)
            return {"workflow_runs": self.runs}
        if path.startswith("pulls?state=open"):
            return []
        return []


def test_no_startup_failures_raise_nothing() -> None:
    hub = Hub([run("CI", "push", 5, 1, conclusion="success")])
    assert startup_failures.check(hub, NOW) == []  # type: ignore[arg-type]
    assert len(hub.paths) == 1


def test_failures_group_by_workflow_and_event_with_count_and_latest_url() -> None:
    runs = [
        run("CI", "pull_request_target", 90, 1),
        run("CI", "pull_request_target", 10, 3),
        run("CI", "pull_request_target", 40, 2),
        run("Deploy", "pull_request_target", 30, 4),
        run("CI", "push", 20, 5),
    ]
    found = startup_failures.check(Hub(runs), NOW)  # type: ignore[arg-type]
    assert [a.kind for a in found] == ["startup-failure"] * 3
    top = found[0]
    assert top.key == "startup-failure:CI:pull_request_target"
    assert top.text.startswith("3 startup_failure runs of CI on pull_request_target")
    assert "https://github.com/o/r/actions/runs/3" in top.text
    assert "runs/1" not in top.text and "runs/2" not in top.text
    assert {a.key for a in found} == {
        "startup-failure:CI:pull_request_target",
        "startup-failure:Deploy:pull_request_target",
        "startup-failure:CI:push",
    }


def test_runs_outside_the_lookback_or_other_conclusions_are_ignored() -> None:
    runs = [run("CI", "push", 121, 1), run("CI", "push", 5, 2, conclusion="failure")]
    assert startup_failures.check(Hub(runs), NOW) == []  # type: ignore[arg-type]


def test_the_read_is_one_bounded_filtered_call() -> None:
    hub = Hub()
    startup_failures.check(hub, NOW)  # type: ignore[arg-type]
    assert hub.paths == [
        "actions/runs?status=startup_failure&created=>=2026-12-08T17:00:00Z&per_page=100"
    ]


def test_an_api_error_degrades_to_an_unavailable_alert_instead_of_crashing() -> None:
    found = startup_failures.check(Hub(error="HTTP 502"), NOW)  # type: ignore[arg-type]
    assert [a.kind for a in found] == ["check-unavailable"]
    assert "unavailable" in found[0].text and "HTTP 502" in found[0].text


def test_the_alert_set_and_json_include_startup_failures(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(failures, "worker_failures", lambda *_a, **_k: [])
    monkeypatch.setattr(turning, "gather", lambda *_a, **_k: object())
    monkeypatch.setattr(
        turning,
        "assess",
        lambda _found: type("V", (), {"to_dict": lambda self: {"verdict": "turning"}})(),
    )
    hub = Hub([run("CI", "pull_request_target", 5, 9)])
    found = alerts.check(hub, clock=Clock(now=lambda: NOW))  # type: ignore[arg-type]
    payload = json.loads(json.dumps({"alerts": [a.to_dict() for a in found]}))
    assert [a["kind"] for a in payload["alerts"]] == ["startup-failure"]
    assert payload["alerts"][0]["key"] == "startup-failure:CI:pull_request_target"


def test_a_single_run_is_singular() -> None:
    found = startup_failures.check(Hub([run("CI", "push", 5, 1)]), NOW)  # type: ignore[arg-type]
    assert found[0].text.startswith("1 startup_failure run of CI")


def test_a_truncated_read_says_counts_are_lower_bounds() -> None:
    class Big(Hub):
        def repo_api(self, path: str, **_: object) -> object:
            return {"total_count": 250, "workflow_runs": self.runs}

    found = startup_failures.check(Big([run("CI", "push", 5, 1)]), NOW)  # type: ignore[arg-type]
    assert "of 250 runs" in found[0].text
    whole = startup_failures.startup_alerts([run("CI", "push", 5, 1)], NOW, total=1)
    assert "250" not in whole[0].text and "lower bound" not in whole[0].text


def test_follow_neither_clears_nor_repeats_failures_across_a_failed_read() -> None:
    runs = [run("CI", "push", 5, 1)]
    good = startup_failures.check(Hub(runs), NOW)  # type: ignore[arg-type]
    bad = startup_failures.check(Hub(error="HTTP 502"), NOW)  # type: ignore[arg-type]
    first = alerts.carry_over({}, good)
    assert [c for c, _ in alerts.changes({}, first)] == ["alert"]
    previous = {a.key: a for a in first}
    second = alerts.carry_over(previous, bad)
    changes = alerts.changes(previous, second)
    assert [(c, a.kind) for c, a in changes] == [("alert", "check-unavailable")]
    previous = {a.key: a for a in second}
    third = alerts.carry_over(previous, good)
    assert [(c, a.kind) for c, a in alerts.changes(previous, third)] == [
        ("cleared", "check-unavailable")
    ]
