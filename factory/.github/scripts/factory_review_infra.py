"""Did a worker run end because the reviewer produced no verdict?

The trusted worker logs ``released pr #N to <stage> at <stage> (<reason>)`` when it
hands a PR back. When that reason is one of ``INFRASTRUCTURE_REVIEW_FAILURE_REASONS``
(a dead agent, a timeout, a missing or unreadable verdict record) the run says
nothing about the PR's code, so the item-loop breaker does not count it (below its
backstop, see ``factory_item_loop``).

Only a review counts: the release stage must be one the current-commit cooling hold
covers (``REVIEW_RETRY_STAGES``), so a failure the dispatcher can bound is the only
kind the breaker forgives. The release line must follow the worker's last
``agent exit status`` or ``recovery exit status`` line (the trusted wrapper logs one
when each model session ends, so a model cannot print after its own session ended), and
the run's classified outcome must agree: a failed or timed-out run that delivered
nothing.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from factory_model_attempt_events import ANSI, PREFIXED_LINE
from factory_work_policy_base import INFRASTRUCTURE_REVIEW_FAILURE_REASONS, REVIEW_RETRY_STAGES

RELEASED = re.compile(
    r"^released pr #(?P<number>\d+) to \S+ at (?P<stage>\S+) \((?P<reason>[a-z][a-z0-9-]*)\)\s*$"
)
AGENT_EXIT = re.compile(r"^(?:agent|recovery) exit status -?\d+ for pr #(?P<number>\d+)\b")
AGREEING_CLASSES = frozenset({"work_failure", "agent_timeout"})


def review_infra_failure(outcome: Mapping[str, Any], job_log: str) -> bool:
    """True when this worker's review of its selected PR ended in an infrastructure failure."""
    number = str(outcome.get("selected_number") or "")
    worker = str(outcome.get("worker") or "")
    if outcome.get("selected_kind") != "pr" or not number or not worker:
        return False
    if outcome.get("delivery_outcome") == "persisted":
        return False
    if outcome.get("outcome_class") not in AGREEING_CLASSES:
        return False
    if str(outcome.get("action_kind") or "review") != "review":
        return False
    exited = -1
    release: tuple[int, str, str] | None = None
    for index, line in enumerate(PREFIXED_LINE.finditer(ANSI.sub("", job_log))):
        if line["worker"] != worker:
            continue
        if (done := AGENT_EXIT.match(line["message"])) and done["number"] == number:
            exited = index
        elif (gone := RELEASED.match(line["message"])) and gone["number"] == number:
            release = (index, gone["stage"], gone["reason"])
    if release is None or release[0] < exited or exited < 0:
        return False
    return (
        release[1] in REVIEW_RETRY_STAGES
        and release[2] in INFRASTRUCTURE_REVIEW_FAILURE_REASONS
    )


def main() -> int:
    """Print 1 or 0 for ``--outcome`` JSON and ``--log``, for the workflow's outcome line."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--outcome", required=True, type=Path)
    parser.add_argument("--log", required=True, type=Path)
    args = parser.parse_args()
    outcome = json.loads(args.outcome.read_text(encoding="utf-8"))
    log = args.log.read_text(encoding="utf-8", errors="replace")
    print(int(review_infra_failure(outcome, log)))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
