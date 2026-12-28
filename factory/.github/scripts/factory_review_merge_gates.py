"""Mechanical merge gates for the review controller (rotisserie #900). Controller passes its live namespace as ctx so behavior and test seams stay identical."""
from __future__ import annotations
from typing import Any


def interpret_review_threads(ctx, nodes: object | None, *, head: str, has_next_page: bool=False) -> ctx.GateResult:
    """Delegate exact-head unresolved-thread evidence to the line-review helper."""
    return ctx.line_gate.interpret_review_threads(nodes, head=head, has_next_page=has_next_page, gate_result=ctx.gate_result, advisory_review_thread=ctx.advisory_review_thread)


def review_thread_query_required(ctx, comments: object | None, *, head: str) -> ctx.GateResult | None:
    """Delegate the exact-head REST prefilter while retaining the pagination adapter."""
    return ctx.line_gate.review_thread_query_required(comments, head=head, gate_result=ctx.gate_result, flatten_pages=ctx.flatten_pages)


def current_head_review_gate(ctx, pr_number: int, head: str) -> ctx.GateResult:
    try:
        pages = ctx.gh_json(['api', '--paginate', '--slurp', f'repos/{ctx.REPO}/pulls/{pr_number}/reviews?per_page=100'])
    except RuntimeError as exc:
        detail = ctx.redact_review_text(str(exc))[-500:]
        return ctx.gate_result('retry', f'review submissions could not be inspected: {detail}')
    for review in ctx.flatten_pages(pages):
        author = (review.get('user') or {}).get('login')
        if author in {'coderabbitai', 'coderabbitai[bot]'}:
            continue
        if review.get('state') == 'CHANGES_REQUESTED' and review.get('commit_id') == head:
            return ctx.gate_result('deny', 'current head has CHANGES_REQUESTED')
    try:
        comment_pages = ctx.gh_json(['api', '--paginate', '--slurp', f'repos/{ctx.REPO}/pulls/{pr_number}/comments?per_page=100'])
    except RuntimeError as exc:
        detail = ctx.redact_review_text(str(exc))[-500:]
        return ctx.gate_result('retry', f'review comments could not be inspected: {detail}')
    rest_result = ctx.review_thread_query_required(comment_pages, head=head)
    if rest_result is not None:
        return rest_result
    owner, name = ctx.REPO.split('/', 1)
    try:
        result = ctx.cast(dict[str, ctx.Any], ctx.gh_json(['api', 'graphql', '-F', f'owner={owner}', '-F', f'name={name}', '-F', f'number={pr_number}', '-f', 'query=query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100){nodes{isResolved comments(first:100){nodes{commit{oid} author{login} body createdAt} pageInfo{hasNextPage}}} pageInfo{hasNextPage}}}}}']))
    except RuntimeError as exc:
        detail = ctx.redact_review_text(str(exc))[-500:]
        return ctx.gate_result('retry', f'review threads could not be inspected: {detail}')
    threads = result.get('data', {}).get('repository', {}).get('pullRequest', {}).get('reviewThreads', {})
    nodes = threads.get('nodes')
    has_next = bool((threads.get('pageInfo') or {}).get('hasNextPage'))
    verdict = ctx.interpret_review_threads(nodes, head=head, has_next_page=has_next)
    if verdict['decision'] != 'deny':
        return verdict
    return ctx.interpret_review_threads(threads_after_approval(ctx, pr_number, head, nodes), head=head, has_next_page=has_next)


def threads_after_approval(ctx, pr_number: int, head: str, nodes: list[Any]) -> list[Any]:
    """Drop threads written before the approval that authorizes this head.

    Owner decision, Dec 28: an approval answers older review comments. A thread with
    any later comment, or without readable times, still blocks.

    An approval carried across an unchanged patch counts, as it does for the merge
    itself. It keeps its original time, so comments made since then still block.
    """
    approval = ctx._outside_approval.authorization(ctx.REPO, pr_number, head=head, fetch=ctx.repo_fetch, store=False)
    approved_at = str(((approval or {}).get('submission') or {}).get('at') or '')
    if not approved_at:
        return nodes

    def answered(node: Any) -> bool:
        comments = ((node or {}).get('comments') or {})
        stamps = [str(c.get('createdAt') or '') for c in comments.get('nodes') or []]
        complete = not (comments.get('pageInfo') or {}).get('hasNextPage')
        return bool(stamps) and complete and all(stamps) and max(stamps) < approved_at

    return [node for node in nodes if not answered(node)]


def poll_mergeable_gate(ctx, pr_number: int, expected_head: str, *, poll_attempts: int | None=None, poll_interval: float | None=None) -> ctx.GateResult:
    poll_attempts = ctx.MERGEABLE_POLL_ATTEMPTS if poll_attempts is None else poll_attempts
    poll_interval = ctx.MERGEABLE_POLL_INTERVAL_SECONDS if poll_interval is None else poll_interval
    """Poll GitHub's asynchronous mergeability computation for an exact head."""
    for attempt in range(max(1, poll_attempts)):
        try:
            info = ctx.pr_json(pr_number)
        except RuntimeError:
            return ctx.gate_result('retry', 'pull request state could not be read')
        if str(info.get('state')) != 'OPEN':
            return ctx.gate_result('deny', 'pull request is not open')
        if bool(info.get('isDraft')):
            return ctx.gate_result('deny', 'pull request is a draft')
        head = str(info.get('headRefOid') or '')
        if head != expected_head:
            return ctx.gate_result('deny', 'pull request head changed after semantic review')
        mergeable = str(info.get('mergeable') or 'UNKNOWN').upper()
        if mergeable == 'MERGEABLE':
            return ctx.gate_result('pass', 'pull request is mergeable')
        if mergeable == 'CONFLICTING':
            return ctx.gate_result('deny', 'pull request has merge conflicts')
        if mergeable != 'UNKNOWN':
            return ctx.gate_result('retry', f'unrecognized mergeable state: {mergeable}')
        if attempt + 1 < max(1, poll_attempts):
            ctx.time.sleep(poll_interval)
    return ctx.gate_result('retry', 'mergeability remained UNKNOWN after bounded polling')


def implementation_delivery_gate(ctx, pr_number: int, expected_head: str, issue_body: str) -> ctx.GateResult:
    """Require behavioral source changes on implementation issues.

    Args:
        pr_number: PR whose implementation is being checked.
        expected_head: Immutable reviewed commit SHA.
        issue_body: Authoritative linked issue contract.

    Returns:
        Pass for behavioral delivery, deny for non-delivery, or retry on read failure.
    """
    if not ctx.HEAD_RE.fullmatch(expected_head):
        return ctx.gate_result('deny', 'reviewed commit SHA is missing or invalid')
    try:
        files, patch = ctx.implementation_delivery.complete_pr_diff(pr_number, expected_head, ctx.REPO, lambda args: ctx.run_gh(args).stdout, issue_body)
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        return ctx.gate_result('retry', f'implementation diff unavailable: {exc}')
    current_head = str(ctx.pr_json(pr_number).get('headRefOid') or '')
    if current_head != expected_head:
        return ctx.gate_result('retry', 'PR head changed during implementation inspection')
    try:
        delivered, reason = ctx.implementation_delivery.pr_delivers_implementation(issue_body, files, patch)
    except RuntimeError as exc:
        return ctx.gate_result('retry', f'implementation parser unavailable: {exc}')
    return ctx.gate_result('pass' if delivered else 'deny', reason)


def issue_acceptance_gate(ctx, pr_number: int, expected_head: str) -> ctx.GateResult:
    """Require controller-bot attestation for the current issue body and head."""
    pr = ctx.pr_json(pr_number)
    issue_number = ctx.linked_issue_for_pr(pr_number, str(pr.get('headRefName') or ''))
    if issue_number is None:
        return ctx.gate_result('pass', 'owner-authored PR with no linked issue: the line review decides') if ctx.owner_pr_exempt(pr_number, pr) else ctx.gate_result('deny', 'factory PR has no linked issue acceptance contract')
    issue = ctx.target_json(issue_number)
    body = issue.get('body')
    if not isinstance(body, str):
        return ctx.gate_result('retry', 'linked issue body could not be read')
    executable = ctx.implementation_delivery_gate(pr_number, expected_head, body)
    if executable['decision'] != 'pass':
        return executable
    if not ctx.issue_acceptance.attested(ctx.model_comment_bodies(pr_number), issue_number, expected_head, body):
        return ctx.gate_result('deny', 'no valid current-head, current-issue acceptance attestation')
    return ctx.gate_result('pass', 'all issue acceptance criteria attested')


def open_native_blockers(ctx, issue_number: int) -> list[int]:
    """Return open issues GitHub records as blocking one issue natively.

    Reads the native blocked-by dependency endpoint (the sub-issue blocker
    graph), not the issue body, so blockers recorded through GitHub's own
    relationship links are honored alongside declared text. Mirror of the
    bounded ``?per_page=100`` read in ``factory-work-controller.py``.

    Args:
        issue_number: The target issue whose blocked-by links are read.

    Returns:
        Issue numbers whose native blocked-by state is not closed.

    Raises:
        RuntimeError: When the blocked-by state cannot be read or a payload
            item is malformed, so callers fail closed instead of treating
            unknown state as permission.
    """
    payload = ctx.gh_json(['api', f'repos/{ctx.REPO}/issues/{issue_number}/dependencies/blocked_by?per_page=100'])
    items = ctx.json_array(payload)
    if items is None:
        raise RuntimeError(f'native blocked-by payload for #{issue_number} was not an array')
    open_numbers: list[int] = []
    for item in items:
        obj = ctx.json_object(item)
        if obj is None:
            raise RuntimeError(f'native blocked-by item for #{issue_number} was not an object')
        number = obj.get('number')
        if not isinstance(number, int):
            raise RuntimeError(f'native blocked-by item for #{issue_number} had no issue number')
        if str(obj.get('state', '')).lower() != 'closed':
            open_numbers.append(number)
    return open_numbers


def dependency_block_marker(ctx, pr_number: int, issue_number: int, blockers: list[int]) -> str:
    """Build the stable dedupe marker for one dependency-block reason.

    Args:
        pr_number: The pull request whose merge is blocked.
        issue_number: The issue the merge would deliver.
        blockers: The open prerequisite issue numbers.

    Returns:
        An HTML comment marker unique to this PR, issue, and blocker set.
    """
    deps = '-'.join((str(number) for number in sorted(blockers)))
    return f'<!-- {ctx.DEPENDENCY_BLOCK_MARKER_PREFIX}:pr-{pr_number}:issue-{issue_number}:deps-{deps} -->'


def record_dependency_block(ctx, pr_number: int, issue_number: int, blockers: list[int]) -> None:
    """Leave one durable, deduplicated dependency-block reason on the pull request.

    The drain and every other auto-merge route evaluate this gate repeatedly,
    so an exact marker keeps the reason visible to repair workers without
    turning a long dependency wait into comment spam. A failed write is
    swallowed: recording the reason must never decide whether a merge happens.

    Args:
        pr_number: The pull request whose merge is blocked.
        issue_number: The issue the merge would deliver.
        blockers: The open prerequisite issue numbers.
    """
    marker = ctx.dependency_block_marker(pr_number, issue_number, blockers)
    try:
        if any((marker in body for body in ctx.review_comment_bodies(pr_number))):
            return
    except (RuntimeError, ValueError):
        return
    listed = ', '.join((f'#{number}' for number in sorted(blockers)))
    body = '\n\n'.join([marker, f'Blocked by scheduling or declared dependencies for issue #{issue_number}: {listed}. This pull request and its linked issue stay open until every declared dependency is closed; the check runs again automatically afterwards.'])
    try:
        ctx.run_gh(['issue', 'comment', str(pr_number), '--repo', ctx.REPO, '--body', body])
    except RuntimeError:
        return


def declared_dependency_gate(ctx, pr_number: int) -> ctx.GateResult:
    """Block merge while any declared issue dependency is still open.

    Resolves the delivered issue through the same post-merge closure rule
    (explicit closing reference first, then the factory branch number), so the
    check covers the issue the merge actually closes. Dependencies are read
    through the shared ``## Dependencies``/``Depends on #N`` parser plus
    GitHub's native blocked-by links, at their current open/closed states.

    Fails closed on API errors.
    """
    try:
        pr = ctx.pr_json(pr_number)
    except RuntimeError:
        return ctx.gate_result('retry', 'pull request state could not be read for dependency check')
    issue_number = ctx._post_merge_closure.linked_issue(str(pr.get('headRefName') or ''), str(pr.get('body') or ''))
    if issue_number is None:
        return ctx.gate_result('pass', 'no linked issue for dependency check')
    try:
        issue = ctx.target_json(issue_number)
    except RuntimeError:
        return ctx.gate_result('retry', 'linked issue could not be read for dependency check')
    body = issue.get('body')
    if not isinstance(body, str):
        return ctx.gate_result('retry', 'linked issue body could not be read')
    try:
        declared = ctx.eligibility.parse_declared_dependencies(body, ctx.REPO)
    except Exception:
        return ctx.gate_result('retry', 'dependency parse failed')
    open_deps: list[int] = []
    for dep in sorted(declared):
        try:
            dep_issue = ctx.target_json(dep)
        except RuntimeError:
            return ctx.gate_result('retry', f'dependency state unavailable for #{dep}')
        if str(dep_issue.get('state', '')).upper() != 'CLOSED':
            open_deps.append(dep)
    try:
        open_deps.extend(ctx.open_native_blockers(issue_number))
    except RuntimeError:
        return ctx.gate_result('retry', f'native blocked-by state unavailable for #{issue_number}')
    blockers = sorted(set(open_deps))
    if blockers:
        ctx.record_dependency_block(pr_number, issue_number, blockers)
        return ctx.gate_result('retry', 'declared dependencies still open: ' + ', '.join((f'#{n}' for n in blockers)))
    return ctx.gate_result('pass', 'all declared dependencies closed')


def mechanical_merge_gate(ctx, pr_number: int, expected_head: str, *, skip_checks: bool=False) -> ctx.GateResult:
    """Exact-head mechanical gates used only through the single authority."""
    held = ctx.factory_merge_guard.hold_labels(ctx.labels_of(ctx.pr_json(pr_number)))
    if held:
        return ctx.gate_result('deny', f'hold labels present: {', '.join(held)}')
    mergeable = ctx.poll_mergeable_gate(pr_number, expected_head)
    if mergeable['decision'] != 'pass':
        return mergeable
    if not skip_checks:
        checks = ctx.required_checks_gate(pr_number)
        if checks['decision'] != 'pass':
            return checks
    reviews = ctx.current_head_review_gate(pr_number, expected_head)
    if reviews['decision'] != 'pass':
        return reviews
    if 'factory' in ctx.labels_of(ctx.pr_json(pr_number)):
        acceptance = ctx.issue_acceptance_gate(pr_number, expected_head)
        if acceptance['decision'] != 'pass' and ctx._outside_approval.authorization(ctx.REPO, pr_number, head=expected_head, fetch=ctx.repo_fetch, store=False) is None:
            return acceptance
    for later in (lambda: ctx.declared_dependency_gate(pr_number), lambda: __import__('factory_migration_versions').merge_gate(ctx.REPO, pr_number, expected_head, ctx.gh_json)):
        if (result := later())['decision'] != 'pass':
            return result
    return ctx.gate_result('pass', 'all exact-head mechanical gates passed')


def target_owned_by_worker(ctx, number: int, worker: str) -> bool:
    """Return whether exactly this fixed worker currently owns a target."""
    active = {label for label in ctx.labels_of(ctx.target_json(number)) if ctx.OWNER_RE.fullmatch(label) and label != 'factory:unowned'}
    return active == {f'factory:{worker}'}


def transition_pr_and_linked_issue(ctx, *, pr_number: int, branch: str, worker: str, pr_stage: str, issue_stage: str | None=None) -> None:
    """Release a reviewed PR and its linked issue to controller-owned state."""
    ctx.replace_factory_labels(pr_number, 'factory:unowned', pr_stage)
    issue = ctx.linked_issue_for_pr(pr_number, branch)
    if issue is None:
        return
    try:
        state = ctx.target_json(issue)
    except RuntimeError:
        return
    if state.get('state') != 'open' or not ctx.target_owned_by_worker(issue, worker):
        return
    ctx.replace_factory_labels(issue, 'factory:unowned', issue_stage or pr_stage)
