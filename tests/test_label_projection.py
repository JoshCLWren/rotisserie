"""Store-to-label projection, on a SQLite store file and an in-memory GitHub (#742)."""

from __future__ import annotations

import copy
import importlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from test_factory_console import FakeGitHub as FakeCli  # type: ignore[import-not-found]
from test_factory_console import GitHub, invoke

from rotisserie.control_contract import InvalidRequest, read_command
from rotisserie.domain import label_projection as domain
from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import label_projection as service

REPO = "owner/repo"


class FakeGitHub:
    repo = REPO

    def __init__(self, items: dict[int, list[str]]) -> None:
        self.items: dict[int, dict[str, Any]] = {
            number: {
                "number": number,
                "state": "open",
                "body": "",
                "labels": [{"name": name} for name in names],
            }
            for number, names in items.items()
        }
        self.writes: list[int] = []

    def listed(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self.items.values()))

    def labels(self, number: int) -> set[str]:
        return {label["name"] for label in self.items[number]["labels"]}

    def repo_api(self, path: str) -> dict[str, Any]:
        return copy.deepcopy(self.items[int(path.rsplit("/", 1)[1])])

    def replace_labels(self, number: int, labels: Sequence[str]) -> None:
        self.writes.append(number)
        self.items[number]["labels"] = [{"name": name} for name in labels]


def turso_core() -> ModuleType:
    """The store core the runtime modules import, found on the runtime's own path."""
    runtime.module("factory_turso_stage")
    return importlib.import_module("factory_turso_core")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.db"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    core = turso_core()
    core.use_store(None)
    yield core.store()
    core.use_store(None)


def worker_claim(worker: str, *numbers: int) -> str:
    """A live worker claim written by the store's own acquisition batch."""
    core = turso_core()
    claims = importlib.import_module("factory_turso_claims")
    token = f"claim-{worker}"
    core.store().batch(
        claims.claim_statements(
            REPO, worker, list(numbers), 600, token, "test", external_wip_seen=None, cap=None
        )
    )
    return token


def run(github: FakeGitHub, mode: str) -> dict[str, Any]:
    return service.reconcile(github, mode, github.listed())  # type: ignore[arg-type]


def test_labels_that_match_the_store_give_no_drift(store: Any) -> None:
    token = worker_claim("7", 1)
    runtime.module("factory_turso_stage").record_stage(REPO, 1, "factory:building", token)
    github = FakeGitHub(
        {1: ["factory", "factory:7", "factory:building"], 2: ["factory", "factory:unowned"]}
    )
    github.items[3] = {**github.items[2], "number": 3, "labels": [{"name": "bug"}]}
    assert run(github, "enforce")["drift"] == []
    assert github.writes == []


def test_a_leased_pr_showing_unowned_gets_its_owner_and_keeps_human_labels(store: Any) -> None:
    # comic-pile PRs #7672, #7721, #7735: unowned labels over live worker leases.
    worker_claim("12", 7672)
    human = ["ralph-priority:high", "bug", "epic:roll", "area:api", "via:local/x", "needs-human"]
    github = FakeGitHub({7672: ["factory", "factory:unowned", "factory:review", *human]})
    run(github, "enforce")
    assert github.labels(7672) == {"factory", "factory:12", "factory:review", *human}


@pytest.mark.parametrize("number", [7708, 7677])
def test_claimed_and_unowned_together_drops_unowned(store: Any, number: int) -> None:
    github = FakeGitHub({number: ["factory", "factory:claimed", "factory:unowned"]})
    run(github, "enforce")
    assert github.labels(number) == {"factory", "factory:claimed"}


def test_a_stale_owner_and_recorded_stage_are_corrected_once(store: Any) -> None:
    token = worker_claim("7", 1)
    runtime.module("factory_turso_stage").record_stage(REPO, 1, "factory:review", token)
    github = FakeGitHub({1: ["factory", "factory:9", "factory:building", "bug"]})
    first = run(github, "enforce")
    assert github.labels(1) == {"factory", "factory:7", "factory:review", "bug"}
    assert [row["target"] for row in first["applied"]] == ["issue:1"]
    second = run(github, "enforce")
    assert second["drift"] == [] and github.writes == [1]


def test_shadow_reports_drift_and_writes_nothing(store: Any) -> None:
    github = FakeGitHub({1: ["factory", "factory:9"]})
    report = run(github, "shadow")
    assert report["drift"] == [
        {"target": "issue:1", "add": ["factory:unowned"], "remove": ["factory:9"], "notes": []}
    ]
    assert github.writes == []


def test_an_inferred_stage_never_changes_a_stage_label(store: Any) -> None:
    github = FakeGitHub({1: ["factory", "factory:unowned", "factory:review"]})
    assert service.backfill(github, github.listed()) == [1]  # type: ignore[arg-type]
    github.items[1]["labels"][2] = {"name": "factory:ci"}
    assert run(github, "enforce")["drift"] == []
    assert github.writes == []


def test_backfill_observes_an_absent_stage_without_overwriting_records(store: Any) -> None:
    github = FakeGitHub(
        {
            1: ["factory", "factory:unowned", "factory:review"],
            2: ["factory", "factory:unowned", "factory:review"],
        }
    )
    stage = runtime.module("factory_turso_stage")
    token = worker_claim("7", 2)
    assert stage.record_stage(REPO, 2, "factory:ready", token)
    assert service.backfill(github, github.listed()) == [1]  # type: ignore[arg-type]
    github.items[1]["labels"].pop()
    github.items[2]["labels"].pop()

    assert service.backfill(github, github.listed()) == [1]  # type: ignore[arg-type]
    assert stage.read_projection_facts(REPO)[1] == {
        1: (None, "inferred"),
        2: ("factory:ready", "recorded"),
    }
    assert service.backfill(github, github.listed()) == []  # type: ignore[arg-type]
    assert all(row["target"] != "issue:1" for row in run(github, "shadow")["drift"])
    assert github.writes == []


def test_backfill_skips_ambiguous_or_ineligible_observations(store: Any) -> None:
    stage = runtime.module("factory_turso_stage")
    github = FakeGitHub(
        {
            1: ["factory", "factory:review"],
            2: ["factory", "factory:review", "factory:ready"],
            3: ["bug"],
            4: ["factory", "factory:review"],
            5: ["factory", "factory:review"],
            6: ["factory", "factory:review"],
            7: ["factory", "factory:review"],
            8: ["factory", "factory:review"],
            9: ["factory", "factory:blocked", "factory:review"],
            10: ["factory", "ralph-status:done", "factory:review"],
            11: ["factory", "factory:unowned"],
            12: ["factory", "factory:review"],
        }
    )
    github.items[4]["state"] = "closed"
    github.items[5]["body"] = "<!-- factory-execution:manual-only -->"
    github.items[6]["labels"] = [{"name": "factory"}, {}]
    github.items[7].pop("body")
    github.items[8].pop("labels")

    listed = github.listed()
    listed.append({**github.items[12], "labels": [{"name": "factory:ready"}]})
    assert service.backfill(github, listed) == [1, 11]  # type: ignore[arg-type]
    assert stage.read_projection_facts(REPO)[1] == {
        1: ("factory:review", "inferred"),
        11: (None, "inferred"),
    }
    assert github.writes == []


@pytest.mark.parametrize(
    "bad_labels",
    [
        ["factory", ""],
        ["factory", "   "],
        ["factory", "factory:ready", "factory:ready"],
        ["factory", "factory"],
        ["factory", "wontfix"],
        ["factory", "invalid"],
        ["factory", "duplicate"],
    ],
)
def test_backfill_retains_inferred_stage_for_invalid_label_observation(
    store: Any, bad_labels: list[str]
) -> None:
    stage = runtime.module("factory_turso_stage")
    github = FakeGitHub({1: ["factory", "factory:review"]})
    assert service.backfill(github, github.listed()) == [1]  # type: ignore[arg-type]
    github.items[1]["labels"] = [{"name": name} for name in bad_labels]
    assert service.backfill(github, github.listed()) == []  # type: ignore[arg-type]
    assert stage.read_projection_facts(REPO)[1] == {1: ("factory:review", "inferred")}
    assert github.writes == []


def test_backfill_does_not_write_when_store_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub({1: ["factory", "factory:review"]})
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    turso_core().use_store(None)
    with pytest.raises(service.StoreRefused):
        service.backfill(github, github.listed())  # type: ignore[arg-type]
    assert github.writes == []


def test_the_enforce_fence_is_released_after_the_write(store: Any) -> None:
    github = FakeGitHub({1: ["factory", "factory:9"]})
    run(github, "enforce")
    assert importlib.import_module("factory_turso_leases").target_lease(REPO, 1) is None


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"labels": [{"name": "factory"}, {"name": "factory:9"}, {}]},
        {"labels": [{"name": "factory"}, {"name": "factory:9"}, {"name": ""}]},
        {"labels": [{"name": "factory"}, {"name": "factory:9"}, {"name": "factory:9"}]},
        {"body": 9},
        {"number": 2},
        {"pull_request": {}},
        {"pull_request": None},
        {"state": "unknown"},
    ],
)
def test_bad_live_reread_never_replaces_labels(
    monkeypatch: pytest.MonkeyPatch, bad_fields: dict[str, Any]
) -> None:
    github = FakeGitHub({1: ["factory", "factory:9", "human"]})
    listed = github.listed()[0]
    github.items[1].update(bad_fields)
    released: list[str] = []

    class Ledger:
        @staticmethod
        def acquire_operation_lease(repo: str, holder: str, number: int) -> str:
            return "test-operation"

        @staticmethod
        def release_operation_lease(repo: str, number: int, token: str, reason: str) -> None:
            released.append(token)

    original_module = runtime.module
    monkeypatch.setattr(
        runtime,
        "module",
        lambda name: Ledger if name == "factory_state_ledger" else original_module(name),
    )
    monkeypatch.setattr(service, "_facts_from_store", lambda repo: ({}, {}))
    written, reason = service._apply(github, listed)  # type: ignore[arg-type]
    assert written is None
    assert "incomplete or mismatched" in reason
    assert github.writes == []
    assert released == ["test-operation"]


def test_the_write_is_planned_from_the_live_labels(store: Any) -> None:
    github = FakeGitHub({1: ["factory", "factory:9"]})
    listed = github.listed()
    github.items[1]["labels"].append({"name": "added-by-a-person"})
    service.reconcile(github, "enforce", listed)  # type: ignore[arg-type]
    assert github.labels(1) == {"factory", "factory:unowned", "added-by-a-person"}


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_an_unreadable_store_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    turso_core().use_store(None)
    github = FakeGitHub({1: ["factory", "factory:9"]})
    with pytest.raises(service.StoreRefused):
        run(github, mode)
    assert github.writes == []


def test_the_mode_defaults_to_off_which_reads_nothing() -> None:
    assert service.mode_from(None, {}) == "off"
    assert service.mode_from("", {service.MODE_ENV: "shadow"}) == "shadow"
    with pytest.raises(ValueError, match="must be one of"):
        service.mode_from(None, {service.MODE_ENV: "on"})
    assert run(FakeGitHub({1: ["factory:9"]}), "off")["drift"] == []


@pytest.mark.parametrize(
    ("holder", "labels", "expected"),
    [
        ("label-claim", ["factory", "factory:unowned"], ["factory", "factory:claimed"]),
        ("external", ["factory", "factory:unowned"], ["factory"]),
        ("unsettled", ["factory", "factory:unowned"], ["factory", "factory:unowned"]),
        ("none", ["factory", "factory:local"], ["factory", "factory:local"]),
        # A lone agent label is a claim request, not an owner to clear.
        ("none", ["factory", "agent:codex"], ["factory", "agent:codex"]),
        ("none", ["factory", "factory:9", "agent:codex"], ["factory", "agent:codex"]),
        (
            "none",
            ["factory", "factory:unowned", "agent:codex"],
            ["factory", "agent:codex"],
        ),
        ("none", ["factory", "factory:unowned", "factory:blocked", "factory:review"], None),
        (
            "none",
            ["factory", "factory:unowned", "factory:building"],
            ["factory", "factory:unowned"],
        ),
    ],
)
def test_holder_and_hold_rules(holder: Any, labels: list[str], expected: list[str] | None) -> None:
    result = domain.project(domain.ItemFacts(frozenset(labels), domain.Holder(holder)))
    assert result.expected == frozenset(labels if expected is None else expected)
    again = domain.project(domain.ItemFacts(result.expected, domain.Holder(holder)))
    assert not again.drift


@pytest.mark.parametrize(
    ("holder", "labels", "expected"),
    [
        (
            domain.Holder("external", label="agent:codex"),
            ["factory", "factory:unowned"],
            ["factory", "agent:codex"],
        ),
        (
            domain.Holder("external", label="agent:codex"),
            ["factory", "factory:unowned", "agent:other"],
            ["factory", "agent:codex"],
        ),
        (
            domain.Holder("external", label="agent:codex"),
            ["factory", "factory:unowned", "factory:9"],
            ["factory", "agent:codex"],
        ),
        (
            domain.Holder("external"),
            ["factory", "factory:unowned", "agent:codex"],
            ["factory", "agent:codex"],
        ),
        (
            domain.Holder("worker", "7"),
            ["factory", "factory:unowned", "agent:codex"],
            ["factory", "factory:7"],
        ),
        (
            domain.Holder("label-claim", label="factory:claimed"),
            ["factory", "factory:unowned", "agent:codex"],
            ["factory", "factory:claimed"],
        ),
    ],
)
def test_an_agent_label_follows_the_store_holder(
    holder: domain.Holder, labels: list[str], expected: list[str]
) -> None:
    result = domain.project(domain.ItemFacts(frozenset(labels), holder))
    assert result.expected == frozenset(expected)
    again = domain.project(domain.ItemFacts(result.expected, holder))
    assert not again.drift


def test_the_holder_maps_store_clients_to_owner_labels() -> None:
    assert service._holder([{"kind": "target", "external": 1, "client": "agent.codex"}]) == (
        domain.Holder("external", label="agent:codex")
    )
    assert service._holder([{"kind": "target", "external": 1, "client": "label"}]) == (
        domain.Holder("label-claim", label="factory:claimed")
    )
    assert service._holder([{"kind": "target", "active": 1, "worker": "7"}]) == (
        domain.Holder("worker", "7")
    )


def test_the_projected_labels_match_the_factory_policy() -> None:
    policy = runtime.module("factory_work_policy")
    assert set(domain.STAGE_LABELS) | {"factory:blocked"} == policy.STAGE_LABELS
    stages = runtime.module("factory_turso_stage").STAGES
    assert stages == domain.STAGE_LABELS


def test_the_command_is_off_by_default_and_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeCli()
    monkeypatch.delenv(service.MODE_ENV, raising=False)
    monkeypatch.setattr(GitHub, "_run", lambda _self, args, **_options: gh(_self, args))
    code, out = invoke(["labels", "--projection"])
    assert code == 0 and "Off: nothing was read or written" in out
    assert gh.calls == []
    code, out = invoke(["labels", "--projection", "shadow", "--via", "github"])
    assert code != 0 and "on their own" in out


def test_the_older_outside_claim_on_a_linked_pair_is_released(store: Any) -> None:
    ledger = importlib.import_module("factory_state_ledger")
    core = turso_core()

    def reserve(actor: str, client: str, number: int, target: str) -> str:
        claim = ledger.reserve_external(
            REPO,
            actor,
            client,
            [number],
            target=target,
            action="review",
            head=None,
            observed_wip=0,
            wip_limit=8,
            offer_at="2026-11-22T00:00:00+00:00",
        )
        assert claim["status"] == "reserved"
        return str(claim["claim_id"])

    older = reserve("alice", "agent.old", 1, "issue:1")
    newer = reserve("bob", "agent.new", 2, "pr:2")
    core.store().batch(
        [
            (
                "UPDATE factory_lease SET acquired_at = 100 WHERE claim_id = :claim",
                {"claim": older},
            ),
            (
                "UPDATE factory_lease SET acquired_at = 200 WHERE claim_id = :claim",
                {"claim": newer},
            ),
        ]
    )
    github = FakeGitHub({1: ["factory", "agent:old"], 2: ["factory", "agent:new"]})
    github.items[2].update({"body": "Closes #1", "pull_request": {}})

    report = run(github, "enforce")

    assert report["resolved"] == [{"target": "issue:1", "status": "revoked", "reason": ""}]
    assert ledger.external_holder(REPO, 1) is None
    assert ledger.external_holder(REPO, 2) is not None


def test_projection_with_a_number_reads_only_that_item(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeCli()
    gh.routes[r"repos/acme/widgets/issues/1$"] = {
        "number": 1,
        "state": "open",
        "body": "",
        "labels": [{"name": "factory"}, {"name": "factory:unowned"}],
    }
    monkeypatch.setattr(GitHub, "_run", lambda _self, args, **_options: gh(_self, args))
    code, out = invoke(["labels", "--projection", "shadow", "1"])
    assert code == 0 and "Label projection (shadow)" in out
    called = [" ".join(call) for call in gh.calls]
    assert any("repos/acme/widgets/issues/1" in call for call in called)
    assert not any("issues?state=open" in call for call in called)


def test_only_the_shadow_report_is_a_control_room_read() -> None:
    assert read_command("labels", {"projection": "shadow"}) == ["labels", "--projection", "shadow"]
    for query in ({"projection": "enforce"}, {"projection": "shadow", "target": "issue:1"}):
        with pytest.raises(InvalidRequest):
            read_command("labels", query)
