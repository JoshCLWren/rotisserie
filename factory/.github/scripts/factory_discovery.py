"""Run-local GitHub discovery, never persistent or authoritative coordination."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def _scan_limit(name: str, default: int) -> int:
    value = os.environ.get(name, '').strip()
    return int(value) if value.isdigit() and int(value) > 0 else default


# A pass consumes at most an entry-cap of candidates, so the inventories are
# bounded rather than unbounded gh listings; hitting the bound is reported,
# never hidden as "nothing else is open".
ISSUE_SCAN_LIMIT = _scan_limit('FACTORY_ISSUE_SCAN_LIMIT', 300)
PR_SCAN_LIMIT = _scan_limit('FACTORY_PR_SCAN_LIMIT', 200)

# Bound for parallel per-item reads: enough overlap to hide gh latency
# without multiplying parallel API load (the console scan pools use 6).
PARALLEL_READ_WORKERS = 6

def bounded_map[T, R](
    function: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int = PARALLEL_READ_WORKERS,
) -> list[R]:
    """Run independent reads concurrently, assembled in input order.

    Each read spawns its own bounded ``gh`` subprocess and shares no
    mutable state, so overlapping them changes only wall time: results
    line up with ``items`` however they finish, and a failure re-raises
    for the earliest failing item in input order, exactly as the
    sequential loop would. Zero or one item runs inline.
    """
    pending = list(items)
    if len(pending) <= 1:
        return [function(item) for item in pending]
    with ThreadPoolExecutor(max_workers=min(workers, len(pending))) as pool:
        return list(pool.map(function, pending))


def snapshot_path(repo: str, kind: str) -> Path | None:
    """Resolve a per-job inventory file, isolated by repository and target kind."""
    directory = os.environ.get('FACTORY_DISCOVERY_DIR')
    if not directory:
        return None
    if kind not in ('issue', 'pr'):
        raise ValueError('invalid discovery kind')
    digest = hashlib.sha256(repo.encode()).hexdigest()[:16]
    return Path(directory) / f'{digest}-{kind}.json'


def read_snapshot(repo: str, kind: str) -> list[dict[str, Any]] | None:
    """Read only the current job's inventory, without locks, TTLs or network IO."""
    path = snapshot_path(repo, kind)
    if path is None or not path.exists():
        return None
    value = json.loads(path.read_text())
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError('invalid run-local discovery snapshot')
    return value


def _write_snapshot(repo: str, kind: str, rows: list[dict[str, Any]]) -> None:
    """Replace this job's inventory file when it is in use; nothing is written otherwise."""
    path = snapshot_path(repo, kind)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(rows))
    temporary.replace(path)


def discover(repo: str, kind: str, fetch: Callable[[], list[dict[str, Any]]],
             limit: int | None = None) -> list[dict[str, Any]]:
    """Discover once per trusted job; every mutation still rechecks GitHub live.

    ``limit`` is the scan bound the caller asked gh for. Hitting it is reported
    instead of hidden: the tail was never ranked, which is not the same answer
    as "nothing else is open".
    """
    previous = read_snapshot(repo, kind)
    if previous is not None:
        return previous
    rows = fetch()
    if limit is not None and len(rows) >= limit:
        print(f'[factory-discovery] {kind} inventory stopped at its {limit} bound; '
              'items past the bound were not ranked this pass', file=sys.stderr)
    _write_snapshot(repo, kind, rows)
    return rows


def update_labels(repo: str, kind: str, number: int, labels: list[dict[str, str]]) -> None:
    """Keep this dispatch pass's candidate list consistent with its own writes."""
    rows = read_snapshot(repo, kind)
    if rows is None:
        return
    for row in rows:
        if row.get('number') == number:
            row['labels'] = labels
    _write_snapshot(repo, kind, rows)


# One GraphQL request per 100 issues, the same unit as a REST page.
BODY_BATCH = 100


def _graphql_bodies(repo: str, numbers: list[int], run: Callable[..., Any] | None = None) -> dict[int, str]:
    """Bodies for exactly these issues: one GraphQL request per batch, never a bulk listing."""
    owner, _, name = repo.partition('/')
    if not owner or not name:
        raise ValueError(f'issue detail read needs an owner/name repository: {repo!r}')
    fields = ' '.join(f'i{number}:issue(number:{number}){{body}}' for number in numbers)
    query = f'query{{repository(owner:"{owner}",name:"{name}"){{{fields}}}}}'
    caller = run or (lambda command: subprocess.run(
        command, capture_output=True, text=True, check=False, timeout=120))
    proc = caller(['gh', 'api', 'graphql', '-f', f'query={query}'])
    if proc.returncode:
        import factory_gh_budget  # only a refused detail read needs the budget classifier

        spent = factory_gh_budget.detect(proc.stderr)
        if spent is not None:
            raise spent
        raise RuntimeError(f'gh api graphql detail read failed ({proc.returncode}): {proc.stderr.strip()}')
    found = json.loads(proc.stdout or '{}').get('data') or {}
    data = found.get('repository') if isinstance(found, dict) else None
    return {
        int(key[1:]): str((value or {}).get('body') or '')
        for key, value in (data or {}).items()
        if isinstance(key, str) and key[:1] == 'i' and key[1:].isdigit()
    }


def hydrate(repo: str, kind: str, rows: list[dict[str, Any]], numbers: list[int],
            run: Callable[..., Any] | None = None) -> int:
    """Fill bodies for the decision set only, cached in this job's inventory.

    The bulk listing stays body-free; a body is paid for once, in a batched
    detail read, and only for an item a pass can actually decide on. The answer
    is kept in the run-local inventory so every later process in the same job
    reuses it instead of reading again.
    """
    wanted = [number for number in dict.fromkeys(numbers) if number > 0]
    known = {int(row['number']) for row in rows if isinstance(row.get('body'), str)}
    missing = [number for number in wanted if number not in known]
    bodies: dict[int, str] = {}
    for start in range(0, len(missing), BODY_BATCH):
        bodies |= _graphql_bodies(repo, missing[start:start + BODY_BATCH], run)
    if not bodies:
        return 0
    for row in rows:
        if int(row['number']) in bodies:
            row['body'] = bodies[int(row['number'])]
    _write_snapshot(repo, kind, rows)
    return len(bodies)


def decision_row(row: Mapping[str, Any]) -> bool:
    """Whether a pass can reach this inventory row's body at all.

    The static label screen decides it: an issue that fails it is never ranked,
    so its body is never read. Manual-only and acceptance-parent rows pass this
    screen, which is exactly why their bodies must be hydrated before the final
    decision.
    """
    from factory_work_policy import issue_is_static_candidate

    return issue_is_static_candidate(dict(row), set())


def detail_row(row: Mapping[str, Any]) -> bool:
    """Whether one pass reads this row's body, across every controller consumer.

    Two consumer sets share the one batched read:

    - the static candidate screen: assignment eligibility and dependency
      ranking (``build_candidates``), and the size/marker split checks that
      ``factory_issue_intake_guard.request_splits`` runs over the same rows;
    - every row a repair or lease decision can touch: a factory owner, a
      workflow stage label, or an in-progress status. Those paths check the
      manual-only directive in the body before writing labels or paginating a
      comment history (``reconcile_stale_leases`` at
      ``factory-work-controller.py:977`` and ``reconcile_contradictory_labels``
      at ``:837``), so a body they never read would silently drop that hold.

    A row outside both sets is not decided on in this pass, so its body is not
    fetched. ``factory_deps.reconcile`` treats such a row as unknown instead of
    deleting the dependency links its body declared.
    """
    from factory_work_policy import BLOCKED_LABELS, STAGE_LABELS, labels_of, owner_of

    labels = labels_of(dict(row))
    # A blocked row with no owner is skipped by label rule before any write, and
    # a blocked row with an owner is covered by the ownership test below.
    writable_stage = bool((labels & STAGE_LABELS) - BLOCKED_LABELS)
    return (
        decision_row(row)
        or writable_stage
        or owner_of(labels) not in (None, 'factory:unowned')
        or 'ralph-status:in-progress' in labels
    )


def closed_issue_rows(repo: str, run: Callable[[list[str]], Any]) -> list[dict[str, Any]]:
    """Bounded closed rows (number + explicit CLOSED state only) for dependency reconciliation.

    The open inventory never contains a satisfied prerequisite, so the
    dependency reconciler cannot release a link whose blocker just closed.
    Rows carry no body: a body-free row is UNKNOWN to the reconciler for
    its own outgoing waits, while its explicit CLOSED state marks a
    prerequisite satisfied. Rows without a usable explicit CLOSED state
    are dropped, so an unknown state is never treated as closed.
    """
    rows = run([
        'issue', 'list', '--repo', repo, '--state', 'closed',
        '--limit', str(ISSUE_SCAN_LIMIT), '--json', 'number,state',
    ])
    if not isinstance(rows, list):
        return []
    found: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = row.get('number')
        if type(number) is int and number > 0 and str(row.get('state') or '').upper() == 'CLOSED':
            found.append({'number': number, 'state': 'CLOSED'})
    return found


def issue_inventory(repo: str, fetch: Callable[[], list[dict[str, Any]]], *,
                    bodies: bool = True) -> list[dict[str, Any]]:
    """The bounded open-issue inventory, body-free until a decision needs bodies."""
    from factory_split_identity import annotate

    rows = annotate(repo, discover(repo, 'issue', fetch, ISSUE_SCAN_LIMIT))
    if bodies:
        hydrate(repo, 'issue', rows,
                [int(row['number']) for row in rows if detail_row(row)])
    return rows


def main() -> int:
    """Expose run-local reads to the REST CLI adapter without database access."""
    parser = argparse.ArgumentParser()
    parser.add_argument('repo')
    parser.add_argument('kind', choices=['issue', 'pr'])
    args = parser.parse_args()
    rows = read_snapshot(args.repo, args.kind)
    if rows is None:
        return 2
    json.dump(rows, sys.stdout)
    return 0


def canonical_target(kind: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a targeted REST read to the scheduling policy's CLI shape."""
    result: dict[str, Any] = {
        'number': raw['number'], 'title': raw.get('title') or '',
        'body': raw.get('body') or '', 'labels': raw.get('labels') or [],
        'state': str(raw.get('state') or 'open').upper(),
        'createdAt': raw.get('created_at') or '',
        'updatedAt': raw.get('updated_at') or '',
    }
    if kind == 'pr':
        head, base = raw.get('head') or {}, raw.get('base') or {}
        result.update({
            'headRefName': head.get('ref'), 'headRefOid': head.get('sha'),
            'author': {'login': (raw.get('user') or {}).get('login') or ''},
            'isDraft': raw.get('draft', False),
            'isCrossRepository': (head.get('repo') or {}).get('full_name') != (base.get('repo') or {}).get('full_name'),
            'mergeable': 'MERGEABLE' if raw.get('mergeable') is True else 'CONFLICTING' if raw.get('mergeable') is False else 'UNKNOWN',
            'mergeStateStatus': str(raw.get('mergeable_state') or 'UNKNOWN').upper(),
        })
    return result


def discovered_pull_requests(repo: str, fetch: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Reuse the dispatch inventory in auxiliary recovery, preserving REST fields."""
    rows = read_snapshot(repo, 'pr')
    if rows is None:
        return fetch()
    return [{**row, 'draft': row.get('isDraft', False),
             'created_at': row.get('createdAt', ''),
             'updated_at': row.get('updatedAt', ''),
             'head': {'ref': row.get('headRefName'), 'sha': row.get('headRefOid')}}
            for row in rows]


if __name__ == '__main__':
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
