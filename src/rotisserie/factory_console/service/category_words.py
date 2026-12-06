"""Operator words for each queue-verdict reason code."""

from __future__ import annotations

CATEGORY_WORDS = {
    "has-pr": "already have a pull request",
    "held": "are being worked on",
    "dependency": "wait on another issue",
    "blocked": "are labeled blocked",
    "manual-only": "are marked manual-only",
    "parent": "are epics or parent work",
    "finished": "are already finished",
    "excluded": "are on the do-not-execute list",
    "backpressure": "wait while open pull requests finish (intake backpressure)",
    "intake": "were held back by Rotisserie intake",
    "wip-limit": "wait for the open-PR limit",
    "review-limit": "wait for the review backlog to drain",
    "parked-limit": "wait for the owner to handle parked PRs (baste recap)",
    "dedicated-branch": "wait for their dedicated branch",
    "incident": "wait for an open incident to end",
    "closed": "are closed",
    "other": "for other reasons",
}
