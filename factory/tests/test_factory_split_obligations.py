"""Exercise persisted split identities, transfers and completion in the bounded test store."""

from datetime import UTC, datetime

import factory_deps as deps
import factory_ready as ready
import factory_split_identity as identity
import factory_turso_external as external
import factory_work_policy_candidates as candidates
import pytest
from tests import test_factory_self_heal_split as lifecycle
from tests.test_factory_self_heal_split import Hub, record_plan, sweep
from tests.test_factory_split_plan import PARENT

# Parametrized over the repository's isolated SQLite and libSQL fixtures.
env = lifecycle.env


class ClosureHub(Hub):
    closed_by = ""
    parent_reason = ""

    def graphql(self, query: str, **variables: object):
        data = super().graphql(query, **variables)
        rows = data["data"]["repository"]
        if self.parent_reason:
            rows["parent"] = {"state": "CLOSED", "stateReason": self.parent_reason}
        for number in self.states:
            rows[f"c{number}"]["closure"] = {"nodes": [{"actor": {"login": self.closed_by}}]}
        return data


def completed_children(repo, first="COMPLETED"):
    record_plan(repo)
    hub = ClosureHub(repo)
    assert sweep(repo, hub)[0]["children"] == [5001, 5002, 5003]
    hub.states = {n: ("CLOSED", "COMPLETED") for n in (5001, 5002, 5003)}
    hub.states[5001] = ("CLOSED", first)
    hub.writes.clear()
    return hub


def test_partial_and_done_split_parents_cannot_receive_a_new_offer_or_claim(env):
    _, repo = env
    parent = {"number": PARENT, "labels": [{"name": "factory:unowned"}]}
    other = {**parent, "number": PARENT + 1, "_split_hold": "forged body or cache"}
    before, sibling = identity.annotate(repo, [parent, other])
    assert candidates.issue_is_static_candidate(before, set())
    assert "_split_hold" not in sibling
    record_plan(repo)
    hub = Hub(repo)
    for stage in ("partial", "done"):
        if stage == "done":
            assert sweep(repo, hub)[0]["status"] == "split done"
        held, sibling = identity.annotate(repo, [parent, other])
        frontier = ready.pool([held, sibling], [], attempt_records=[], operator_force=True)
        assert frontier.held[f"issue:{PARENT}"] == identity.HOLD
        assert all(item.number != PARENT for item in frontier.candidates)
        assert not candidates.issue_is_static_candidate(held, set())
        assert candidates.issue_is_static_candidate(sibling, set())
        why = candidates.explain_issue_report(
            PARENT, held, issues=[held, sibling], prs=[], no_diff_attempts={},
            intake=None, open_blocker=None,
        )
        assert not why["eligible"] and identity.HOLD in why["reasons"]
        claim = external.reserve_external(
            repo, "operator", "cli", [PARENT], target=f"issue:{PARENT}",
            action="implement", head=None, observed_wip=0, wip_limit=3,
            offer_at=datetime.now(UTC).isoformat(),
        )
        assert claim["status"] == "conflict" and claim["reason"] == "split_parent_acceptance"
    assert len(hub.created) == 3


def test_completed_split_event_releases_parent_hold(env):
    _, repo = env
    hub = completed_children(repo)
    result = sweep(repo, hub)[0]
    assert result["status"].startswith("complete:")
    annotated = identity.annotate(repo, [{"number": PARENT}])[0]
    assert "_split_hold" not in annotated


def test_post_merge_closing_keyword_cannot_bypass_split_parent_acceptance(env, monkeypatch):
    import factory_post_merge_closure as closure

    _, repo = env
    record_plan(repo)
    issue = {"state": "OPEN", "labels": [], "body": "Implement the feature."}
    monkeypatch.setattr(closure.github, "_issue_view", lambda n: issue)
    monkeypatch.setattr(closure.github, "_reopened_by_person", lambda *args: False)
    result = closure.close_merged_pr_issue(
        99, info={"branch": "agent/feature", "body": f"Closes #{PARENT}", "state": "MERGED"},
    )
    assert result == "acceptance-parent-requires-verdict"


def test_canonical_owner_must_complete_then_independent_parent_verdict_is_still_needed(env):
    db, repo = env
    hub = completed_children(repo, "DUPLICATE")
    deps.add(repo, 5001, 6001, "duplicates", origin="operator")
    hub.states[6001] = ("OPEN", "")
    held = sweep(repo, hub)[0]
    assert held["status"] == "split held" and "#5001 transfers to #6001" in held["reason"]
    assert hub.writes == []
    hub.states[6001] = ("CLOSED", "COMPLETED")
    assert "independent parent acceptance remains" in sweep(repo, hub)[0]["status"]
    assert [path for path, _ in hub.writes] == [f"issues/{PARENT}/comments"]
    hub.states[6001] = ("OPEN", "")
    assert "#6001" in sweep(repo, hub)[0]["reason"]
    hub.parent_reason = "NOT_PLANNED"
    assert sweep(repo, hub) == [{"issue": PARENT, "status": "parent closed", "reason": "NOT_PLANNED"}]
    assert [r["reason"] for r in db.read(
        "SELECT detail ->> 'reason' AS reason FROM factory_state_events "
        "WHERE repo=:r AND event_id=:id", {"r": repo, "id": f"split:closed:{PARENT}:NOT_PLANNED"},
    )] == ["NOT_PLANNED"]
    assert not any(path == f"issues/{PARENT}" for path, _ in hub.writes)


def test_retirement_requires_operator_scope_transfer_and_all_replacements_done(env):
    _, repo = env
    hub = completed_children(repo, "NOT_PLANNED")
    deps.add(repo, 6001, 5001, "supersedes")
    hub.states[6001] = ("CLOSED", "COMPLETED")
    assert "no verified transfer" in sweep(repo, hub)[0]["reason"]
    deps.add(repo, 6001, 5001, "supersedes", origin="operator")
    deps.add(repo, 6002, 5001, "supersedes", origin="operator")
    hub.states[6002] = ("OPEN", "")
    assert "#6002" in sweep(repo, hub)[0]["reason"]
    hub.states[6002] = ("CLOSED", "COMPLETED")
    assert "independent parent acceptance remains" in sweep(repo, hub)[0]["status"]


@pytest.mark.parametrize("kind", ["missing", "ambiguous", "cycle"])
def test_bad_duplicate_proofs_do_not_settle_the_parent(env, kind):
    _, repo = env
    hub = completed_children(repo, "DUPLICATE")
    hub.posted[PARENT] = [{"body": "Duplicate of #6001; all children done.", "user": {"login": "guest"}}]
    if kind != "missing":
        deps.add(repo, 5001, 6001, "duplicates")
        hub.states[6001] = ("CLOSED", "DUPLICATE")
        if kind == "cycle":
            deps.add(repo, 6001, 5001, "duplicates")
        else:
            deps.add(repo, 5001, 6002, "duplicates")
    held = sweep(repo, hub)[0]
    assert held["status"] == "split held"
    assert ("cycle" if kind == "cycle" else "no verified transfer") in held["reason"]
    assert hub.writes == []


def test_owner_cancellation_requires_every_child_and_does_not_close_parent(env):
    _, repo = env
    hub = completed_children(repo, "NOT_PLANNED")
    hub.states.update(dict.fromkeys(hub.states, ("CLOSED", "NOT_PLANNED")))
    hub.closed_by = "unverified-actor"
    assert sweep(repo, hub)[0]["status"] == "split held"
    hub.closed_by = repo.split("/")[0]
    assert "owner cancelled all split children" in sweep(repo, hub)[0]["status"]
    assert hub.writes == []
    assert sweep(repo, hub) == []
