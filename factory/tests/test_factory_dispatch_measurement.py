"""An explicit store measurement run never shares or evicts another lane."""

import yaml
from tests.workflow_files import adopter_view, resolved_group


def test_explicit_measurement_cannot_be_evicted_by_unrelated_ingress():
    workflow = yaml.safe_load(adopter_view("fixed-model-factory-dispatch.yml"))
    group = workflow["concurrency"]["group"]
    # A measurement run gets its own run-unique group; targeted work its own
    # target/action group. Roster passes are run-unique at ingress too, and
    # no lane falls back to one shared ingress group any more.
    assert "inputs.measure && format('factory-measure-{0}', github.run_id)" in group
    assert "inputs.target && format('factory-target-{0}-{1}', inputs.target" in group
    assert group.endswith("|| format('factory-dispatch-run-{0}', github.run_id) }}")
    assert workflow["concurrency"]["cancel-in-progress"] is False
    job_group = workflow["jobs"]["dispatch"]["concurrency"]["group"]
    assert resolved_group(group, {"mode": "roster"}, github={"run_id": "111"}) != resolved_group(
        group, {"mode": "roster"}, github={"run_id": "222"}
    )
    assert resolved_group(job_group, {}) == "fixed-model-factory-dispatch-roster"
    assert resolved_group(job_group, {"measure": "true"}, github={"run_id": "7"}) == (
        "fixed-model-factory-dispatch-measure-7"
    )
