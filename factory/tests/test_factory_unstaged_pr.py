"""The contradiction sweep routes only genuinely unheld open PRs to review."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


@pytest.fixture(scope="module")
def controller() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_unstaged", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def pr(*names: str, **fields: Any) -> dict[str, Any]:
    return {
        "number": 21,
        "state": "open",
        "draft": False,
        "body": "",
        "labels": [{"name": name} for name in names],
        "pull_request": {},
        "head": {"ref": "astra/821"},
        **fields,
    }


@pytest.fixture
def harness(controller: ModuleType, monkeypatch: pytest.MonkeyPatch):
    """Run the real replacement path, with GitHub and the stage store faked."""
    import factory_state_ledger as ledger
    import factory_turso_stage

    state: dict[str, Any] = {
        "live": pr("factory", "factory:unowned"),
        "linked": pr("factory", "factory:unowned", number=4),
        "writes": [],
        "leases": {},
        "released": [],
        "refreshed": [],
    }
    state["linked"].pop("pull_request")
    monkeypatch.setattr(
        controller, "target_json", lambda n: dict(state["live"] if n == 21 else state["linked"])
    )
    monkeypatch.setattr(
        controller, "live_pr_state", lambda n: dict(state.get("pr_live", state["live"]))
    )
    monkeypatch.setattr(
        controller,
        "refresh_discovery_after_label_change",
        lambda *args: state["refreshed"].append(args),
    )
    monkeypatch.setattr(ledger, "enabled", lambda: True)
    monkeypatch.setattr(ledger, "leased_issue_numbers", lambda repo: state.get("leased", set()))

    def acquire(repo, holder, n, ttl):
        if n in state.get("leased", set()) or n in state["leases"]:
            return None
        token = f"operation-{n}"
        state["leases"][n] = {
            "claim_id": token,
            "active": True,
            "operation": holder,
            "targets": [n],
            "expires_at": (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat(),
        }
        return token

    def release(repo, n, token, reason):
        if state["leases"].get(n, {}).get("claim_id") == token:
            del state["leases"][n]
            state["released"].append(n)
            return True
        return False

    monkeypatch.setattr(ledger, "acquire_operation_lease", acquire)
    monkeypatch.setattr(ledger, "release_operation_lease", release)
    monkeypatch.setattr(ledger, "target_lease", lambda repo, n: state["leases"].get(n))
    monkeypatch.setattr(
        ledger,
        "list_leases",
        lambda repo: (
            list(state["leases"].values())
            + [
                {"active": True, "targets": [n], "claim_id": "other"}
                for n in state.get("leased", set())
            ]
        ),
    )
    monkeypatch.setattr(
        factory_turso_stage,
        "read_projection_facts",
        lambda repo: (state.get("held", {}), state.get("stages", {})),
    )

    def write(args: list[str], *, input_json: dict[str, Any], **kw: Any) -> str:
        assert args == [
            "api",
            "--method",
            "PUT",
            f"repos/{controller.REPO}/issues/21/labels",
            "--input",
            "-",
        ]
        state["writes"].append(input_json["labels"])
        state["live"]["labels"] = [{"name": name} for name in input_json["labels"]]
        return "{}"

    monkeypatch.setattr(controller, "run_gh", write)
    return state


@pytest.mark.parametrize(
    "initial", [("factory", "factory:unowned"), ("factory", "via:chatgpt/astra")]
)
def test_routes_unstaged_pr_and_second_pass_is_noop(controller, harness, initial) -> None:
    harness["live"] = pr(*initial)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    expected = set(initial) | {"factory:unowned", "factory:review"}
    assert [set(labels) for labels in harness["writes"]] == [expected]
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert len(harness["writes"]) == 1


def test_issue_same_labels_unchanged(controller, harness) -> None:
    item = pr("factory", "factory:unowned")
    assert controller.reconcile_contradictory_labels([item], []) == []
    assert harness["writes"] == []


@pytest.mark.parametrize(
    "item",
    [
        pr("factory", "factory:unowned", draft=True),
        pr("factory", "factory:unowned", draft=None),
        pr("factory", "factory:unowned", body="<!-- factory-execution:manual-only -->"),
        pr("factory", "factory:unowned", "agent:worker"),
        pr("factory", "factory:unowned", "factory:blocked"),
        pr("factory", "factory:unowned", "factory:parked"),
        pr("factory", "factory:local"),
        pr("factory", "factory:42"),
        pr("factory:unowned"),
        pr("factory", "factory:unowned", "needs-human"),
        pr("factory", "factory:unowned", "factory:migration-wait"),
        pr("factory", "factory:unowned", "factory:cooling"),
        pr("factory", "factory:unowned", "factory:duplicate"),
        pr("factory", "factory:unowned", "factory:review"),
        pr("factory", "factory:unowned", state="closed"),
    ],
)
def test_held_prs_unchanged(controller, harness, item) -> None:
    harness["live"] = item
    assert controller.reconcile_contradictory_labels([], [item]) == []
    assert harness["writes"] == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("leased", {21}),
        ("leased", {4}),
        ("held", {21: [{"active": True}]}),
        ("stages", {21: ("factory:ci", "recorded")}),
        ("stages", {21: (None, "recorded")}),
        ("stages", {21: ("factory:review", "inferred")}),
    ],
)
def test_store_protects_live_claims_and_existing_stage(controller, harness, key, value) -> None:
    harness["live"]["body"] = "Closes #4"
    harness[key] = value
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"]


@pytest.mark.parametrize(
    "fresh",
    [
        pr("factory", "factory:unowned", "factory:review"),
        pr("factory", "factory:unowned", draft=True),
        pr("factory", "factory:unowned", state="closed"),
        pr("factory", "factory:unowned", body="manual-only"),
    ],
)
def test_live_drift_prevents_mutation(controller, harness, fresh) -> None:
    old = dict(harness["live"])
    harness["pr_live"] = fresh
    assert controller.reconcile_contradictory_labels([], [old]) == []
    assert not harness["writes"]


def test_unknown_store_read_never_writes(controller, harness, monkeypatch) -> None:
    import factory_turso_stage

    def fail(repo: str):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(factory_turso_stage, "read_projection_facts", fail)
    with pytest.raises(RuntimeError, match="unavailable"):
        controller.reconcile_contradictory_labels([], [dict(harness["live"])])
    assert not harness["writes"]


@pytest.mark.parametrize(
    "name", ["factory:local", "factory:claimed", "agent:other", "factory:42", "factory:parked"]
)
def test_linked_visible_hold_is_not_normalized(controller, harness, name) -> None:
    harness["live"]["body"] = "Closes #4"
    harness["linked"]["labels"].append({"name": name})
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"]


def test_without_store_no_unfenced_write(controller, harness, monkeypatch) -> None:
    import factory_state_ledger as ledger

    monkeypatch.setattr(ledger, "enabled", lambda: False)
    monkeypatch.setattr(ledger, "required", lambda: False)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"]


@pytest.mark.parametrize(
    "labels",
    [
        [{"name": "factory"}, {"name": ""}],
        [{"name": "factory"}, {"name": 4}],
        [{"name": "factory"}, {"name": "factory"}],
    ],
)
def test_malformed_inventory_does_not_abort_other_pr(controller, harness, labels) -> None:
    malformed = {"number": 99, "body": "", "isDraft": False, "labels": labels}
    assert controller.reconcile_contradictory_labels(
        [], [malformed, {"body": ""}, dict(harness["live"])]
    ) == [21]
    assert len(harness["writes"]) == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("number", 99),
        ("number", "21"),
        ("body", 4),
        ("labels", [{"name": "factory"}, {"name": ""}]),
        ("labels", [{"name": "factory"}, {"name": "factory"}]),
    ],
)
def test_malformed_live_target_is_never_written(controller, harness, key, value) -> None:
    old = dict(harness["live"])
    harness["live"][key] = value
    assert controller.reconcile_contradictory_labels([], [old]) == []
    assert not harness["writes"]


@pytest.mark.parametrize("applied", [False, True])
def test_uncertain_put_sent_once_and_confirmed_only_by_exact_readback(
    controller, harness, monkeypatch, applied
) -> None:
    import factory_claim_label_write as claim_labels
    import factory_crash

    def retry(command, call, **kw):
        result = call()
        if result.returncode:
            return call()
        return result

    monkeypatch.setattr(factory_crash, "gh_with_retry", retry)

    def write(args, *, input_json, **kw):
        command = ["gh", *args]

        def send():
            harness["writes"].append(input_json["labels"])
            if len(harness["writes"]) == 1:
                if applied:
                    harness["live"]["labels"] = [{"name": name} for name in input_json["labels"]]
                else:
                    harness["live"]["labels"] = [{"name": "factory"}, {"name": "factory:42"}]
                return subprocess.CompletedProcess(command, 1, "", "HTTP 502")
            raise AssertionError("stale label PUT was replayed")

        claim_labels.invoke(command, send, input_json, None)
        return "{}"

    monkeypatch.setattr(controller, "run_gh", write)
    result = controller.reconcile_contradictory_labels([], [dict(harness["live"])])
    assert len(harness["writes"]) == 1
    if applied:
        assert result == [21]
        assert harness["released"] == [21]
        assert len(harness["refreshed"]) == 1
    else:
        assert result == []
        assert harness["live"]["labels"] == [{"name": "factory"}, {"name": "factory:42"}]
        assert harness["released"] == []  # uncertain write stays fenced until its bounded expiry
        assert harness["refreshed"] == []


def test_partial_reservation_does_not_release_competitor(controller, harness) -> None:
    harness["live"]["body"] = "Closes #4"
    harness["leased"] = {21}
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert harness["released"] == [4]
    assert not harness["writes"]


def test_success_without_exact_readback_stays_unresolved(controller, harness, monkeypatch) -> None:
    def send(args, *, input_json, **kw):
        harness["writes"].append(input_json["labels"])
        return "{}"  # Do not change live state; a successful exit alone is not evidence.

    monkeypatch.setattr(controller, "run_gh", send)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert len(harness["writes"]) == 1
    assert not harness["refreshed"]
    assert not harness["released"]


def test_late_visible_linked_claim_refuses_before_write(controller, harness, monkeypatch) -> None:
    harness["live"]["body"] = "Closes #4"
    reads = 0

    def read(n):
        nonlocal reads
        if n == 21:
            return dict(harness["live"])
        reads += 1
        if reads == 3:
            harness["linked"]["labels"] = [{"name": "factory:local"}]
        return dict(harness["linked"])

    monkeypatch.setattr(controller, "target_json", read)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert reads == 3
    assert not harness["writes"]
    assert harness["released"] == [4, 21]


@pytest.mark.parametrize("acknowledged", [True, False])
def test_actual_disposable_store_operation_fences_both_targets(
    controller, tmp_path, monkeypatch, acknowledged
) -> None:
    import factory_state_ledger as ledger
    import factory_turso_stage

    from tests import turso_support as support

    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (_, repo):
        monkeypatch.setattr(controller, "REPO", repo)
        live = pr("factory", "factory:unowned", body="Closes #4")
        linked = pr("factory", "factory:unowned", number=4)
        linked.pop("pull_request")
        monkeypatch.setattr(controller, "target_json", lambda n: dict(live if n == 21 else linked))
        monkeypatch.setattr(controller, "live_pr_state", lambda n: dict(live))
        monkeypatch.setattr(controller, "refresh_discovery_after_label_change", lambda *args: None)
        attempts = []

        def send(args, *, input_json, **kw):
            attempts.append(input_json["labels"])
            for n in (4, 21):
                assert ledger.target_lease(repo, n)["operation"] == "unstaged-pr-review"
                assert ledger.acquire_operation_lease(repo, "competing-controller", n) is None
            if acknowledged:
                live["labels"] = [{"name": name} for name in input_json["labels"]]
            return "{}"

        monkeypatch.setattr(controller, "run_gh", send)
        result = controller.reconcile_contradictory_labels([], [dict(live)])
        assert len(attempts) == 1
        assert result == ([21] if acknowledged else [])
        for n in (4, 21):
            row = ledger.target_lease(repo, n)
            if acknowledged:
                assert row is None
            else:
                assert row and row["operation"] == "unstaged-pr-review"
        assert factory_turso_stage.read_projection_facts(repo)[1] == {}


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        (("factory", "factory:42", "factory:unowned"), {"factory", "factory:42"}),
        (("factory", "factory:local", "factory:unowned"), {"factory", "factory:local"}),
        (
            ("factory", "factory:42", "ralph-status:done"),
            {"factory", "factory:unowned", "ralph-status:done"},
        ),
    ],
)
def test_stageless_owner_contradictions_retain_existing_normalization(
    controller, harness, initial, expected, monkeypatch
) -> None:
    # Exercise the real existing writer as a trusted dispatcher, even under hosted CI.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(controller, "dispatcher_identity_verified", lambda: True)
    harness["live"] = pr(*initial)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    assert [set(labels) for labels in harness["writes"]] == [expected]
    # The legacy normalization must not acquire an operation lease or invent a review stage.
    assert not harness["leases"] and not harness["released"]


def test_refused_new_projection_does_not_fall_back_to_ordinary_repair(controller, harness) -> None:
    # This is also an old in-progress/unowned contradiction: the refused
    # new projection must not bypass its own fence through ordinary repair.
    harness["live"] = pr("factory", "factory:unowned", "ralph-status:in-progress")
    harness["leased"] = {21}
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"]


def test_stageless_competing_active_owners_are_not_guessed(controller, harness) -> None:
    harness["live"] = pr("factory", "factory:42", "factory:43", "factory:unowned")
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"] and not harness["leases"]


def test_stageless_external_claim_keeps_its_existing_ownership(controller, harness) -> None:
    harness["live"] = pr("factory", "factory:unowned", "factory:claimed", "via:chatgpt/astra")
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    assert [set(labels) for labels in harness["writes"]] == [
        {"factory", "factory:claimed", "via:chatgpt/astra"}
    ]
    assert not harness["leases"] and not harness["released"]


@pytest.mark.parametrize("initial", [(), ("via:chatgpt/astra",), ("bug",)])
def test_existing_enrollment_precedes_new_review_routing(controller, harness, initial) -> None:
    harness["live"] = pr(*initial)
    expected = set(initial) | {"factory", "factory:unowned"}
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    assert [set(labels) for labels in harness["writes"]] == [expected]
    assert not harness["leases"] and not harness["released"]
    # Only the next pass now sees an enrolled, eligible factory PR.
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    assert set(harness["writes"][-1]) == expected | {"factory:review"}
    assert harness["released"] == [21]
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert len(harness["writes"]) == 2


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        (("factory", "factory:claimed"), {"factory", "factory:unowned"}),
        (
            ("factory", "factory:unowned", "ralph-status:in-progress", "needs-human"),
            {"factory", "factory:unowned", "ralph-status:pending", "needs-human"},
        ),
    ],
)
def test_existing_held_normalizations_never_apply_new_review_stage(
    controller, harness, initial, expected
) -> None:
    # Preserve the exact old writer output, not a new review/claim operation.
    harness["live"] = pr(*initial)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    assert [set(labels) for labels in harness["writes"]] == [expected]
    assert not harness["leases"] and not harness["released"]
