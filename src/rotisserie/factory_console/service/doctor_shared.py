"""Doctor checks that scan the whole backlog: gate rejections and shared failures.

Split from ``doctor`` so each service module stays under the file-size cap;
``doctor`` re-exports both checks for existing callers.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, integer, obj, string
from rotisserie.factory_console.service import baseline, checks, outcomes, providers, queue
from rotisserie.factory_console.service.doctor_published import Finding
from rotisserie.factory_console.service.doctor_run import parallel_reads

# A gate rejecting this share of recent finished workers (and at least this many)
# is a factory problem, not a model problem.
SYSTEMIC_SHARE = 0.5
SYSTEMIC_MINIMUM = 3
GATE = re.compile(r"factory fast checks failed: (?P<gate>[^(;]+)")


def systemic_rejection(found: list[outcomes.RequestOutcome]) -> Finding:
    """One factory gate rejecting most finished workers is a factory bug."""
    finished = [item for item in found if item.worker_result and item.worker_result != "running"]
    gates = Counter(
        match.group("gate").strip()
        for item in finished
        if (match := GATE.search(item.worker_message))
    )
    if not gates:
        return Finding(
            "worker rejections",
            "ok",
            f"no factory gate is rejecting workers ({len(finished)} finished recently)",
        )
    gate, count = gates.most_common(1)[0]
    if count >= SYSTEMIC_MINIMUM and count >= SYSTEMIC_SHARE * len(finished):
        return Finding(
            "worker rejections",
            "fail",
            f"{count} of {len(finished)} recent workers were rejected by the same factory gate: "
            f"{gate}. That points at the gate or the repository, not the models",
            "baste outcomes --all shows each rejection; compare the gate with main",
        )
    return Finding(
        "worker rejections",
        "warn" if count >= SYSTEMIC_MINIMUM else "ok",
        f"most common factory gate rejection: {gate} ({count} of {len(finished)})",
    )


def shared_failures(github: GitHub, now: datetime) -> Finding:
    """Backlog PRs red because of main, not because of their own change."""
    variables = providers.repository_variables(github)
    board = queue.summarize_queue(github, now=int(now.timestamp()), variables=variables).board
    backlog = runtime.completion_backlog(list(board.prs))
    # The board rows already carry each PR's head sha (gh pr list fields):
    # reuse it instead of re-reading pulls/{n} per backlog PR, here and in
    # the sync loop below. A row without a head falls back to that read.
    heads = {
        number: string(row, "headRefOid")
        for row in board.prs
        if isinstance(row, dict) and (number := integer(row, "number")) is not None
    }

    def failing_for(live: GitHub, item: runtime.BacklogPR) -> list[checks.FailingCheck]:
        head = heads.get(item.number, "")
        if head:
            return checks.failing_checks_at(live, head)
        return checks.failing_checks(live, item.number)

    numbers = [item.number for item in backlog]
    red = dict(zip(numbers, parallel_reads(github, backlog, failing_for), strict=True))
    report = baseline.analyze(github, {number: found for number, found in red.items() if found})
    broken = [item for item in report.incidents if item.state == "broken"]
    if broken:
        first = broken[0]
        return Finding(
            "shared failures",
            "fail",
            first.text,
            (f"Likely cause: {first.cause}. " if first.cause else "")
            + "baste unstick --dry-run shows the evidence; no worker is sent "
            "to these PRs until main is fixed",
        )
    # Conflicting PRs get merge-conflict work, which merges main; update-branch cannot.
    free = {item.number for item in backlog if item.free and not item.conflicted}
    syncs = []
    waiting = []
    for number in sorted(red):
        if not report.needs_sync(number):
            continue
        if number not in free:
            waiting.append(f"#{number}")
            continue
        head = heads.get(number) or string(
            obj(obj(github.repo_api(f"pulls/{number}")).get("head")), "sha"
        )
        if head:
            syncs.append(f"pr:{number}@{head}")
    held = (
        f"; {', '.join(waiting)} also need it once their workers finish (a review or "
        "repair round on the old base fails validation on main's old files)"
        if waiting
        else ""
    )
    if syncs:
        names = ", ".join(f"#{item.split('@')[0][3:]}" for item in syncs)
        return Finding(
            "shared failures",
            "warn",
            f"main has moved past the failures on {names}; their branches need main merged "
            f"in{held}",
            fix="sync-main",
            targets=tuple(syncs),
        )
    if waiting:
        return Finding(
            "shared failures",
            "warn",
            f"main has moved past the failures on {', '.join(waiting)}, but workers hold them; "
            "sync each once its worker finishes",
            "baste doctor --fix syncs the ones no worker holds",
        )
    return Finding("shared failures", "ok", "no backlog PR is red because of main")
