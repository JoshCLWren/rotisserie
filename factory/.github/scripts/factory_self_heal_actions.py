#!/usr/bin/env python3
"""The three self-heal actions behind ``factory_self_heal.py sweep``.

Each one reads first, acts at most once per stall, and reports through
``factory_self_heal.report`` so the action is visible on the PR and in the store.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import factory_crash
import factory_review_exclusion as exclusion
import factory_review_findings as findings
import factory_self_heal as heal
import factory_self_heal_rules as rules
from factory_work_policy_base import is_manual_only

REVIEW = "factory:review"
UNOWNED = "factory:unowned"
MERGE_CONFLICT = "factory:merge-conflict"
THREAD_STAGES = frozenset({REVIEW, "factory:ci", "factory:ready", rules.CHANGES_REQUESTED})
THREADS = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, labels: ["factory"], first: 20, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        headRefOid
        labels(first: 100) {
          pageInfo { hasNextPage endCursor }
          nodes { name }
        }
        reviewThreads(first: 100) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id isResolved isOutdated path
            comments(first: 50) {
              pageInfo { hasNextPage endCursor }
              nodes { url body author { login __typename } commit { oid } }
            }
          }
        }
      }
    }
  }
}
"""

RESOLVE = """
mutation($thread: ID!) {
  resolveReviewThread(input: {threadId: $thread}) { thread { id isResolved } }
}
"""


@dataclass
class Budget:
    actions: int
    syncs: int
    dry_run: bool = False

    def take(self, kind: str = "action") -> bool:
        if kind == "sync":
            if self.syncs <= 0:
                return False
            self.syncs -= 1
            return True
        if self.actions <= 0:
            return False
        self.actions -= 1
        return True


def _number(row: Mapping[str, Any]) -> int:
    value = row.get("number")
    return value if isinstance(value, int) else 0


def _head(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


def heal_empty_verdicts(
    github: heal.GitHub, store: heal.Store, pulls: Sequence[Mapping[str, Any]], budget: Budget
) -> list[dict[str, Any]]:
    """Move PRs whose repair verdict named no finding back to review, once per verdict."""
    done: list[dict[str, Any]] = []
    for pull in pulls:
        with factory_crash.item_failure(f"self-heal verdict #{_number(pull)}"):
            names = heal.labels(pull)
            number = _number(pull)
            if rules.CHANGES_REQUESTED not in names or not number or heal.label_holder(names):
                continue
            found = rules.empty_verdict(github.comments(number), number)
            if found is None or not found.ref or found.healed:
                continue
            holder = store.holder(number)
            if holder:
                done.append(
                    {"pr": number, "status": "held", "text": f"#{number}: {holder} holds it"}
                )
                continue
            avoid = found.model if rules.valid_token(found.model) else ""
            model = avoid or "the model that wrote it (no record names it)"
            text = (
                f"Moved #{number} back to review: the {found.verdict} verdict at "
                f"`{found.head[:12]}` named no finding, so repair workers had nothing to fix. "
                f"The next review avoids {model}."
            )
            if budget.dry_run or not budget.take():
                done.append({"pr": number, "status": "would-heal", "text": text})
                continue
            current = github.api(f"issues/{number}")
            current = current if isinstance(current, Mapping) else {}
            live = heal.labels(current)
            if rules.CHANGES_REQUESTED not in live or heal.label_holder(live):
                continue
            if is_manual_only(str(current.get("body") or "")):
                continue
            keep = sorted((live - {rules.CHANGES_REQUESTED}) | {"factory", UNOWNED, REVIEW})
            github.api(f"issues/{number}/labels", "--method", "PUT", payload={"labels": keep})
            done.append(
                heal.report(
                    github,
                    store,
                    kind=rules.EMPTY_VERDICT,
                    pr=number,
                    head=_head(pull),
                    ref=found.ref,
                    text=text,
                    avoid=avoid,
                )
            )
    return done


def _thread_pages(github: heal.GitHub) -> list[dict[str, Any]]:
    owner, name = github.repo.split("/", 1)

    def page(cursor: str | None) -> object:
        variables: dict[str, object] = {"owner": owner, "name": name}
        if cursor:
            variables["cursor"] = cursor
        data = github.graphql(THREADS, **variables)
        outer = data.get("data") if isinstance(data, Mapping) else None
        repository = outer.get("repository") if isinstance(outer, Mapping) else None
        return repository.get("pullRequests") if isinstance(repository, Mapping) else None

    # One strict paged-history helper: a missing pageInfo/nodes page, a
    # non-terminal page at the cap, or a failed read raises
    # IncompleteHistory (the sweep records the step error and acts on
    # nothing) instead of resolving threads from a partial listing.
    return exclusion.paged_graphql_records(page, "self-heal pull request listing", limit=10)


def _complete_connection(connection: object, label: str) -> list[dict[str, Any]]:
    """One nested connection proven complete, or ``IncompleteHistory``.

    The outer pullRequests listing is proven by ``paged_graphql_records``;
    connections nested inside each PR node (labels, reviewThreads) must be
    proven the same way, recursively — missing nodes/pageInfo, a
    non-boolean or cursor-less ``hasNextPage``, an oversized page, or a
    truncated (``hasNextPage`` true) listing is never read as empty.
    """
    nodes, has_next, _cursor = exclusion.strict_graphql_connection(connection, label)
    if has_next:
        raise exclusion.IncompleteHistory(f"history continues past the cap at {label}")
    return nodes


def _contains(github: heal.GitHub, fix: str, head: str) -> bool:
    if head.startswith(fix):
        return True
    compared = github.api(f"compare/{fix}...{head}")
    return isinstance(compared, Mapping) and compared.get("status") in ("ahead", "identical")


def factory_thread_fix(github: heal.GitHub, thread: Mapping[str, Any], pr: int, head: str) -> str:
    """Why the factory's own finding thread is fixed in the head, or "" when it is not."""
    marker = findings.thread_finding(thread, pr=pr)
    if marker is None or marker["head"] == head:
        return ""
    if thread.get("isOutdated"):
        return "GitHub marks its lines outdated in the current head"
    compared = github.api(f"compare/{marker['head']}...{head}")
    files = compared.get("files") if isinstance(compared, Mapping) else None
    touched = isinstance(files, list) and findings.fix_touched(
        files,
        path=str(thread.get("path") or ""),
        first=int(marker["start"]),
        last=int(marker["end"]),
    )
    return f"a commit after `{marker['head'][:12]}` changed those lines" if touched else ""


def resolve_answered_threads(
    github: heal.GitHub, store: heal.Store, pulls: Sequence[Mapping[str, Any]], budget: Budget
) -> list[dict[str, Any]]:
    """Resolve bot threads the factory answered "Fixed" with a commit now in the head."""
    del pulls
    done: list[dict[str, Any]] = []
    # Prove every PR node's nested connections before resolving anything:
    # a malformed or truncated labels/reviewThreads listing on any PR
    # (in any position) raises instead of resolving from a partial listing.
    validated: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]] = []
    for node in _thread_pages(github):
        which = f"self-heal threads #{_number(node)}"
        label_nodes = _complete_connection(node.get("labels"), f"{which} labels")
        thread_nodes = _complete_connection(
            node.get("reviewThreads"), f"{which} reviewThreads"
        )
        validated.append((node, label_nodes, thread_nodes))
    for node, label_nodes, thread_nodes in validated:
        with factory_crash.item_failure(f"self-heal threads #{_number(node)}"):
            number = _number(node)
            head = str(node.get("headRefOid") or "")
            names = {str(label.get("name")) for label in label_nodes}
            if not number or not head or not names & THREAD_STAGES:
                continue
            for thread in thread_nodes:
                # The comments connection nested inside each thread: proven
                # complete per thread (strict shape, boolean pageInfo,
                # terminal page, page cap) or that thread is never resolved.
                try:
                    _comments, has_next, _cursor = exclusion.strict_graphql_connection(
                        thread.get("comments"), f"self-heal thread comments #{number}"
                    )
                except exclusion.IncompleteHistory:
                    continue
                if has_next:
                    continue
                fix = factory_thread_fix(github, thread, number, head)
                if fix and thread.get("id"):
                    path = thread.get("path")
                    text = f"Resolved the factory's finding on {path} in #{number}: {fix}."
                    if budget.dry_run or not budget.take():
                        done.append({"pr": number, "status": "would-heal", "text": text})
                        continue
                    github.graphql(RESOLVE, thread=str(thread["id"]))
                    done.append(
                        heal.report(
                            github,
                            store,
                            kind=rules.THREAD_RESOLVED,
                            pr=number,
                            head=head,
                            ref=str(thread["id"]),
                            text=text,
                        )
                    )
                    continue
                answered = rules.answered_thread(thread, head)
                if answered is None or not answered.resolvable or not answered.thread_id:
                    continue
                if not _contains(github, answered.fix, head):
                    done.append(
                        {
                            "pr": number,
                            "status": "fix-not-in-head",
                            "text": f"#{number}: {answered.reviewer}'s thread on {answered.path} "
                            f"names fix {answered.fix[:12]}, which is not in the head; left open",
                        }
                    )
                    continue
                text = (
                    f"Resolved {answered.reviewer}'s thread on {answered.path} in #{number}: "
                    f"the factory fixed it in `{answered.fix[:12]}`, which is in the current head."
                )
                if budget.dry_run or not budget.take():
                    done.append({"pr": number, "status": "would-heal", "text": text})
                    continue
                github.graphql(RESOLVE, thread=answered.thread_id)
                done.append(
                    heal.report(
                        github,
                        store,
                        kind=rules.THREAD_RESOLVED,
                        pr=number,
                        head=head,
                        ref=answered.thread_id,
                        text=text,
                    )
                )
    return done


def _mergeable(github: heal.GitHub, number: int) -> tuple[bool | None, str, str]:
    live = github.api(f"pulls/{number}")
    if not isinstance(live, Mapping):
        return None, "", ""
    head = live.get("head")
    return (
        live.get("mergeable") if isinstance(live.get("mergeable"), bool) else None,
        str(live.get("mergeable_state") or ""),
        str(head.get("sha") or "") if isinstance(head, Mapping) else "",
    )


def sync_conflicts(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Budget,
    *,
    sync: Any = None,
) -> list[dict[str, Any]]:
    """Merge main into a merge-conflict PR GitHub can now merge, once per head.

    A PR GitHub still reports as conflicting needs code judgment: the attempt
    is recorded and the PR is left to merge-conflict work. Without the store
    there is no once-per-head record, so nothing is attempted. The merge is
    ``factory_branch_sync``'s one trusted path (``trusted_sync``: the same
    lease choice and compare-and-swap as the dispatcher's queued pass), paid
    from ``budget`` so the tick's syncs stay within one shared bound; a PR
    this sweep synced has its queue label cleared so the queued pass that
    follows in the same tick does not sync it again.
    """
    import factory_branch_sync as branch_sync

    done: list[dict[str, Any]] = []
    if not store.enabled():
        return done
    for pull in pulls:
        with factory_crash.item_failure(f"self-heal conflict #{_number(pull)}"):
            names = heal.labels(pull)
            number = _number(pull)
            if MERGE_CONFLICT not in names or not number or heal.label_holder(names):
                continue
            if budget.syncs <= 0:
                break
            mergeable, state, head = _mergeable(github, number)
            if mergeable is None or not head or store.holder(number):
                continue
            attempt = heal.event(
                kind=rules.CONFLICT_SYNC,
                pr=number,
                head=head,
                ref=head,
                text="attempt",
                mergeable=mergeable,
                mergeable_state=state,
            )
            attempt["event_id"] = f"self-heal:conflict-attempt:{number}:{head}"
            if budget.dry_run:
                done.append(
                    {"pr": number, "status": "would-sync" if mergeable else "needs-judgment"}
                )
                continue
            if not store.record([attempt]):
                continue
            if not mergeable:
                done.append(
                    {
                        "pr": number,
                        "status": "needs-judgment",
                        "text": f"#{number}: its conflict with main needs code changes; "
                        "left to merge-conflict work",
                    }
                )
                continue
            budget.take("sync")
            base = pull.get("base")
            ref = str(base.get("ref") or "") if isinstance(base, Mapping) else ""
            view = branch_sync.PullView(
                number, "open", head, frozenset(names), ref or "main", state
            )
            outcome = (sync or _sync)(branch_sync, github.repo, view)
            if outcome.status != branch_sync.SYNCED:
                done.append({"pr": number, "status": outcome.status, "text": outcome.text})
                continue
            text = (
                f"Merged {view.base} into #{number}: its conflict with {view.base} no longer needs "
                "code changes, so no model worker was spent on it. Its checks run again."
            )
            done.append(
                heal.report(
                    github,
                    store,
                    kind=rules.CONFLICT_SYNC,
                    pr=number,
                    head=head,
                    ref=head,
                    text=text,
                )
            )
            if branch_sync.QUEUE_LABEL in names:
                _dequeue(github, number, branch_sync.QUEUE_LABEL)
    return done


def _dequeue(github: heal.GitHub, number: int, label: str) -> None:
    """Clear a queued sync this sweep just performed, so the queued pass cannot redo it."""
    try:
        github.api(f"issues/{number}/labels/{label}", "--method", "DELETE")
    except Exception:  # noqa: BLE001 - the queued pass re-checks the head and stays idempotent
        pass


def _sync(branch_sync: Any, repo: str, view: Any) -> Any:
    """The one trusted sync path: ``factory_branch_sync.trusted_sync`` (leases + CAS)."""
    holder = f"self-heal-{os.environ.get('GITHUB_RUN_ID', 'local')}"
    return branch_sync.trusted_sync(repo, view, holder=holder)
