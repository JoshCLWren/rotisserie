"""Ready demotion, terminal reconciliation, authorization, and contribution recording for the review controller (rotisserie #900). Controller passes its live namespace as ctx."""
from __future__ import annotations
from typing import Any


def demote_ready(ctx, pr_number: int) -> dict[str, ctx.Any]:
    """Demote a stuck factory:ready PR so its merge slot is released."""
    pr = ctx.pr_json(pr_number)
    if str(pr.get('state')) != 'OPEN':
        raise RuntimeError(f'PR #{pr_number} is not open')
    if 'factory:ready' not in ctx.labels_of(pr):
        raise RuntimeError(f'PR #{pr_number} is not in factory:ready')
    branch = str(pr.get('headRefName') or '')
    ctx.replace_factory_labels(pr_number, 'factory:unowned', 'factory:changes-requested')
    issue = ctx.linked_issue_from_branch(branch)
    if issue is not None:
        try:
            issue_target = ctx.target_json(issue)
        except RuntimeError:
            issue_target = None
        if issue_target and issue_target.get('state') == 'open' and ('factory:ready' in ctx.labels_of(issue_target)):
            ctx.replace_factory_labels(issue, 'factory:unowned', 'factory:changes-requested')
    return {'status': 'demoted', 'pr': pr_number}


def reconcile_terminal_pr(ctx, pr_number: int) -> dict[str, ctx.Any]:
    """Reconcile one terminal PR using authoritative semantic review results."""
    pr = ctx.pr_json(pr_number)
    labels = ctx.labels_of(pr)
    if str(pr.get('state')) != 'OPEN' or 'factory' not in labels:
        return {'pr': pr_number, 'status': 'skipped'}
    comments = ctx.review_comment_bodies(pr_number)
    terminal_verdict = None
    terminal_head = None
    terminal_reason = None
    for comment in comments:
        first_line = str(comment or '').splitlines()[0] if comment else ''
        marker = ctx.parse_review_marker(first_line)
        if marker and marker['verdict'] in {'obsolete', 'duplicate', 'superseded', 'delivered'}:
            terminal_verdict = marker['verdict']
            terminal_head = marker['head']
            terminal_reason = f'Terminal {terminal_verdict} verdict'
            break
    if terminal_verdict is None:
        return {'pr': pr_number, 'status': 'no-terminal-verdict'}
    current_head = str(pr.get('headRefOid') or '')
    if current_head != terminal_head:
        return {'pr': pr_number, 'status': 'stale-terminal-verdict', 'current_head': current_head, 'terminal_head': terminal_head}
    try:
        ctx.run_gh(['pr', 'close', str(pr_number), '--repo', ctx.REPO])
        ctx.replace_factory_labels(pr_number, 'factory:unowned', 'factory:unowned')
        terminal_marker = f'<!-- {ctx.MARKER_PREFIX}-factory-terminal-state-v1:pr-{pr_number}:head-{current_head}:verdict-{terminal_verdict}:reason-{terminal_reason} -->'
        ctx.run_gh(['issue', 'comment', str(ctx.linked_issue_from_branch(pr.get('headRefName')) or pr_number), '--repo', ctx.REPO, '--body', terminal_marker])
        return {'pr': pr_number, 'status': 'terminal-closed', 'verdict': terminal_verdict, 'reason': terminal_reason, 'head': current_head}
    except RuntimeError as exc:
        return {'pr': pr_number, 'status': 'reconciliation-failed', 'error': str(exc)}


def authorize_ready(ctx, pr_number: int, expected_head: str | None=None, *, skip_checks: bool=False, demote: bool=True) -> dict[str, ctx.Any]:
    """Validate one ready PR through the single exact-head authority."""
    result = ctx.factory_merge_authority.evaluate(vars(ctx), pr_number, expected_head, require_ready=True, skip_checks=skip_checks)
    early = result.pop('_early', None)
    public = ctx.factory_merge_authority.without_internal(result)
    if early == 'hold':
        return {'authorized': False, 'head': public['head'], 'reason': public['reason']}
    if early == 'claim':
        return {'authorized': False, 'head': public['head'], 'reason': public['reason'], 'outside_claim': True}
    if early is None and public.get('authorized') is True:
        fields = ('authorized', 'decision', 'reason', 'head', 'producer', 'contributors', 'provenance_complete', 'approvers', 'cross_model_review', 'outside_approval', 'formal_approval', 'approval_state')
        return {key: public[key] for key in fields if key in public}
    if demote and early is None and (public.get('reason') in ctx.FULL_RUN_OWED_REASONS):
        full = ctx.start_full_ci(pr_number, str(public['head']))
        public['reason'] = full[1] if full else public.get('reason')
    if demote and public.get('decision') == 'deny':
        pr = ctx.pr_json(pr_number)
        if str(pr.get('state')) == 'OPEN' and 'factory:ready' in ctx.labels_of(pr):
            stage = ctx.factory_merge_authority.demote_stage(str(public.get('reason') or ''))
            ctx.replace_factory_labels(pr_number, 'factory:unowned', stage)
            issue = ctx.linked_issue_for_pr(pr_number, str(pr.get('headRefName') or ''))
            if issue is not None:
                try:
                    issue_target = ctx.target_json(issue)
                except RuntimeError:
                    issue_target = None
                if issue_target and issue_target.get('state') == 'open' and ('factory:ready' in ctx.labels_of(issue_target)):
                    ctx.replace_factory_labels(issue, 'factory:unowned', stage)
    fields = ('authorized', 'head', 'producer', 'contributors', 'provenance_complete', 'approvers', 'cross_model_review', 'outside_approval', 'formal_approval', 'decision', 'reason')
    return {key: public[key] for key in fields if key in public}


def record_contribution(ctx, *, worker: str, pr_number: int, head: str) -> dict[str, ctx.Any]:
    """Record one factory worker's contribution to one exact PR head.

    Worker wrappers call this immediately after every push that changes a PR
    head. The controller re-reads the authoritative PR head, refuses to record a
    stale SHA, and writes the marker as the entire comment body so worker PR
    body text, commit messages, resume packets, and review prose can never be
    read as trusted contributor provenance.

    A worker records the commit its own push just created, and GitHub publishes
    the new ref asynchronously, so the first read can still report the previous
    head. That lag is transient rather than a genuine stale push, so the head
    match is retried a bounded number of times before the record is abandoned.
    Losing the record entirely is survivable (the head then needs two distinct
    reviewers), but losing it to normal ref propagation would quietly halve
    review throughput on every repaired pull request.
    """
    if not ctx.FIXED_WORKER_RE.fullmatch(worker):
        raise RuntimeError(f'unsupported fixed-model worker: {worker}')
    if not ctx.HEAD_RE.fullmatch(head):
        raise RuntimeError('head must be a full lowercase Git SHA')
    mismatch = f'PR #{pr_number} head did not reach expected {head}'
    for attempt in range(ctx.CONTRIBUTION_HEAD_SYNC_ATTEMPTS):
        pr = ctx.pr_json(pr_number)
        if str(pr.get('state')) != 'OPEN':
            raise RuntimeError(f'PR #{pr_number} is not open')
        if 'factory' not in ctx.labels_of(pr):
            raise RuntimeError(f'PR #{pr_number} is not a factory pull request')
        current_head = str(pr.get('headRefOid') or '')
        if current_head == head:
            epoch = int(ctx.time.time())
            marker = ctx.head_contributor_marker(pr=pr_number, head=head, worker=worker, epoch=epoch)
            ctx.run_gh(['issue', 'comment', str(pr_number), '--repo', ctx.REPO, '--body', marker])
            author_marker = ctx.persist_author_model_marker(pr_number=pr_number, head=head, worker=worker)
            return {'status': 'recorded', 'pr': pr_number, 'head': head, 'worker': worker, 'epoch': epoch, 'author_model_marker': author_marker}
        mismatch = f'PR #{pr_number} head {current_head} does not match expected {head}'
        if attempt + 1 < ctx.CONTRIBUTION_HEAD_SYNC_ATTEMPTS:
            ctx.time.sleep(ctx.CONTRIBUTION_HEAD_SYNC_INTERVAL_SECONDS)
    raise RuntimeError(mismatch)
