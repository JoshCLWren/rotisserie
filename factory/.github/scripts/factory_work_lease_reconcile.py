"""Lease and contradictory-label reconciliation for the work controller (rotisserie #900). Controller passes its live namespace as ctx so behavior and test seams stay identical."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import re
from typing import Any, Iterator

# Set only while one handout screens many workers: one listing answers every
# "is this worker busy?" instead of one request per worker.
_SHARED_BUSY: ContextVar[dict[str, Any] | None] = ContextVar('factory_busy_workers', default=None)


@contextmanager
def shared_busy_read() -> Iterator[None]:
    token = _SHARED_BUSY.set({})
    try:
        yield
    finally:
        _SHARED_BUSY.reset(token)


def shared_entry_capacity(ctx) -> dict[str, int]:
    """One occupancy snapshot per handout: nothing it dispatches is counted before it returns."""
    shared = _SHARED_BUSY.get()
    if shared is None:
        return ctx.entry_capacity()
    if 'capacity' not in shared:
        shared['capacity'] = ctx.entry_capacity()
    return shared['capacity']


def worker_looks_busy(ctx, worker: str) -> bool:
    """Early screening only. The claim path rechecks its one worker live."""
    shared = _SHARED_BUSY.get()
    if shared is None:
        return ctx.worker_has_active_lease(worker)
    if 'workers' not in shared:
        pages = ctx.gh_json(['api', '--paginate', '--slurp', f'repos/{ctx.REPO}/issues?state=open&per_page=100'])
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise RuntimeError('worker ownership lookup unavailable')
        shared['workers'] = frozenset(
            match.group(1)
            for page in pages for row in page for label in row.get('labels') or []
            if (match := re.fullmatch(r'factory:([0-9]+)', str(label.get('name') or '')))
        )
    return worker in shared['workers']


def owned_targets(ctx, issues: list[dict[str, ctx.Any]] | None=None, prs: list[dict[str, ctx.Any]] | None=None) -> list[tuple[int, str]]:
    """List open targets that currently have an active factory owner."""
    targets: list[tuple[int, str]] = []
    issue_items = ctx.list_issues() if issues is None else issues
    pr_items = ctx.list_prs() if prs is None else prs
    for item in [*issue_items, *pr_items]:
        owner = ctx.owner_of(ctx.labels_of(item))
        if owner and owner != 'factory:unowned':
            targets.append((int(item['number']), owner))
    return targets


def reconcile_contradictory_labels(ctx, issues: list[dict[str, ctx.Any]] | None=None, prs: list[dict[str, ctx.Any]] | None=None) -> list[int]:
    """Repair contradictory states and route eligible stage-less PRs, not backlog issues, to review."""
    issue_items = ctx.list_issues() if issues is None else issues
    pr_items = [pr for pr in (ctx.list_prs() if prs is None else prs) if ctx.factory_unstaged_pr.inventory_labels(pr) is not None]
    repaired: list[int] = []
    from factory_work_policy import normalize_target_state
    pr_numbers = {int(pr['number']) for pr in pr_items}
    for item in [*issue_items, *pr_items]:
        if ctx.is_manual_only(item.get('body')) or ctx.agent_hold(ctx.labels_of(item)):
            continue
        current_labels = ctx.labels_of(item)
        owner = ctx.external_claim_owner(current_labels) or ctx.owner_of(current_labels)
        current_stage = ctx.stage_of(current_labels)
        number = int(item['number'])
        if number in pr_numbers and current_stage is None and ctx.factory_unstaged_pr.eligible(item):
            if ctx.factory_crash.item(f'unstaged PR #{number}', ctx.factory_unstaged_pr.repair, ctx.REPO, number, ctx.target_json, ctx.live_pr_state, ctx.replace_factory_labels, ctx.GH_TIMEOUT_SECONDS) is True:
                repaired.append(number)
            continue
        if current_labels & ctx.BLOCKED_LABELS and (owner is None or owner == 'factory:unowned'):
            continue
        norm_owner, norm_stage = normalize_target_state(current_labels, owner)
        is_contradictory = owner != norm_owner or current_stage != norm_stage
        if owner == 'factory:unowned' and 'factory:building' in current_labels:
            is_contradictory = True
        active_owners = {label for label in current_labels if (ctx.OWNER_RE.fullmatch(label) or owner == label == 'factory:claimed') and label != 'factory:unowned'}
        if len(active_owners) == 1 and 'factory:unowned' in current_labels:
            is_contradictory = True
        elif len(active_owners) > 1 and 'factory:unowned' in current_labels:
            is_contradictory = False
        if 'ralph-status:in-progress' in current_labels and owner == 'factory:unowned':
            is_contradictory = True
        if not is_contradictory:
            continue
        if ctx.factory_crash.item(f'contradictory labels #{number}', ctx.replace_factory_labels, number, norm_owner, norm_stage) is ctx.factory_crash.SKIPPED:
            continue
        repaired.append(number)
        print(f'[factory-controller] repaired contradictory state on #{number}: {owner}/{current_stage} -> {norm_owner}/{norm_stage}', file=ctx.sys.stderr)
    return repaired


def paired_owned_targets(ctx, issues: list[dict[str, ctx.Any]], prs: list[dict[str, ctx.Any]]) -> dict[int, int]:
    """Find issue/PR pairs holding the same live owner lease.

    A local PR repair may update the PR without commenting on its issue.
    Treat that as activity for both halves of the same canonical work item.
    Ambiguous multi-PR links are ignored rather than guessing.
    """
    issue_map = {int(issue['number']): issue for issue in issues}
    linked_by_issue: dict[int, list[int]] = {}
    for pr in prs:
        issue_number = ctx.linked_issue_from_pr(pr)
        if issue_number is None or issue_number not in issue_map:
            continue
        owner = ctx.owner_of(ctx.labels_of(pr))
        if owner in (None, 'factory:unowned'):
            continue
        if owner != ctx.owner_of(ctx.labels_of(issue_map[issue_number])):
            continue
        linked_by_issue.setdefault(issue_number, []).append(int(pr['number']))
    pairs: dict[int, int] = {}
    for issue_number, pr_numbers in linked_by_issue.items():
        if len(pr_numbers) != 1:
            continue
        pr_number = pr_numbers[0]
        pairs[issue_number] = pr_number
        pairs[pr_number] = issue_number
    return pairs


def _label_outlived_claim(ctx, worker: str, number: int) -> bool:
    """Return True only when the factory store proves the worker holds no claim on the target."""
    if not ctx.ledger_enabled():
        return False
    try:
        claim = ctx.worker_claim(ctx.REPO, worker)
    except Exception as exc:
        print(f'[factory-controller] claim check unavailable ({type(exc).__name__})', file=ctx.sys.stderr)
        return False
    return claim is None or number not in claim[1]


def reconcile_stale_leases(ctx, now_epoch: int | None=None) -> list[int]:
    """Expire inactive leases even when trusted progress markers are absent.

    GitHub updatedAt is the conservative liveness fallback for local sessions
    (and inactive fixed workers). Recheck the live owner and update time in the
    label writer to avoid taking over a newly refreshed lease.
    """
    now_epoch = int(ctx.time.time()) if now_epoch is None else now_epoch
    active_result = ctx.active_fixed_workers()
    if isinstance(active_result, tuple):
        active, unresolved_runs = active_result
    else:
        active, unresolved_runs = (active_result, set())
    if unresolved_runs:
        print('[factory-controller] retaining fixed leases because active run identity is unresolved: ' + ', '.join(sorted(unresolved_runs)), file=ctx.sys.stderr)
    try:
        ctx.factory_lease_owners.reconcile(ctx.REPO, lambda path: ctx.gh_json(['api', f'repos/{ctx.REPO}/{path}']), active_result, ctx.factory_state_ledger)
    except Exception as exc:
        print(f'[factory-controller] claim owner reconciliation deferred ({type(exc).__name__})', file=ctx.sys.stderr)
    issue_items, pr_items = (ctx.list_issues(), ctx.list_prs())
    targets = {int(item['number']): item for item in [*issue_items, *pr_items]}
    pairs = ctx.paired_owned_targets(issue_items, pr_items)
    released: list[int] = []
    prior_claims: dict[str, tuple[str, list[int]] | None] = {}
    released_workers: set[str] = set()
    for number, owner in ctx.owned_targets(issue_items, pr_items):
        if ctx.is_manual_only(targets[number].get('body')) or ctx.agent_hold(ctx.labels_of(targets[number])):
            continue
        fixed_owner = ctx.FIXED_OWNER_RE.fullmatch(owner)
        if fixed_owner and (unresolved_runs or int(fixed_owner.group('worker')) in active):
            continue
        paired_number = pairs.get(number)
        if fixed_owner and ctx._label_outlived_claim(fixed_owner.group('worker'), number):
            if ctx.factory_crash.item(f'stale lease #{number}', ctx.replace_factory_labels, number, 'factory:unowned', expected_owner=owner, observed_at_epoch=now_epoch, related_owner_target=paired_number):
                released.append(number)
                print(f'[factory-controller] released {owner} label on #{number}: no store claim', file=ctx.sys.stderr)
            continue
        marker_epoch = ctx.latest_lease_activity_epoch(number)
        if marker_epoch is not None and marker_epoch > now_epoch:
            marker_epoch = None
        updated_epoch = ctx.last_github_update_epoch(targets[number], now_epoch=now_epoch)
        if updated_epoch is None:
            try:
                updated_epoch = ctx.last_github_update_epoch(ctx.target_json(number), now_epoch=now_epoch)
            except RuntimeError:
                updated_epoch = None
        paired_update = ctx.last_github_update_epoch(targets[paired_number], now_epoch=now_epoch) if paired_number is not None else None
        observed = [epoch for epoch in (marker_epoch, updated_epoch, paired_update) if epoch is not None]
        last_activity = max(observed) if observed else None
        if not ctx.lease_is_stale(owner, active_fixed_workers=active, has_unresolved_active_runs=bool(unresolved_runs), latest_activity_epoch=last_activity, now_epoch=now_epoch):
            continue
        ttl = ctx.FIXED_LEASE_TTL_SECONDS if fixed_owner else ctx.LOCAL_LEASE_TTL_SECONDS
        if fixed_owner:
            worker_id = fixed_owner.group('worker')
            if worker_id not in prior_claims:
                try:
                    prior_claims[worker_id] = ctx.worker_claim(ctx.REPO, worker_id)
                except Exception as exc:
                    prior_claims[worker_id] = None
                    print(f'[factory-controller] claim snapshot unavailable ({type(exc).__name__})', file=ctx.sys.stderr)
        if not ctx.factory_crash.item(f'stale lease #{number}', ctx.replace_factory_labels, number, 'factory:unowned', expected_owner=owner, inactive_before_epoch=now_epoch - ttl, observed_at_epoch=now_epoch, related_owner_target=paired_number):
            continue
        released.append(number)
        if fixed_owner:
            released_workers.add(fixed_owner.group('worker'))
        print(f'[factory-controller] released stale {owner} lease on #{number}', file=ctx.sys.stderr)
    for worker_id in released_workers:
        snapshot = prior_claims.get(worker_id)
        if snapshot is None:
            continue
        token, claim_numbers = snapshot
        try:
            if all((not ctx.target_owned_by(number, f'factory:{worker_id}') for number in claim_numbers)):
                ctx.release_lease(ctx.REPO, worker_id, token, 'stale-lease-reconciled')
        except Exception as exc:
            print(f'[factory-controller] stale store release deferred ({type(exc).__name__})', file=ctx.sys.stderr)
    return released


def worker_has_active_lease(ctx, worker: str) -> bool:
    """Check this worker's GitHub ownership independently of candidate discovery."""
    if not worker.isdecimal():
        raise ValueError('invalid worker')
    rows = ctx.gh_json(['api', f'repos/{ctx.REPO}/issues?state=open&labels=factory%3A{worker}&per_page=1'])
    if not isinstance(rows, list):
        raise RuntimeError('worker ownership lookup unavailable')
    return bool(rows)
