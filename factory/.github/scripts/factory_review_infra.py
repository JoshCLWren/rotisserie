"""Did a worker run end because the reviewer produced no verdict?

The trusted worker logs ``released pr #N to <stage> at <stage> (<reason>)`` when it
hands a PR back. When that reason is one of ``INFRASTRUCTURE_REVIEW_FAILURE_REASONS``
(a dead agent, a timeout, a missing or unreadable verdict record) the run says
nothing about the PR's code, so the item-loop breaker must not count it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from factory_model_attempt_events import ANSI, PREFIXED_LINE
from factory_work_policy_base import INFRASTRUCTURE_REVIEW_FAILURE_REASONS

RELEASED = re.compile(
    r"^released pr #(?P<number>\d+) to \S+ at \S+ \((?P<reason>[a-z][a-z0-9-]*)\)\s*$"
)


def review_infra_failure(outcome: Mapping[str, Any], job_log: str) -> bool:
    """True when this worker's last release of its selected PR was an infrastructure failure."""
    number = str(outcome.get("selected_number") or "")
    worker = str(outcome.get("worker") or "")
    if outcome.get("selected_kind") != "pr" or not number or not worker:
        return False
    if outcome.get("delivery_outcome") == "persisted":
        return False
    reason = ""
    for line in PREFIXED_LINE.finditer(ANSI.sub("", job_log)):
        if line["worker"] != worker:
            continue
        released = RELEASED.match(line["message"])
        if released and released["number"] == number:
            reason = released["reason"]
    return reason in INFRASTRUCTURE_REVIEW_FAILURE_REASONS
