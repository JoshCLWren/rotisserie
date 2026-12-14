"""Reopen a pull request the factory closed, without the factory closing it again.

The loop breaker parks a PR at one head, and the self-heal sweep closes a
parked PR as a failed attempt. Reopening it by hand is not enough: the park,
the retry budget and the labels still describe the closed attempt. This service
undoes all three the way the factory understands them:

* a trusted ``loop-released`` comment (and the store's ``loop-released`` event
  when the store is reachable) supersedes the park;
* the store release also re-ages the item-loop window, so only worker runs
  after the reopen count toward a new park;
* the pull request is reopened and its labels return to ``factory``,
  ``factory:review`` and ``factory:unowned``, dropping stale stages and claims.

Refusals change nothing: an open, unparked PR has nothing to reopen, and a
claimed PR belongs to its worker until that claim is finished or revoked.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    label_names,
    obj,
    string,
)
from rotisserie.factory_console.service import bridge, loops
from rotisserie.factory_console.service.sync import store_configured
from rotisserie.factory_console.tracker import Clock

WORKFLOW = "rotisserie-label-claim.yml"
ARTIFACT = "rotisserie-label-claim-{run_id}"
PARKED = "factory:parked"
CLAIMED = "factory:claimed"
SANE = ("factory", "factory:review", "factory:unowned")
OWNER_CLAIM = re.compile(r"^factory:(?:[1-9][0-9]*|local)$")
AGENT_CLAIM = re.compile(r"^agent:[a-z0-9]")
RELEASE_TEXT = (
    "An owner reopened #{pr} and asked the factory to keep it. The park ends here and"
    " only worker runs after this point count toward a new one."
)


class Refused(RuntimeError):
    """The pull request does not need reopening, or another owner holds it."""


class Failed(RuntimeError):
    """A reopen step failed; the message names the step and the reason."""


@dataclass(frozen=True)
class Plan:
    pr: int
    title: str
    head: str
    state: str
    parked: bool
    claim: str
    labels: tuple[str, ...]
    desired: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Reopened:
    pr: int
    head: str
    ref: str
    park_released: bool
    labels_before: tuple[str, ...]
    labels_after: tuple[str, ...]
    release_url: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def active_claim(labels: set[str], *, state: str) -> str:
    """Why this item is claimed, or "" when no live claim owns it.

    ``factory:claimed`` is an explicit request in its own right. Worker owner
    and ``agent:`` labels only hold an *open* pull request; on a closed one they
    are stale labels from the failed attempt and the reopen removes them.
    """
    if CLAIMED in labels:
        return CLAIMED
    if state == "open":
        owner = sorted(label for label in labels if OWNER_CLAIM.fullmatch(label))
        if owner:
            return f"worker claim {owner[0]}"
        agent = sorted(label for label in labels if AGENT_CLAIM.fullmatch(label))
        if agent:
            return f"outside agent {agent[0]}"
    return ""


def desired_labels(labels: set[str]) -> tuple[str, ...]:
    """The reopened PR's labels: the sane factory set plus unrelated labels."""
    stale = {
        label
        for label in labels
        if (label.startswith("factory:") and label not in SANE) or label.startswith("agent:")
    }
    return tuple(sorted((labels - stale) | set(SANE)))


class Park(Enum):
    """One answer to "is this item parked, and for which head?"."""

    THIS_HEAD = "parked-for-this-head"
    OTHER_HEAD = "parked-for-another-head"
    NOT_PARKED = "not-parked"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParkState:
    verdict: Park
    reason: str

    @property
    def parked(self) -> bool:
        """Whether the park holds this head; a park at another head does not."""
        return self.verdict is Park.THIS_HEAD


def _store_park(github: GitHub, number: int) -> Any:
    """The store's park record, type-checked: a coerced or defaulted answer is unknown."""
    turso = runtime.module("factory_turso_loops")
    record = turso.park_record(github.repo, number)
    if not isinstance(record, turso.ParkRecord):
        raise TypeError(f"the factory store returned {record!r} instead of a park record")
    return record


def park_state(github: GitHub, raw: Obj, labels: set[str], *, now: datetime) -> ParkState:
    """Is this PR parked, and for which head? The one answer plan and reopen trust.

    Both park sources are checked against the current head. A ``factory:parked``
    label carries no head, so on its own it is never proof that the park is for
    this head: it is parked-or-unknown unless the store explicitly records the
    park released. An unreadable head, store or comment history is ``UNKNOWN``,
    never "not parked"; the reopen command refuses on unknown.
    """
    number = integer(raw, "number") or 0
    head = string(obj(raw.get("head")), "sha")
    if not number:
        return ParkState(Park.UNKNOWN, "the pull request number is unreadable")
    if not head:
        return ParkState(
            Park.UNKNOWN, f"PR #{number}: its head is unreadable, so its park is unknown"
        )
    try:
        record = _store_park(github, number)
    except Exception as exc:  # noqa: BLE001 - any store failure is unknown, never no park
        return ParkState(
            Park.UNKNOWN, f"PR #{number}: the factory store park could not be read: {exc}"
        )
    heads = frozenset(record.heads)
    labelled = PARKED in labels
    if head in heads:
        return ParkState(Park.THIS_HEAD, f"parked at {head[:12]}")
    if heads:
        where = ", ".join(sorted(item[:12] for item in heads))
        return ParkState(Park.OTHER_HEAD, f"parked at another head ({where}), not {head[:12]}")
    if labelled and not record.explicit_no_park:
        return ParkState(
            Park.UNKNOWN,
            f"PR #{number} carries {PARKED}, which records no head, and the store has no "
            "explicit record that the park ended; absence of head information is not permission "
            "to reopen",
        )
    try:
        hold = loops.park_at(github, pull=raw, now=now)
    except loops.IncompleteHistory as exc:
        return ParkState(
            Park.UNKNOWN,
            f"PR #{number}: the park comment history could not be read completely, so its "
            f"park state is unknown. {exc}",
        )
    if hold is not None:
        return ParkState(Park.THIS_HEAD, f"parked at {head[:12]} by a trusted park comment")
    if labelled:
        return ParkState(Park.NOT_PARKED, f"{PARKED} is stale: the store records the park released")
    return ParkState(Park.NOT_PARKED, "no park is recorded")


def plan(github: GitHub, number: int, *, now: datetime) -> Plan:
    raw = obj(github.repo_api(f"pulls/{number}"))
    if not raw:
        raise Refused(f"PR #{number} was not found.")
    if raw.get("merged_at"):
        raise Refused(f"PR #{number} is merged; a merged pull request cannot be reopened.")
    state = string(raw, "state").lower()
    head = string(obj(raw.get("head")), "sha")
    labels = label_names(raw)
    claim = active_claim(labels, state=state)
    if claim:
        raise Refused(
            f"PR #{number} is held by {claim}; finish or revoke that claim before reopening it."
        )
    if not store_reachable():
        raise Failed(
            f"PR #{number}: the factory store is not available on this machine, so its park "
            "cannot be verified or released, and it was NOT reopened. Nothing was changed: "
            "use --via github where the trusted workflow has the store."
        )
    park = park_state(github, raw, labels, now=now)
    if park.verdict is Park.UNKNOWN:
        raise Failed(f"PR #{number}: {park.reason}. Nothing was changed.")
    if park.verdict is Park.OTHER_HEAD and PARKED in labels:
        raise Failed(
            f"PR #{number}: {park.reason}; the {PARKED} label cannot be validated against this "
            "head. Nothing was changed."
        )
    if state == "open" and not park.parked:
        raise Refused(f"PR #{number} is already open and not parked; there is nothing to reopen.")
    return Plan(
        pr=number,
        title=string(raw, "title"),
        head=head,
        state=state,
        parked=park.parked,
        claim=claim,
        labels=tuple(sorted(labels)),
        desired=desired_labels(labels),
    )


def _replace_labels(github: GitHub, number: int, labels: tuple[str, ...]) -> None:
    """Set the full intended label set in one atomic request.

    PUT replaces every label at once, so stale stages and claim labels are
    removed in the same step that adds the sane set: there is no intermediate
    state where an old claim and its replacement both exist.
    """
    try:
        github.replace_labels(number, labels)
    except GitHubError as exc:
        raise Failed(
            f"PR #{number}: its park was released, but the atomic label replacement failed "
            f"({exc}). The pull request is still closed; re-run `baste reopen pr:{number}` to "
            "finish."
        ) from exc


def store_reachable() -> bool:
    """Whether this machine is configured to write the factory store."""
    return store_configured()


def via_github(
    github: GitHub,
    clock: Clock,
    numbers: list[int],
    *,
    started: dict[str, object] | None = None,
) -> dict[str, object]:
    """Run the trusted reopen in the adopter's label workflow, which has the store."""
    targets = " ".join(f"pr:{number}" for number in numbers)
    result = bridge.run(
        github,
        clock,
        WORKFLOW,
        {"mode": "reopen", "targets": targets},
        artifact=ARTIFACT,
        timeout=bridge.CLAIM_TIMEOUT,
        started=started,
    )
    return {**result.data, "bridge": result.summary()}


def reopen(github: GitHub, number: int, *, now: datetime) -> Reopened:
    """Undo a factory closure in a safe order: release the park, fix the labels, reopen last."""
    current = plan(github, number, now=now)  # re-check after the operator's preview
    rules = runtime.module("factory_self_heal_rules")
    ref = f"reopen-{int(now.timestamp())}"
    release = loops.release_park(github, number, current.head, ref)
    if release.failed:
        raise Failed(
            f"PR #{number}: its park was not released, so it was NOT reopened. "
            f"{release.problem}. Nothing was changed: fix the store access and retry, or use "
            "--via github where the trusted workflow has the store."
        )
    comment: Obj = {}
    if release.released or current.parked:
        body = rules.comment_body(
            kind=rules.LOOP_RELEASED,
            pr=number,
            head=current.head or "none",
            ref=ref,
            text=RELEASE_TEXT.format(pr=number),
        )
        try:
            comment = obj(
                github.repo_api(f"issues/{number}/comments", method="POST", fields={"body": body})
            )
        except GitHubError as exc:
            raise Failed(
                f"PR #{number}: its park was released, but recording the trusted release comment "
                f"failed ({exc}). The pull request is still closed; re-run to finish."
            ) from exc
    _replace_labels(github, number, current.desired)
    try:
        github.gh("pr", "reopen", str(number), "--repo", github.repo)
    except GitHubError as exc:
        raise Failed(
            f"PR #{number}: its park was released and its labels replaced, but reopening failed "
            f"({exc}). Re-run `baste reopen pr:{number}` to finish."
        ) from exc
    return Reopened(
        pr=number,
        head=current.head,
        ref=ref,
        park_released=release.released,
        labels_before=current.labels,
        labels_after=current.desired,
        release_url=string(comment, "html_url"),
    )
