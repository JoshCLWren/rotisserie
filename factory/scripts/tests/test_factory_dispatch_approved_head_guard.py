"""7448: dispatch/claim must not displace an approved PR head."""

from pathlib import Path
import importlib.util
import sys

import pytest


SRC = Path('.github/scripts/factory-work-controller.py').read_text(encoding='utf-8')
GUARDS = Path('.github/scripts/factory_approval_guards.py').read_text(encoding='utf-8')
CLAIM = Path('.github/scripts/free-model-factory-worker-primitives/01-claim.sh').read_text(encoding='utf-8')


def _load_guards():
    scripts = str(Path('.github/scripts').resolve())
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    spec = importlib.util.spec_from_file_location(
        'factory_approval_guards', Path('.github/scripts/factory_approval_guards.py')
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dispatch_assign_candidate_skips_formal_approved_head_no_findings() -> None:
    # Reuses existing approval-reading helper (no parallel approval parser).
    assert 'factory_approval.formal_head_approval(repo, pr_number, head, _fetch)' in GUARDS
    assert 'def head_has_formal_approval_no_findings(' in GUARDS
    assert "__import__('factory_approval_guards').dispatch_review_hold(REPO, number, ah, gh_json, reviewing=candidate.stage == 'factory:review' and not candidate.conflicted, trusted_review=comment_is_trusted)" in SRC
    assert "return trace.skip(number, f'{hold} at {ah[:12]}')" in SRC
    assert 'if not approved and not reviewing:' in GUARDS  # repair remains eligible without approval


def test_worker_claim_unowned_pr_skips_formal_approved_head_no_findings() -> None:
    assert 'pr_head_has_formal_approval_no_findings() {' in CLAIM
    # 7448 dedupe: claim uses shared helper, not an inline review scan.
    assert 'from factory_approval_guards import head_has_formal_approval_no_findings' in CLAIM
    assert 'head_has_formal_approval_no_findings(repo, pr, head, gh_json)' in CLAIM
    assert 'if [[ -n "$head" ]] && pr_head_has_formal_approval_no_findings "$number" "$head"; then' in CLAIM
    assert 'skip claim: PR #${number} has formal APPROVE with no findings' in CLAIM


def test_simulated_double_claim_dispatch_guard_behavior() -> None:
    """7448: approved head + dispatch attempt => skipped; unapproved => dispatch proceeds."""
    guards = _load_guards()
    import factory_approval  # real module imported locally by factory_approval_guards

    head = 'a' * 40
    other = 'b' * 40

    def fake_formal(repo, pr, h, fetch):
        return h == head

    original = factory_approval.formal_head_approval
    factory_approval.formal_head_approval = fake_formal
    try:

        def gh_json_no_blocks(args):
            return [[{'user': {'login': 'reviewer'}, 'state': 'APPROVED', 'commit_id': head}]]

        def gh_json_blocked(args):
            return [[{'user': {'login': 'reviewer'}, 'state': 'CHANGES_REQUESTED', 'commit_id': head}]]

        # Approved head: dispatch/claim must skip (owner preserved).
        assert guards.head_has_formal_approval_no_findings('acme/widgets', 42, head, gh_json_no_blocks) is True
        # Unapproved head: dispatch/claim may proceed.
        assert guards.head_has_formal_approval_no_findings('acme/widgets', 42, other, gh_json_no_blocks) is False
        # Approved but blocking current-head CHANGES_REQUESTED => do not skip.
        assert guards.head_has_formal_approval_no_findings('acme/widgets', 42, head, gh_json_blocked) is False
    finally:
        factory_approval.formal_head_approval = original


def test_dispatch_dedupes_current_head_changes_only_while_reviewing() -> None:
    """A review submitted before visibility labels update must not launch a second reviewer."""
    guards = _load_guards()
    import factory_approval

    head, old = 'a' * 40, 'b' * 40
    original = factory_approval.formal_head_approval
    factory_approval.formal_head_approval = lambda *_: False
    try:
        def reads(commit, author='RotisserieOven', app=None):
            return lambda _args: [[{'user': {'login': author}, 'state': 'CHANGES_REQUESTED', 'commit_id': commit, 'performed_via_github_app': app}]]

        def trusted(review):
            return review.get('performed_via_github_app') is None

        assert guards.dispatch_review_hold('acme/widgets', 42, head, reads(head), reviewing=True, trusted_review=trusted) == 'current head has CHANGES_REQUESTED; waiting for repair-stage projection'
        assert guards.dispatch_review_hold('acme/widgets', 42, head, reads(head), reviewing=False) == ''
        assert guards.dispatch_review_hold('acme/widgets', 42, head, reads(old), reviewing=True, trusted_review=trusted) == ''
        assert guards.dispatch_review_hold('acme/widgets', 42, head, reads(head, 'coderabbitai[bot]'), reviewing=True, trusted_review=trusted) == ''
        assert guards.dispatch_review_hold('acme/widgets', 42, head, reads(head, app={'slug': 'worker-app'}), reviewing=True, trusted_review=trusted) == ''
    finally:
        factory_approval.formal_head_approval = original


@pytest.mark.parametrize(
    ('pull', 'held'),
    [
        ({'labels': [{'name': 'factory:ci'}]}, False),
        ({'labels': [{'name': 'factory:changes-requested'}]}, False),
        ({'labels': [], 'mergeable': False}, False),
        ({'labels': [], 'mergeable_state': 'dirty'}, False),
        ({'labels': [{'name': 'factory:ready'}], 'mergeable': True}, True),
    ],
)
def test_approved_pr_needing_repair_is_claimable_after_a_push(monkeypatch, pull, held) -> None:
    """The approval outlives the push, but red CI and conflicts still get a worker."""
    guards = _load_guards()
    import factory_approval

    monkeypatch.setattr(factory_approval, 'formal_head_approval', lambda *args: True)

    def gh_json(args):
        return pull if args[-1] == 'repos/o/r/pulls/7' else []

    hold = guards.dispatch_review_hold('o/r', 7, 'b' * 40, gh_json, reviewing=False)

    assert bool(hold) is held
    assert guards.head_has_formal_approval_no_findings('o/r', 7, 'b' * 40, gh_json) is held
