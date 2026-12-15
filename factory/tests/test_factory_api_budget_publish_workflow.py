"""Publisher must consume finalized, authenticated quota observations."""

from pathlib import Path

from tests.workflow_files import adopter_view

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT.parent / ".github" / "workflows"


def test_publisher_runs_after_observation_not_before_it() -> None:
    """The :10 publisher ran before the :17 observer and reported stale samples."""
    publisher = adopter_view("publish-factory-api-budgets.yml")
    observer = adopter_view("factory-api-quota-observation.yml")

    assert "name: Factory API Quota Observation" in observer
    assert "  workflow_run:" in publisher
    assert "workflows: ['Factory API Quota Observation']" in publisher
    assert "types: [completed]" in publisher
    assert "  schedule:" not in publisher
    assert "github.event.workflow_run.conclusion == 'success'" in publisher
    assert "github.event.workflow_run.head_branch == 'main'" in publisher
    assert "github.event_name == 'workflow_dispatch'" in publisher


def test_publisher_remains_explicitly_enabled_and_separately_scoped() -> None:
    """Event-driven publishing must not loosen source or destination permissions."""
    publisher = adopter_view("publish-factory-api-budgets.yml")
    assert "vars.FACTORY_OBSERVABILITY_ENABLED == 'true'" in publisher
    assert "github.ref == 'refs/heads/main'" in publisher
    assert "permission-actions: read" in publisher
    assert "permission-contents: write" in publisher
    assert "python3 -m scripts.sync_factory_quota" in publisher


def test_publisher_runs_at_the_observers_commit_and_accepts_its_alias() -> None:
    """A fixed publisher pin skipped every sample after the observer's alias changed."""
    import re

    publisher = adopter_view("publish-factory-api-budgets.yml")
    assert re.search(r"ref: [0-9a-f]{40}", publisher) is None
    assert "ref: ${{ job.workflow_sha }}" in publisher
    observer = (ROOT / ".github" / "scripts" / "factory-quota-observer.py").read_text()
    sync = (ROOT.parent / "scripts" / "sync_factory_quota.py").read_text()
    alias = re.search(r'PUBLIC_ALIAS = "([^"]+)"', sync)
    assert alias and f'"public_alias": "{alias.group(1)}"' in observer


def test_observation_wires_the_optional_provider_credential() -> None:
    """The provider budget is optional plumbing, not a required adopter secret."""
    observer = adopter_view("factory-api-quota-observation.yml")
    reusable = (
        ROOT.parent / ".github" / "workflows" / "factory-api-quota-observation.yml"
    ).read_text()
    assert "      OPENCODE_API_KEY:\n        required: false" in reusable
    assert "OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}" in observer
    caller = (
        ROOT.parent / "factory" / "install" / "callers" / "factory-api-quota-observation.yml"
    ).read_text()
    assert "OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}" in caller


def test_observation_reuses_the_shared_provider_budget_implementation() -> None:
    """One HTTP implementation serves the artifact and dispatch filtering."""
    observer = (ROOT / ".github" / "scripts" / "factory-quota-observer.py").read_text()
    assert (
        "from factory_provider_usage import" in observer
        or "import factory_provider_usage" in observer
    )
    assert "provider_go_usage" in observer
    overlay = (ROOT.parent / "factory" / "install" / "overlay-paths.txt").read_text()
    assert ".github/scripts/factory_provider_budget.py" in overlay or ".github/scripts/" in overlay
    assert ".github/scripts/factory_provider_usage.py" in overlay or ".github/scripts/" in overlay
