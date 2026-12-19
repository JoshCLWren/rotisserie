"""Controller entry point: use the real local ledger and operation lease, never a live store."""

from typing import Any

import factory_self_heal as heal
import factory_self_heal_split as split
import factory_split_plan as plans
import factory_turso_leases as leases
import pytest
from tests.test_factory_item_loop import heal_budget
from tests.test_factory_self_heal_split import Hub, env, record_plan  # noqa: F401
from tests.test_factory_split_plan import PARENT


@pytest.mark.parametrize(("existing", "expected"), [
    ([], ["bug", "factory:split-user-bug", "ralph-priority:high"]),
    (["ralph-priority:low"], ["bug", "factory:split-user-bug"]),
    (["documentation"], ["ralph-priority:high"]),
    (["agent:one"], []),
    *[([name], []) for name in ["ralph-status:blocked", "invalid", "duplicate", "wontfix"]],
    (["live:wontfix"], []),
])
def test_reconcile_respects_overrides_leases_and_idempotency(env, existing, expected):  # noqa: F811
    _, repo = env
    record_plan(repo)
    store = heal.LedgerStore(repo)
    number = 5001
    store.record([split.event("child", PARENT, str(i), index=i, child=number+i-1) for i in range(1, 4)])

    store.record([split.event("done", PARENT, "1", children=[number, number+1, number+2])])

    class Local(Hub):
        def __init__(self):
            super().__init__(repo)
            self.names = ["factory", "factory:unowned", *[name for name in existing if not name.startswith("live:")]]
            self.reads = 0

        def graphql(self, query, **variables):
            assert "totalCount" in query and "stateReason" in query
            def graph_labels(names):
                return {"nodes": [{"name": n} for n in names], "totalCount": len(names)}
            return {"data": {"repository": {
                "parent": {"state": "OPEN", "labels": graph_labels(["bug", "user-reported", "ralph-priority:high"])},
                f"c{number}": {"state": "OPEN", "author": {"login": "github-actions", "__typename": "Bot"}, "labels": graph_labels(self.names)},
            }}}

        def api(self, path, *args, payload=None) -> Any:
            if path.startswith("issues?labels="):
                return []
            if path == f"issues/{PARENT}":
                return {"number": PARENT, "labels": [{"name": n} for n in ("bug", "user-reported", "ralph-priority:high")]}
            if path == f"issues/{number}":
                self.reads += 1
                fresh = self.names + [name.removeprefix("live:") for name in existing if name.startswith("live:")]
                return {"number": number, "state": "open", "user": {"login": "github-actions[bot]"},
                        "body": plans.child_marker(PARENT, 1), "labels": [{"name": n} for n in fresh]}
            if path == "labels":
                return {}
            assert path == f"issues/{number}/labels" and args == ("--method", "POST")
            assert leases.target_lease(repo, number)["operation"] == "split-metadata"
            self.names.extend(payload["labels"])
            self.writes.append((path, payload))
            return {}

    hub = Local()
    def sweep(dry=False):
        budget = heal_budget()
        budget.dry_run = dry
        return split.advance_splits(hub, store, [], budget)

    sweep(dry=True)
    assert not hub.writes
    token = leases.acquire_operation_lease(repo, "other-operation", number)
    sweep()
    assert not hub.writes
    leases.release_operation_lease(repo, number, token, "test-finished")
    sweep()
    assert [payload["labels"] for _, payload in hub.writes] == ([expected] if expected else [])
    sweep()
    assert len(hub.writes) == bool(expected)
    assert not leases.target_lease(repo, number)
    if existing and existing[0].startswith("live:"):
        assert hub.reads == 2
    elif existing and not expected:
        assert hub.reads == 0
