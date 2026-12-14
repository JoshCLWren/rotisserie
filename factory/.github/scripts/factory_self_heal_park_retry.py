#!/usr/bin/env python3
"""A parked PR is a failed attempt: the sweep closes it and requeues its issue.

A PR the loop breaker parked, still at a parked head, is closed in the same
sweep. The closing comment gives the park's findings and the last review, the
branch stays, and the linked issue goes back to the queue with a link to the
closed PR. The second closed attempt on one issue labels it ``umbrella``, so the
split sweep (``factory_self_heal_split``) breaks it into smaller issues instead
of sending a third worker at the same task. An issue that cannot be split (a
split child, an epic or PRD, an acceptance parent) is requeued as before.

A push ends the park by itself, because a park holds only its parked heads.
The exemptions of the park itself apply: owner override or claim, an outside
agent, an active incident, a live lease. A closure belongs to the exact head it
judged, and a closure the store already holds at the current head means a person
reopened the PR: the factory never closes one head twice. An approval recorded
at the current head also supersedes the park.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import factory_item_loop as loop
import factory_self_heal as heal
import factory_self_heal_rules as rules
import factory_turso_loops as turso_loops
from factory_issue_intake_guard import sliced_issue
from factory_work_policy import OWNER_RE, STAGE_LABELS
from factory_work_policy_base import linked_issue_from_pr

MAX_PER_SWEEP = 3
SPLIT_AFTER = 2
SPLIT_LABEL = "umbrella"
NOTE_MARKER = "factory-park-closed-v1"
NOTE_RE = re.compile(rf"{NOTE_MARKER}:issue-(?P<issue>\d+):pr-(?P<pr>\d+):park-")
# A park is evidence, not a code verdict. A small real diff (not lockfiles or
# generated artifacts) can be released for one targeted repair; only a closed
# issue or a large/stale diff is closed and requeued.
REAL_FILE_LIMIT = 4
REAL_LINE_LIMIT = 200
GENERATED = re.compile(
    r"(?:^|/)(?:pnpm-lock\.yaml|package-lock\.json|yarn\.lock|Cargo\.lock|uv\.lock|"
    r"poetry\.lock)$|(?:^|/)(?:frontend/src/generated|native/contracts|docs/api/|"
    r"\.file-size-baseline)/"
)


def closures_statement(repo: str) -> tuple[str, dict[str, Any]]:
    return (
        "SELECT created_at, detail ->> 'pr' AS pr, detail ->> 'kind' AS kind,"
        " detail ->> 'head' AS head, detail ->> 'park' AS park,"
        " detail ->> 'text' AS text FROM factory_state_events"
        " WHERE repo = :repo AND event_type = 'factory_self_heal'"
        " AND detail ->> 'kind' IN (:closed, :parked, :retry)"
        " AND created_at > unixepoch() - :lookback",
        {
            "repo": repo,
            "closed": rules.PARK_CLOSED,
            "parked": rules.LOOP_PARKED,
            "retry": rules.PARK_RETRY,
            "lookback": turso_loops.PARK_LOOKBACK_SECONDS,
        },
    )


def evidence(repo: str) -> dict[str, Any]:
    """Parks, the heads already closed, park texts and prior salvage retries."""
    import factory_turso_core as core

    park_rows, rows = core.store().reads(
        [turso_loops.parks_statement(repo), closures_statement(repo)]
    )
    closed_heads: set[tuple[int, str]] = set()
    texts: dict[int, str] = {}
    retries: dict[int, int] = {}
    for row in sorted(rows, key=lambda row: int(row["created_at"])):
        if not str(row["pr"] or "").isdecimal():
            continue
        pr = int(row["pr"])
        if row["kind"] == rules.LOOP_PARKED:
            texts[pr] = str(row["text"] or "")
        elif row["kind"] == rules.PARK_RETRY:
            retries[pr] = retries.get(pr, 0) + 1
        else:
            closed_heads.add((pr, str(row["head"] or "")))
    return {
        "parks": turso_loops.parks(park_rows),
        "closed_heads": closed_heads,
        "texts": texts,
        "retries": retries,
    }


def settled(found: Mapping[str, Any], pr: int, head: str) -> str:
    """Why this head is already judged, or "" while a park may still act on it.

    A closure records the head it judged, not the moment it decided. One at the
    current head, with the PR open again, can only mean a person reopened it: the
    factory never reopens its own closure, and the old park-id key missed it
    whenever the next sweep minted a new park or closed without one.
    """
    if head and (pr, head) in found.get("closed_heads", ()):
        return "reopened after closure"
    return ""


def runtime_model(source: str, model: str) -> str:
    """The dispatcher's provider/model identifier, or "" when this source has none."""
    from factory_manual_model import ManualModelUnavailable, runtime_prefix, validate_model_syntax

    try:
        prefix = runtime_prefix(source)
        name = model if model.startswith(prefix) else f"{prefix}{model}"
        validate_model_syntax(source, name)
    except ManualModelUnavailable:
        return ""
    return name


def _number(row: Mapping[str, Any]) -> int:
    value = row.get("number")
    return value if isinstance(value, int) else 0


def _head(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


def _branch(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("ref") or "") if isinstance(head, Mapping) else ""


def last_review(comments: Sequence[Mapping[str, Any]]) -> str:
    """The newest trusted semantic review on the PR, trimmed, or a note that none exists."""
    import factory_review_policy as policy

    for body in reversed(policy.controller_comment_bodies(comments)):
        first = body.splitlines()[0] if body else ""
        found = policy.parse_review_marker(first)
        if found:
            excerpt = " ".join(body.split("\n", 1)[-1].split())[:1200]
            return f"{found['verdict']} at `{found['head'][:12]}`: {excerpt}"
    return "none recorded"


def closing_text(
    pull: Mapping[str, Any], park: str, review: str, reason: str = ""
) -> str:
    pr = _number(pull)
    lead = reason or "a failed attempt"
    note = f" Park: {park}." if park else ""
    return (
        f"Closed #{pr} as {lead}.{note} Last review: {review}. The branch"
        f" `{_branch(pull)}` stays at `{_head(pull)[:12]}`; the linked issue is"
        " back in the queue with this PR as context. Reopen this PR to undo."
    )


def earlier_attempts(comments: Sequence[Mapping[str, Any]], issue: int, pr: int) -> set[int]:
    """Other PRs the factory already closed as failed attempts on this issue."""
    found = set()
    for comment in comments:
        for match in NOTE_RE.finditer(str(comment.get("body") or "")):
            if int(match["issue"]) == issue and int(match["pr"]) != pr:
                found.add(int(match["pr"]))
    return found


def split_labels(row: Mapping[str, Any], labels: set[str]) -> set[str] | None:
    """The requeued labels plus ``umbrella`` when the split sweep would take the issue."""
    from factory_self_heal_split import splittable

    wanted = labels | {SPLIT_LABEL}
    candidate = {**row, "labels": [{"name": name} for name in wanted]}
    return wanted if splittable(candidate) else None


def requeue(
    github: heal.GitHub,
    issue: int,
    pull: Mapping[str, Any],
    park: int,
    *,
    force_split: bool = False,
) -> str:
    from factory_adopter import MARKER_PREFIX
    from factory_no_progress_retirement import requeued_labels

    row = github.api(f"issues/{issue}")
    if not isinstance(row, Mapping) or row.get("state") != "open":
        return "closed"
    pr = _number(pull)
    comments = github.comments(issue)
    tries = len(earlier_attempts(comments, issue, pr)) + 1
    labels = requeued_labels(heal.labels(row))
    split = (
        split_labels(row, labels)
        if labels is not None and (force_split or tries >= SPLIT_AFTER)
        else None
    )
    marker = f"<!-- {MARKER_PREFIX}-{NOTE_MARKER}:issue-{issue}:pr-{pr}:park-{park} -->"
    if not any(marker in str(c.get("body") or "") for c in comments):
        note = (
            f"{marker}\n\n**Factory:** PR #{pr} ({pull.get('html_url') or ''}) was closed as a"
            " failed attempt. Read that PR and its last review before you start, and reuse"
            f" what applies: branch `{_branch(pull)}`, head `{_head(pull)}`."
        )
        if split is not None:
            note += (
                f" This issue now has {tries} failed attempts, so the factory labels it"
                f" `{SPLIT_LABEL}` and splits it into smaller issues."
            )
        github.api(f"issues/{issue}/comments", "--method", "POST", payload={"body": note})
    if labels is None:
        return "owned"
    github.api(
        f"issues/{issue}/labels", "--method", "PUT", payload={"labels": sorted(split or labels)}
    )
    return "split" if split is not None else "requeued"


def close(
    github: heal.GitHub,
    store: heal.Store,
    pull: Mapping[str, Any],
    found: Mapping[str, Any],
    park: int,
    reason: str = "",
    *,
    force_split: bool = False,
    since: datetime,
) -> dict[str, Any]:
    """Comment, hand the issue back and close; the store event comes last.

    Each step before the close is safe to repeat, so a failed pass is finished by
    the next one. A head already approved no longer needs the park's verdict, and
    neither does a head a reviewer engaged with after the park: any verdict, any
    review submission, any review comment, or a substantive issue comment makes
    the park's "nothing changed" premise false. Review activity is read from all
    three endpoints at once; when that read is incomplete the PR is preserved,
    because an unproven history is not "no review".
    """
    pr, head = _number(pull), _head(pull)
    if not head:
        return {"pr": pr, "status": "preserve", "reason": "current head unknown"}
    try:
        activity = github.review_activity(pr)
    except Exception:  # noqa: BLE001 - an unreadable history must not close a head
        return {"pr": pr, "status": "preserve", "reason": "review activity unreadable"}
    import factory_review_engagement as engagement
    import factory_review_policy as policy

    if policy.current_head_approvers(
        policy.controller_comment_bodies(activity), pr=pr, head=head
    ):
        return {"pr": pr, "status": "approved at the current head"}
    if engagement.review_engagement(activity, pr=pr, head=head, since=since):
        return {"pr": pr, "status": "reviewed at the current head"}
    comments = activity
    text = closing_text(pull, found["texts"].get(pr, ""), last_review(comments), reason)
    ref = f"closed-{park}"
    posted = any(
        heal_row["kind"] == rules.PARK_CLOSED and heal_row["ref"] == ref
        for heal_row in rules.heals(comments, pr=pr)
    )
    if not posted:
        body = rules.comment_body(kind=rules.PARK_CLOSED, pr=pr, head=head, ref=ref, text=text)
        github.api(f"issues/{pr}/comments", "--method", "POST", payload={"body": body})
    shape = {"headRefName": _branch(pull), "body": pull.get("body"), "title": pull.get("title")}
    issue = linked_issue_from_pr(shape) or sliced_issue(shape)
    handoff = (
        requeue(github, issue, pull, park, force_split=force_split)
        if issue
        else "no linked issue"
    )
    github.api(f"pulls/{pr}", "--method", "PATCH", payload={"state": "closed"})
    store.record(
        [heal.event(kind=rules.PARK_CLOSED, pr=pr, head=head, ref=ref, text=text, park=park)]
    )
    return {
        "kind": rules.PARK_CLOSED,
        "pr": pr,
        "issue": issue,
        "issue_status": handoff,
        "text": text,
    }


def exempt(
    store: heal.Store, pull: Mapping[str, Any], incidents: frozenset[int], repo: str
) -> str:
    names = heal.labels(pull)
    if loop.bypassed(names) or heal.owner_authored(pull, repo):
        return "owner"
    if any(name.startswith("agent:") for name in names):
        return "outside agent"
    if _number(pull) in incidents:
        return "incident"
    return store.holder(_number(pull)) or ""


def linked_issue(pull: Mapping[str, Any]) -> int | None:
    """The issue a PR advances, using the factory's own link resolver."""
    shape = {
        "headRefName": _branch(pull),
        "body": pull.get("body"),
        "title": pull.get("title"),
    }
    return linked_issue_from_pr(shape) or sliced_issue(shape)


def issue_row(github: heal.GitHub, issue: int) -> Mapping[str, Any] | None:
    """The linked issue, or None when it cannot be read (fail closed)."""
    try:
        row = github.api(f"issues/{issue}")
    except Exception:  # noqa: BLE001 - an unreadable issue preserves the park
        return None
    return row if isinstance(row, Mapping) else None


def issue_state(github: heal.GitHub, issue: int) -> str | None:
    """The linked issue's state, or None when it cannot be read (fail closed)."""
    row = issue_row(github, issue)
    if row is None:
        return None
    return str(row.get("state") or "").lower() or None


def real_diff(github: heal.GitHub, pr: int) -> tuple[int, int] | None:
    """Count changed files and lines after dropping lockfiles and generated artifacts."""
    try:
        rows = github.api(f"pulls/{pr}/files?per_page=100")
    except Exception:  # noqa: BLE001 - an unreadable diff preserves the park
        return None
    if not isinstance(rows, list):
        return None
    if len(rows) >= 100:
        # The endpoint page is full: never call a diff this wide salvageable.
        return REAL_FILE_LIMIT + 1, 0
    files = lines = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        path = str(row.get("filename") or "")
        if not path or GENERATED.search(path):
            continue
        files += 1
        additions, deletions = row.get("additions"), row.get("deletions")
        lines += additions if isinstance(additions, int) else 0
        lines += deletions if isinstance(deletions, int) else 0
    return files, lines


def classify(
    github: heal.GitHub, pull: Mapping[str, Any], retries: Mapping[int, int]
) -> dict[str, str]:
    """Decide a parked PR from evidence, never from age alone.

    A closed linked issue makes the PR superseded. An open issue with a small
    real diff gets one targeted repair. A large diff, or a second park after
    that repair, closes as a failed attempt and requeues the issue. Missing
    evidence preserves the PR for the next sweep.
    """
    pr = _number(pull)
    issue = linked_issue(pull)
    if issue is None:
        return {"kind": "preserve", "reason": "no linked issue"}
    state = issue_state(github, issue)
    if state is None:
        return {"kind": "preserve", "reason": "linked issue state unreadable"}
    if state == "closed":
        return {"kind": "superseded", "reason": "the linked issue is already closed"}
    if retries.get(pr, 0) >= 1:
        return {"kind": "failed", "reason": "a salvage retry already ran"}
    changes = real_diff(github, pr)
    if changes is None:
        return {"kind": "preserve", "reason": "changed files unreadable"}
    files, lines = changes
    if 0 < files <= REAL_FILE_LIMIT and lines <= REAL_LINE_LIMIT:
        return {"kind": "salvage", "reason": f"the real diff is {files} file(s) and {lines} line(s)"}
    return {"kind": "failed", "reason": f"the real diff is {files} file(s) and {lines} line(s)"}


def salvage(
    github: heal.GitHub,
    store: heal.Store,
    pull: Mapping[str, Any],
    park: int,
    reason: str,
    *,
    release_park: bool = True,
) -> dict[str, Any]:
    """Release one park for the action the PR actually needs, without closing it."""
    pr, head = _number(pull), _head(pull)
    if release_park and not turso_loops.release(github.repo, pr, head, f"salvage-{park}"):
        return {"pr": pr, "status": "preserve", "reason": "park release unavailable"}
    labels = heal.labels(pull)
    changes_requested = "factory:changes-requested" in labels
    conflicted = str(pull.get("mergeStateStatus") or "").upper() == "CONFLICTING"
    labels.discard("factory:parked")
    for stage in STAGE_LABELS:
        labels.discard(stage)
    if changes_requested:
        action = "review-findings"
        labels.add("factory:changes-requested")
    elif conflicted:
        action = "merge-conflict"
        labels.add("factory:review")
        labels.add("factory:merge-conflict")
    else:
        action = "review"
        labels.add("factory:review")
    if not any(OWNER_RE.fullmatch(name) for name in labels):
        labels.add("factory:unowned")
    github.api(f"issues/{pr}/labels", "--method", "PUT", payload={"labels": sorted(labels)})
    text = (
        f"Factory park retry: {reason}. Releasing the park for a {action} worker at"
        f" the current head `{head[:12]}`. If that worker makes no progress, the next"
        " sweep closes this PR as a failed attempt and requeues its issue."
    )
    github.api(f"issues/{pr}/comments", "--method", "POST", payload={"body": text})
    store.record(
        [heal.event(kind=rules.PARK_RETRY, pr=pr, head=head, ref=f"salvage-{park}", text=text)]
    )
    return {"kind": rules.PARK_RETRY, "pr": pr, "status": "salvaged", "action": action}


def resolve_long_parks(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Classify each parked PR from evidence, then salvage, close or preserve it."""
    if not store.enabled():
        return []
    found = evidence(github.repo)
    due = []
    for pull in pulls:
        park = found["parks"].get(f"pr:{_number(pull)}")
        if park and _head(pull) in turso_loops.parked_heads(park):
            due.append((pull, int(park["at"].timestamp())))
    if not due:
        return []
    from factory_self_heal_loops import incident_pulls

    incidents = incident_pulls(github, pulls)
    done: list[dict[str, Any]] = []
    taken = 0
    for pull, park in due:
        pr = _number(pull)
        why = exempt(store, pull, incidents, github.repo)
        if why:
            done.append({"pr": pr, "status": why})
            continue
        if reason := settled(found, pr, _head(pull)):
            done.append({"pr": pr, "status": reason})
            continue
        disposition = classify(github, pull, found["retries"])
        if disposition["kind"] == "preserve":
            done.append({"pr": pr, "status": "preserve", "reason": disposition["reason"]})
            continue
        if budget.dry_run or taken >= MAX_PER_SWEEP or not budget.take():
            done.append({"pr": pr, "status": f"would-{disposition['kind']}"})
            continue
        taken += 1
        if disposition["kind"] == "salvage":
            done.append(salvage(github, store, pull, park, disposition["reason"]))
            continue
        prefix = "superseded: " if disposition["kind"] == "superseded" else "a failed attempt: "
        done.append(
            close(
                github,
                store,
                pull,
                found,
                park,
                prefix + disposition["reason"],
                since=datetime.fromtimestamp(park, UTC),
            )
        )
    return done
