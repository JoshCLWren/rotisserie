"""Readers for the actual roster script invoked by the dispatcher workflow."""

from pathlib import Path
from textwrap import indent

import yaml

from tests.workflow_files import adopter_view, own_steps

FACTORY = Path(__file__).resolve().parents[1]
WORKFLOW_NAME = "fixed-model-factory-dispatch.yml"
RUN_COMMAND = "bash .github/scripts/factory-dispatch-roster-pass.sh"
ROSTER_SCRIPT = FACTORY / ".github/scripts/factory-dispatch-roster-pass.sh"


def roster_dispatch_source() -> str:
    """Read the shipped body, but fail if the caller stops invoking it."""
    workflow = yaml.safe_load(adopter_view(WORKFLOW_NAME))
    step = next(
        step
        for step in own_steps(workflow["jobs"]["dispatch"])
        if step.get("name") == "Resolve and dispatch fixed workers"
    )
    assert step["run"] == RUN_COMMAND
    return ROSTER_SCRIPT.read_text(encoding="utf-8")


def workflow_with_roster_source() -> str:
    """Inspect shell operations in workflow order, including the invoked body."""
    workflow = adopter_view(WORKFLOW_NAME)
    invocation = f"        run: {RUN_COMMAND}\n"
    assert workflow.count(invocation) == 1
    return workflow.replace(
        invocation, "        run: |\n" + indent(roster_dispatch_source(), "          ")
    )
