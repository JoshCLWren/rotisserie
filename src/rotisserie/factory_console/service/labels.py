"""Label doctor: audit and repair ready-for-work and lifecycle labels (issue #191).

The factory store and the controller frontier decide; labels are projections. The doctor
reads each open factory item once, plans its exact changes with the pure
factory label policy, and writes only per-label additions and removals after
re-reading the item, so a label someone adds meanwhile is never overwritten.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import ModuleType
from typing import Any
from urllib.parse import quote

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    obj,
    string,
)
from rotisserie.factory_console.service import (
    agent_holds,
    expired_claims,
    external,
    frontier,
    state_labels,
)

LIST_CAP = 3000


def policy() -> ModuleType:
    return runtime.module("factory_label_policy")


@dataclass
class Report:
    repository: str
    generated_at: str
    mode: str
    authority: str
    items: list[dict[str, object]] = field(default_factory=list)
    holds: list[dict[str, object]] = field(default_factory=list)
    applied: list[dict[str, object]] = field(default_factory=list)
    skipped: list[dict[str, object]] = field(default_factory=list)
    legacy_definitions: list[str] = field(default_factory=list)
    deleted_definitions: list[str] = field(default_factory=list)
    released_agents: list[dict[str, object]] = field(default_factory=list)
    released_claims: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "repository": self.repository,
            "generated_at": self.generated_at,
            "mode": self.mode,
            "authority": self.authority,
            "changes": self.items,
            "holds": self.holds,
            "applied": self.applied,
            "skipped": self.skipped,
            "legacy_definitions": self.legacy_definitions,
            "deleted_definitions": self.deleted_definitions,
            "released_agents": self.released_agents,
            "released_claims": self.released_claims,
        }


def _relevant(lp: ModuleType, labels: set[str], offered: bool) -> bool:
    if offered or "factory" in labels or labels & lp.CLAIM_LABELS:
        return True
    return any(
        label.startswith("factory") or lp.is_legacy(label) or lp.is_agent_label(label)
        for label in labels
    )


def complete_open_item(row: Mapping[str, Any]) -> bool:
    """Validate the issue-compatible row shape before any label mutation."""
    number = row.get("number")
    labels = row.get("labels")
    body = row.get("body")
    return (
        type(number) is int
        and number > 0
        and row.get("state") == "open"
        and "body" in row
        and (body is None or isinstance(body, str))
        and ("pull_request" not in row or isinstance(row["pull_request"], dict))
        and isinstance(labels, list)
        and all(
            isinstance(label, dict)
            and isinstance(label.get("name"), str)
            and bool(label["name"].strip())
            for label in labels
        )
        and len({label["name"] for label in labels}) == len(labels)
    )


def open_items(github: GitHub) -> list[dict[str, Any]]:
    """Every open issue and PR in one paginated read (the issues endpoint lists both)."""
    pages = json.loads(
        github.gh(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{github.repo}/issues?state=open&per_page=100",
        )
    )
    if not isinstance(pages, list) or not pages:
        raise ValueError("open issue listing is missing its paginated response")
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page_index, page in enumerate(pages, 1):
        if not isinstance(page, list) or (not page and page_index < len(pages)):
            raise ValueError(f"open issue listing has malformed page {page_index}")
        for row_index, row in enumerate(page, 1):
            if not isinstance(row, dict):
                raise ValueError(f"open issue listing has malformed row {page_index}:{row_index}")
            number = row.get("number")
            if type(number) is not int or not complete_open_item(row) or number in seen:
                raise ValueError(f"open issue listing has incomplete row {page_index}:{row_index}")
            seen.add(number)
            rows.append(row)
    if len(rows) >= LIST_CAP:
        raise ValueError("open issue listing reached its cap; the doctor needs a complete view")
    return rows


def _label_events(github: GitHub, number: int) -> list[dict[str, Any]] | None:
    try:
        pages = json.loads(
            github.gh(
                "api",
                "--paginate",
                "--slurp",
                f"repos/{github.repo}/issues/{number}/events?per_page=100",
            )
        )
    except GitHubError, ValueError:
        return None
    return [
        event
        for page in (pages if isinstance(pages, list) else [])
        if isinstance(page, list)
        for event in page
        if isinstance(event, dict)
    ]


def label_age(
    github: GitHub, number: int, label: str, now: datetime, updated_at: str = ""
) -> int | None:
    """Seconds since ``label`` was last added to the item, or None when unknown.

    GitHub stops listing events on a busy item, so the latest label add can be
    missing. The item's last update is never older than that add, which makes
    ``now - updated_at`` a safe lower bound for the label's age.
    """
    events = _label_events(github, number)
    if events is None:
        return None
    stamps = [
        event.get("created_at")
        for event in events
        if event.get("event") == "labeled"
        and isinstance(event.get("label"), dict)
        and event["label"].get("name") == label
    ]
    if not stamps or not isinstance(stamps[-1], str):
        if not updated_at:
            return None
        stamps = [updated_at]
    added = datetime.fromisoformat(str(stamps[-1]).replace("Z", "+00:00"))
    return max(0, int((now - added).total_seconds()))


def _timestamp(value: object) -> datetime | None:
    """Parse a GitHub timestamp as an aware instant; None when absent or malformed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def override_bot_added(
    github: GitHub, number: int, labels: set[str], updated_at: str = ""
) -> bool | None:
    """Provenance for factory:override: True when the factory bot last added it.

    GitHub stops listing events on a busy item, so the newest override event can
    be missing and an older bot add would look current. The item's last update is
    never older than that event, so when it is newer than the last listed event
    the history may be truncated: provenance is unknown and the label is held.
    """
    lp = policy()
    if lp.OVERRIDE not in labels:
        return None
    events = _label_events(github, number)
    if events is None:
        return None
    stamps = [stamp for event in events if (stamp := _timestamp(event.get("created_at")))]
    seen = _timestamp(updated_at)
    if seen is None or not stamps or seen > max(stamps):
        return None
    actors = [
        string(obj(event.get("actor")), "login")
        for event in events
        if event.get("event") == "labeled"
        and isinstance(event.get("label"), dict)
        and event["label"].get("name") == lp.OVERRIDE
    ]
    if not actors:
        return None
    return actors[-1] == "github-actions[bot]"


def audit(
    github: GitHub,
    *,
    now: datetime | None = None,
    snapshot: frontier.Frontier | None = None,
    items: list[dict[str, Any]] | None = None,
    state: Mapping[str, Mapping[str, bool]] | None = None,
) -> tuple[Report, list[tuple[dict[str, Any], Any]]]:
    """Plan every open item's repair without writing anything."""
    lp = policy()
    instant = now or datetime.now(UTC)
    snap = snapshot or frontier.capture(github, now=instant)
    rows = items if items is not None else open_items(github)
    settled = state if state is not None else state_labels.desired(github, now=instant, items=rows)
    leases, problem = frontier._active_leases(github.repo)
    neon_known = snap.authoritative_claim_available and not problem
    offers = {offer.target: offer for offer in snap.offers}
    report = Report(
        github.repo,
        instant.isoformat(),
        "dry-run",
        "Factory store and controller frontier" if neon_known else (problem or snap.authority_note),
    )
    plans: list[tuple[dict[str, Any], Any]] = []
    core = runtime.module("factory_work_policy")
    for row in rows:
        number = int(row["number"])
        kind = "pr" if "pull_request" in row else "issue"
        labels = {
            str(label.get("name")) for label in row.get("labels") or [] if isinstance(label, dict)
        }
        offer = offers.get(f"{kind}:{number}")
        if not _relevant(lp, labels, offer is not None):
            continue
        agents = agent_holds.agent_labels(labels)
        manual_only = core.eligibility.is_manual_only(string(row, "body"))
        if manual_only and not agents:
            # The controllers never write labels on a manual-only hold.
            report.holds.append({"target": f"{kind}:{number}", "holds": ["manual-only"]})
            continue
        if not neon_known:
            holder = lp.UNKNOWN_HOLDER
        elif offer is not None and offer.lease is not None:
            holder = lp.holder_from_lease(offer.lease)
        else:
            holder = lp.holder_from_lease(leases.get(number))
        claimed_age = (
            label_age(github, number, lp.CLAIMED, instant, string(row, "updated_at"))
            if lp.CLAIMED in labels
            else None
        )
        rejected_age = (
            label_age(github, number, lp.REJECTED, instant, string(row, "updated_at"))
            if lp.REJECTED in labels
            else None
        )
        override_auto = (
            override_bot_added(github, number, labels, string(row, "updated_at"))
            if lp.OVERRIDE in labels
            else None
        )
        status = offer.status if offer else None
        if (
            offer is not None
            and status == "candidate"
            and holder.kind == "none"
            and offer.action in lp.CLAIMABLE_ACTIONS
            and lp.CLAIMED not in labels
            and not agents
            and not manual_only
        ):
            # The frontier does not read check state; reserve-next does. A PR
            # whose checks are still running would only collect rejections.
            live, _ = live_now(github, offer.target, offer.action, offer.head_sha)
            status = "candidate" if live else "held"
        facts = lp.Facts(
            number,
            kind,
            frozenset(labels),
            holder,
            status,
            offer.action if offer else None,
            claimed_age,
            rejected_age,
            dict(settled.get(f"{kind}:{number}", {})),
            override_auto,
            {
                label: label_age(github, number, label, instant, string(row, "updated_at"))
                for label in agents
                if holder.kind != "unknown" and not holder.backs(label)
            },
            manual_only,
        )
        result = lp.plan(facts)
        if result.changes:
            report.items.append(result.as_dict(labels))
            plans.append((row, result))
        elif result.holds:
            report.holds.append({"target": f"{kind}:{number}", "holds": list(result.holds)})
    report.legacy_definitions = legacy_definitions(github)
    return report, plans


def live_now(github: GitHub, target: str, action: str, head: str | None) -> tuple[bool, str]:
    try:
        return external.live_now(github, target, action, head)
    except (GitHubError, ValueError) as exc:
        return False, str(exc)


def legacy_definitions(github: GitHub) -> list[str]:
    lp = policy()
    pages = json.loads(
        github.gh("api", "--paginate", "--slurp", f"repos/{github.repo}/labels?per_page=100")
    )
    names = [
        string(row, "name")
        for page in (pages if isinstance(pages, list) else [])
        if isinstance(page, list)
        for row in page
        if isinstance(row, dict)
    ]
    return sorted(name for name in names if lp.is_legacy(name))


def _fresh_labels(github: GitHub, number: int) -> set[str]:
    row = obj(github.repo_api(f"issues/{number}"))
    return {
        str(label.get("name"))
        for label in row.get("labels") or []  # type: ignore[union-attr]
        if isinstance(label, dict)
    }


def _define(github: GitHub, names: tuple[str, ...]) -> None:
    """Create a missing state label with its color and description before first use."""
    definitions = runtime.module("factory_state_labels").DEFINITIONS
    for name in names:
        if name not in definitions:
            continue
        color, description = definitions[name]
        fields = ["-f", f"name={name}", "-f", f"color={color}", "-f", f"description={description}"]
        try:
            github.gh("api", f"repos/{github.repo}/labels", "--method", "POST", *fields)
        except GitHubError:
            pass  # it exists already


def _write(github: GitHub, number: int, add: tuple[str, ...], remove: tuple[str, ...]) -> None:
    _define(github, add)
    if add:
        fields = [arg for label in add for arg in ("-f", f"labels[]={label}")]
        github.gh("api", f"repos/{github.repo}/issues/{number}/labels", "--method", "POST", *fields)
    for label in remove:
        try:
            github.gh(
                "api",
                f"repos/{github.repo}/issues/{number}/labels/{quote(label, safe='')}",
                "--method",
                "DELETE",
            )
        except GitHubNotFoundError:
            pass  # already gone: the change we wanted


def _demote_ready_store(
    github: GitHub, plans: list[tuple[dict[str, Any], Any]]
) -> list[dict[str, object]]:
    """Mirror label-doctor ready demotions into the store; no store leaves labels alone."""
    stages = {
        result.number: next(
            (label for label in result.add if label in ("factory:ci", "factory:changes-requested")),
            "",
        )
        for _row, result in plans
        if result.kind == "pr" and "factory:ready" in result.remove
    }
    targets = {number: stage for number, stage in stages.items() if stage}
    if not targets:
        return []
    try:
        runtime.module("factory_turso_stage").demote_ready(github.repo, targets)
    except Exception as exc:  # noqa: BLE001 - the doctor still writes the GitHub labels
        return [
            {
                "target": "store:ready-demotion",
                "reason": f"ready demotions were not written to the factory store: {exc}",
            }
        ]
    return []


def repair(
    github: GitHub,
    *,
    delete_legacy: bool = False,
    now: datetime | None = None,
    snapshot: frontier.Frontier | None = None,
    items: list[dict[str, Any]] | None = None,
    state: Mapping[str, Mapping[str, bool]] | None = None,
) -> Report:
    """Apply each planned change that still matches the item's live labels."""
    released: list[dict[str, object]] = []
    if items is None:
        # Dead claims go first, so the audit below already sees their items as free.
        leases, problem = frontier._active_leases(github.repo)
        rows = open_items(github)
        if not problem:
            released = agent_holds.release(github, leases, rows)
            released += expired_claims.release(github, now or datetime.now(UTC))
    else:
        rows = items
    report, plans = audit(github, now=now, snapshot=snapshot, items=rows, state=state)
    report.mode = "repair"
    report.released_claims = released
    report.skipped.extend(_demote_ready_store(github, plans))
    for row, result in plans:
        number = result.number
        before = {
            str(label.get("name")) for label in row.get("labels") or [] if isinstance(label, dict)
        }
        try:
            live = _fresh_labels(github, number)
        except GitHubError as exc:
            report.skipped.append({"target": f"{result.kind}:{number}", "reason": str(exc)})
            continue
        if live != before:
            # Someone changed the item since the audit read it. The next pass
            # plans from that newer state instead of overwriting it.
            report.skipped.append(
                {"target": f"{result.kind}:{number}", "reason": "labels changed since audit"}
            )
            continue
        try:
            _write(github, number, result.add, result.remove)
        except GitHubError as exc:
            report.skipped.append({"target": f"{result.kind}:{number}", "reason": str(exc)})
            continue
        report.applied.append(result.as_dict(before))
        agents = agent_holds.agent_labels(set(result.remove))
        if agents:
            entry: dict[str, object] = {"number": number, "agents": agents, "status": "released"}
            try:
                agent_holds.explain_removal(github, number, agents)
            except GitHubError as exc:
                entry["comment_error"] = str(exc)
            report.released_agents.append(entry)
    if delete_legacy:
        for name in report.legacy_definitions:
            try:
                github.gh(
                    "api",
                    f"repos/{github.repo}/labels/{quote(name, safe='')}",
                    "--method",
                    "DELETE",
                )
            except GitHubError as exc:
                report.skipped.append({"target": f"label:{name}", "reason": str(exc)})
                continue
            report.deleted_definitions.append(name)
    return report
