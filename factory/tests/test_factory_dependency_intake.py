"""Regression coverage for dependency sequencing at the controller intake boundary."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

SPEC = importlib.util.spec_from_file_location(
    "factory_work_controller_dependency_intake",
    SCRIPTS / "factory-work-controller.py",
)
assert SPEC is not None and SPEC.loader is not None
controller = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = controller
SPEC.loader.exec_module(controller)


def test_controller_fetches_issue_bodies_before_dependency_ranking(monkeypatch):
    """Production intake must preserve ``Depends on`` declarations for ranking."""
    requested_args: list[str] = []
    bodies = {100: "", 200: "Depends on #100"}
    payload = [
        {"number": 100, "title": "Prerequisite", "labels": [{"name": "factory:unowned"}],
         "createdAt": "2026-09-05T00:00:00Z", "updatedAt": "2026-09-05T00:00:00Z"},
        {"number": 200, "title": "Dependent", "labels": [{"name": "factory:unowned"}],
         "createdAt": "2026-09-05T00:01:00Z", "updatedAt": "2026-09-05T00:01:00Z"},
    ]
    hydrated: list[int] = []

    def fake_gh_json(args: list[str], *, input_json: object | None = None) -> object:
        del input_json
        requested_args[:] = args
        return payload

    def fake_hydrate(repo, kind, rows, numbers, run=None):
        del repo, kind, run
        hydrated.extend(numbers)
        for row in rows:
            row["body"] = bodies[int(row["number"])]
        return len(numbers)

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    monkeypatch.setattr("factory_discovery.hydrate", fake_hydrate)

    issues = controller.list_issues()
    json_fields = requested_args[requested_args.index("--json") + 1].split(",")
    # The bulk scan is body-free; bodies arrive once, for the rows a decision reaches.
    assert "body" not in json_fields
    assert sorted(hydrated) == [100, 200]
    assert {int(row["number"]): row["body"] for row in issues} == bodies

    candidates = controller.build_candidates(issues, [])
    candidate_numbers = {candidate.number for candidate in candidates}
    assert 100 in candidate_numbers
    assert 200 not in candidate_numbers
