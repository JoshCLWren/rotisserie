"""Static contract for 7448: dispatch must not displace an approved PR head."""

from pathlib import Path


SRC = Path('.github/scripts/factory-work-controller.py').read_text(encoding='utf-8')
GUARDS = Path('.github/scripts/factory_approval_guards.py').read_text(encoding='utf-8')
CLAIM = Path('.github/scripts/free-model-factory-worker-primitives/01-claim.sh').read_text(encoding='utf-8')


def test_dispatch_assign_candidate_skips_formal_approved_head_no_findings() -> None:
    # Reuses existing approval-reading helper (no parallel approval parser).
    assert 'factory_approval.formal_head_approval(repo, pr_number, head, _fetch)' in GUARDS
    assert 'def head_has_formal_approval_no_findings(' in GUARDS
    assert "__import__('factory_approval_guards').head_has_formal_approval_no_findings(REPO, number, ah, gh_json)" in SRC
    assert "skipping PR #{number}: formal APPROVE with no findings" in SRC
    assert 'if not approved:' in GUARDS  # unapproved head => no skip


def test_worker_claim_unowned_pr_skips_formal_approved_head_no_findings() -> None:
    assert 'pr_head_has_formal_approval_no_findings() {' in CLAIM
    assert 'factory_approval.formal_head_approval(repo, pr, head, fetch)' in CLAIM
    assert 'if [[ -n "$head" ]] && pr_head_has_formal_approval_no_findings "$number" "$head"; then' in CLAIM
    assert 'skip claim: PR #${number} has formal APPROVE with no findings' in CLAIM
