#!/usr/bin/env python3
"""Approval recognition for the factory merge guard: re-export facade.

Responsibilities live in single-purpose siblings (issue #900):

- ``factory_approval_policy`` decides review state from read evidence.
- ``factory_review_history`` reads and validates GitHub review history.
- ``factory_approval_evidence`` reads legacy exact-head evidence.

This module only re-exports their names so existing callers and tests keep
working; add new behavior to the owning sibling, not here.
"""

from __future__ import annotations

from factory_approval_evidence import exact_head_approved
from factory_approval_policy import (
    FORMAL_REVIEWER_DEFAULT,
    commit_trailer_models,
    formal_approval,
    formal_reviewer,
    formal_reviewer_for_author,
    pr_level_review_state,
)
from factory_review_history import (
    formal_approved_at_head,
    formal_head_approval,
    formal_pr_approval,
    strip_stale_approved,
)

__all__ = [
    "FORMAL_REVIEWER_DEFAULT",
    "commit_trailer_models",
    "exact_head_approved",
    "formal_approval",
    "formal_approved_at_head",
    "formal_head_approval",
    "formal_pr_approval",
    "formal_reviewer",
    "formal_reviewer_for_author",
    "pr_level_review_state",
    "strip_stale_approved",
]
