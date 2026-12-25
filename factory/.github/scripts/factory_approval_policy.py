#!/usr/bin/env python3
"""Pure approval policy: decide review state from already-read evidence.

No GitHub reads here. ``pr_level_review_state`` is the canonical PR-level
verdict (issue #886): the latest applicable trusted formal review decides,
approval survives head changes, only a later explicit rejection reopens.
Reading reviews from GitHub lives in ``factory_review_history``; legacy
exact-head evidence lives in ``factory_approval_evidence``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

_TRUSTED_ASSOC = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_MODEL_LINE = re.compile(r"(?mi)^[ \t]*Model:[ \t]*(.+?)[ \t]*$")
_VIA_MODEL = re.compile(r"(?mi)^[ \t]*via:[ \t]*local/(\S+)")
_VERDICT = re.compile(
    r"(?mi)^[ \t]*Verdict:[ \t]*(approve|repair|changes[- ]requested)[ \t]*\.?[ \t]*$"
)
_READ_ERRORS = (RuntimeError, ValueError)
FORMAL_REVIEWER_DEFAULT = "RotisserieOven"


def _model_key(value: str) -> str:
    """The comparable core of a model label: before any note, after any route."""
    return value.split("(", 1)[0].strip().lower().rsplit("/", 1)[-1].strip()


def _final_verdict(body: str) -> str | None:
    found = _VERDICT.findall(body)
    return found[-1].lower().replace(" ", "-") if found else None


def formal_reviewer() -> str:
    """The primary login designated for formal APPROVED reviews."""
    named = os.environ.get("FACTORY_FORMAL_REVIEWER")
    if named:
        return named
    try:
        from factory_adopter import identities

        return identities()["reviewer"] or FORMAL_REVIEWER_DEFAULT
    except Exception:
        return FORMAL_REVIEWER_DEFAULT


def formal_reviewer_for_author(author_login: str | None, reviewer: str | None = None) -> str | None:
    """Return one trusted native reviewer login, or None when no distinct login exists.

    Only the trusted gate process may opt in via FACTORY_ALTERNATE_FORMAL_REVIEWER.
    Never take the alternate from PR files, labels, comments, or requested reviewers.
    This selects an existing native review; it neither posts reviews nor grants credentials.
    """
    author = (author_login or "").strip().lower()
    primary = (reviewer or formal_reviewer()).lower()
    if not author or author == "null":
        return None
    if author != primary:
        return primary
    alternate = os.environ.get("FACTORY_ALTERNATE_FORMAL_REVIEWER", "")
    if alternate.lower() in {primary, "null"} or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}", alternate, flags=re.ASCII | re.IGNORECASE
    ):
        return None
    return alternate.lower()


def formal_approval(
    reviews: object,
    *,
    head: str,
    reviewer: str | None = None,
    author_login: str | None = None,
) -> dict[str, object] | None:
    """The formal reviewer's APPROVED review on ``head``, or None.

    Pure: ``reviews`` is the REST reviews list. The newest review by the
    formal reviewer on this exact commit must be APPROVED (a later
    CHANGES_REQUESTED on the same head supersedes an earlier approval), and
    the reviewer must not be the PR author (head-author != reviewer).
    A missing or unreadable author never proves independence.
    """
    expected = formal_reviewer_for_author(author_login, reviewer)
    if expected is None:
        return None
    best: tuple[str, dict[str, object]] | None = None
    for row in reviews if isinstance(reviews, list) else []:
        if not isinstance(row, dict):
            continue
        login = str((row.get("user") or {}).get("login") or "").lower()
        if login != expected or str(row.get("commit_id") or "") != head:
            continue
        stamp = str(row.get("submitted_at") or "")
        if best is None or stamp >= best[0]:
            best = (stamp, row)
    if best is None:
        return None
    review = best[1]
    if str(review.get("state") or "").upper() != "APPROVED":
        return None
    return review


def _reviewer_pair(body: object) -> dict[str, str | None]:
    """Provider/model pair named by a review body's Model line, if any."""
    models = _MODEL_LINE.findall(str(body or ""))
    if not models:
        return {"provider": None, "model": None}
    raw = models[-1].split("(", 1)[0].strip()
    provider, sep, model = raw.rpartition("/")
    return {
        "provider": provider.strip().lower() or None if sep else None,
        "model": (model if sep else raw).strip().lower() or None,
    }


def _decides(row: dict, login: str, state: str, reviewer: str) -> bool:
    """Only the formal reviewer approves; any trusted reviewer can reject."""
    if login == reviewer and state in {"APPROVED", "DISMISSED"}:
        return True
    if login != reviewer and row.get("author_association") not in _TRUSTED_ASSOC:
        return False
    if state == "CHANGES_REQUESTED":
        return True
    return state == "COMMENTED" and _final_verdict(str(row.get("body") or "")) in {
        "repair",
        "changes-requested",
    }


def commit_trailer_models(message: str) -> list[str]:
    """Models a commit message names in ``Model:`` or ``via:`` trailers."""
    return _MODEL_LINE.findall(message) + _VIA_MODEL.findall(message)


def pr_level_review_state(
    reviews: object,
    *,
    author_login: str | None = None,
    reviewer: str | None = None,
    contributor_models: Sequence[str] = (),
) -> dict[str, object] | None:
    """Canonical PR-level independent review state, or None if unproven.

    The latest applicable trusted formal review decides: APPROVED approves
    the PR durably across later head changes; a later CHANGES_REQUESTED or
    DISMISSED reopens review; a subsequent APPROVED restores approval.
    COMMENTED and PENDING reviews are evidence only and never decide.
    The reviewer must not be the PR author. When the approving review names
    a model that matches a contributing author's model, independence is not
    proven and the state fails closed; an unnamed model is assumed distinct
    (owner call, Dec 24: do not belabor provenance). The returned state
    names the original reviewed SHA, never the current head.
    """
    expected = formal_reviewer_for_author(author_login, reviewer)
    if expected is None:
        return None
    deciding: list[tuple[str, int, dict]] = []
    for row in reviews if isinstance(reviews, list) else []:
        if not isinstance(row, dict):
            return None
        login = str((row.get("user") or {}).get("login") or "").lower()
        state = str(row.get("state") or "").upper()
        if not _decides(row, login, state, expected):
            continue
        stamp = str(row.get("submitted_at") or "")
        review_id = row.get("id")
        deciding.append((stamp, review_id if type(review_id) is int else 0, row))
    if not deciding:
        return None
    stamp, _rid, review = max(deciding, key=lambda item: (item[0], item[1]))
    state = str(review.get("state") or "").upper()
    pair = _reviewer_pair(review.get("body"))
    contributors = {_model_key(model) for model in contributor_models if model}
    if state == "APPROVED" and pair["model"] and _model_key(pair["model"]) in contributors:
        return None
    return {
        "status": "approved" if state == "APPROVED" else "changes_requested",
        "approved": state == "APPROVED",
        "reviewer": str((review.get("user") or {}).get("login") or "").lower(),
        "review_id": review.get("id") if type(review.get("id")) is int else None,
        "reviewed_sha": str(review.get("commit_id") or "") or None,
        "submitted_at": stamp or None,
        "provider": pair["provider"],
        "model": pair["model"],
    }
