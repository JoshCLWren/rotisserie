"""One parent and one path can contain multiple independent acceptance surfaces."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import factory_duplicate_evidence as policy
import factory_duplicate_reconciliation as reconciliation
import pytest

BASE = "b" * 40
ISSUE = "## Acceptance\n- Read the saved entry.\n- Remove the entry."
BODY = "Part of #123.\nA1: Read the saved entry."


def delta(path: str, patch: str, sha: str = "a") -> dict[str, Any]:
    return {
        "filename": path, "status": "modified", "sha": sha * 40, "patch": patch,
        "additions": sum(x.startswith("+") for x in patch.splitlines()),
        "deletions": sum(x.startswith("-") for x in patch.splitlines()),
    }


def patch(operation: str, result: str, *, line: int = 4) -> list[dict[str, Any]]:
    return [
        delta("src/router.py", f'@@ -{line},2 +{line},2 @@\n-legacy()\n'
              f'+{result}\n-# old annotation\n+operation_id = "{operation}"'),
        delta("tests/test_router.py", "@@ -2 +2 @@\n-assert got is None\n+assert got == saved"),
    ]


def compare(files: list[dict[str, Any]]) -> dict[str, Any]:
    return {"merge_base_commit": {"sha": BASE}, "files": files}


def competes(a, b, *, body: str = BODY) -> bool:
    left, right = policy.scope(BODY, ISSUE, compare(a)), policy.scope(body, ISSUE, compare(b))
    assert left is not None and right is not None
    return policy.competes(left, right)


def test_matching_contract_and_replacements_identify_alternative_implementations() -> None:
    first, second = patch("readEntry", "get(saved)"), patch("readEntry", "read(saved)")
    second[0]["sha"] = "c" * 40
    assert competes(first, first)
    assert competes(first, second)
    # Once the behavioral test differs, operation and filenames alone are not proof.
    second[1] = delta("tests/test_router.py", "@@ -2 +2 @@\n-assert got is None\n+assert empty")
    assert not competes(first, second)


def test_disjoint_operations_hunks_or_criteria_are_not_duplicates() -> None:
    first = patch("readEntry", "get(saved)")
    assert not competes(first, patch("deleteEntry", "delete(saved)"))
    assert not competes(first, patch("readEntry", "get(archived)", line=24))
    assert not competes(first, first, body=BODY.replace("A1", "A2"))
    assert not competes(first, first + [delta("audit.py", "@@ -1 +1 @@\n-old\n+audit()")])


@pytest.mark.parametrize("invalid", ["missing", "truncated", "limit", "wrong-criterion"])
def test_incomplete_evidence_cannot_park_either_pr(invalid: str) -> None:
    rows = patch("readEntry", "get(saved)")
    if invalid == "missing":
        del rows[0]["patch"]
    elif invalid == "truncated":
        rows[0]["additions"] += 1
    elif invalid == "limit":
        rows *= 150
    body = BODY.replace("A1", "A42") if invalid == "wrong-criterion" else BODY
    assert policy.scope(body, ISSUE, compare(rows)) is None


def test_compare_evidence_reads_every_page_and_refuses_the_file_cap() -> None:
    def row(n: int) -> dict[str, Any]:
        return delta(f"src/f{n}.py", "@@ -1 +1 @@\n-old\n+new")

    pages = {1: [row(n) for n in range(100)], 2: [row(100)]}

    def read(path: str) -> dict[str, Any]:
        page = int(path.rsplit("page=", 1)[1])
        return {"merge_base_commit": {"sha": BASE}, "files": pages.get(page, [])}

    merged = policy.comparison(read, BASE, "c" * 40)
    assert isinstance(merged, dict)
    assert len(merged["files"]) == 101
    assert policy.scope(BODY, ISSUE, merged) is not None

    full = {page: [row(page * 100 + n) for n in range(100)] for page in (1, 2, 3)}

    def capped(path: str) -> dict[str, Any]:
        page = int(path.rsplit("page=", 1)[1])
        return {"merge_base_commit": {"sha": BASE}, "files": full.get(page, [])}

    # A full page at the endpoint's cap may be truncated: never complete evidence.
    assert policy.comparison(capped, BASE, "c" * 40) is None


def test_owner_account_agent_slices_are_compared_pairwise_not_by_login() -> None:
    rows = [
        {"number": n, "user": {"login": "repo-owner"}, "body": BODY + "\nModel: agent",
         "head": {"sha": str(n) * 40}, "base": {"ref": "main", "sha": BASE}}
        for n in (1, 2, 3)
    ]
    # #3 is newest but is a separate operation. It must not mask the #1/#2 rivalry.
    def read(path: str) -> dict[str, Any]:
        if path == "issues/123":
            return {"body": ISSUE}
        return compare(patch("deleteEntry" if "3" * 40 in path else "readEntry", "load()"))

    rivals = reconciliation.decisions(rows, {123: [1, 2, 3]}, read)
    assert {loser: r.keeper for loser, r in rivals.items()} == {1: 2}

def test_unscoped_partial_is_not_parked_on_an_identical_scaffold() -> None:
    shared = compare(patch("readEntry", "get(saved)"))
    first = policy.scope("Part of #123.\nImplement read", ISSUE, shared)
    second = policy.scope("Part of #123.\nImplement delete", ISSUE, shared)
    assert first and second and not policy.competes(first, second)

def test_pool_holds_competing_heads_without_relying_on_a_duplicate_label(monkeypatch) -> None:
    import factory_dispatch_holds as dispatch
    import factory_self_heal as heal
    import factory_state_operations as operations

    rows = [
        {"number": n, "headRefOid": str(n) * 40, "baseRefOid": BASE, "baseRefName": "main",
         "body": BODY, "title": "slice", "labels": []} for n in (1, 2, 3)
    ]
    candidates = [SimpleNamespace(kind="pr", number=n, stage="factory:review",
                                  override=False, incident=False) for n in (1, 2, 3)]
    monkeypatch.setattr(operations, "holds", lambda *_: {})
    monkeypatch.setattr(heal.GhCli, "api", lambda _, path: {"body": ISSUE})
    monkeypatch.setattr(dispatch, "_pinned_comparison", lambda _, path: compare(
        patch("deleteEntry" if "3" * 40 in path else "readEntry", "load()")
    ))
    assert dispatch.reasons("acme/repo", candidates, rows) == {1: "competing implementation on PR #2"}
