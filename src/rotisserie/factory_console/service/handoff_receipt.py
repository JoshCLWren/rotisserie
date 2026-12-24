"""Accept and publication receipts for the existing factory handoff (issue #735).

A pull request link proves publication, never ownership, passing CI or evidence.
An **accept** receipt records the target, worker identity, claim mode
(``controller`` or ``manual-label``) and observed head before work starts. A
**publication** receipt rereads the pull request and validates its current head,
standalone issue linkage, stage/provenance labels and commit provenance against
the declared model identity. It reports only: the factory drain keeps merge
authority, and pending checks leave a pull request ``published``, never
``verified``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

MODE_CONTROLLER = "controller"
MODE_MANUAL_LABEL = "manual-label"

STORE_KNOWN = "known"
STORE_UNKNOWN = "unknown"

# Receipt states, weakest first. A handoff never regresses a stronger proof.
REJECTED = "rejected"
ACCEPTED = "accepted"
WAITING = "waiting-for-evidence"
PUBLISHED = "published"
VERIFIED = "verified"
_RANK = {REJECTED: 0, ACCEPTED: 1, WAITING: 2, PUBLISHED: 3, VERIFIED: 4}

CLAIM_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
AGENT_LABEL = re.compile(r"agent:(?P<worker>[a-z0-9][a-z0-9._-]{0,38})\Z")
VIA_LABEL = re.compile(r"via:(?P<route>[^/]+)/(?P<model>.+)\Z")
STAGE_LABELS = frozenset(
    {
        "factory:building",
        "factory:review",
        "factory:changes-requested",
        "factory:ci",
        "factory:ready",
        "factory:blocked",
    }
)
# Anchor each keyword at the start of its own line: a linkage inside prose is
# not a linkage GitHub's closing rules or the factory's policy may rely on
# (#7564: "Part of #7532" embedded in a sentence fixed to a standalone line).
_FULL_LINK = re.compile(
    r"(?i)^(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/"
    r"|(?P<repo>[\w.-]+/[\w.-]+)?#)(?P<n>\d+)\.?$"
)
_PARTIAL_LINK = re.compile(
    r"(?i)^part\s+of\s+"
    r"(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/"
    r"|(?P<repo>[\w.-]+/[\w.-]+)?#)(?P<n>\d+)\.?$"
)
_ANY_LINK = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part\s+of)\s*:?\s+"
    r"(?:https://github\.com/[\w.-]+/[\w.-]+/issues/\d+|[\w.-]*#\d+)"
)


@dataclass(frozen=True)
class Receipt:
    """One exact handoff answer: state, blockers, next owner and observed head."""

    target: str
    worker: str
    mode: str
    state: str
    head: str = ""
    claim_id: str = ""
    client: str = ""
    expires_at: str = ""
    store_status: str = STORE_UNKNOWN
    blockers: tuple[str, ...] = ()
    next_owner: str = ""
    checks: str = "unknown"
    linkage: str = ""
    provenance: str = "unknown"
    observed_labels: tuple[str, ...] = ()
    duplicate_writes: int = 0
    notes: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return self.state == VERIFIED

    def key(self) -> tuple[object, ...]:
        """Identity of one transition; an identical handoff repeats this key."""
        return (self.target, self.mode, self.state, self.head, self.blockers)

    def as_dict(self) -> dict[str, object]:
        data = asdict(self)
        for name in ("blockers", "notes", "observed_labels"):
            data[name] = list(data[name])
        data["verified"] = self.verified
        return data


def transition(previous: Receipt | None, wanted: Receipt) -> tuple[Receipt, bool]:
    """Return ``(receipt, write_needed)`` for one handoff transition.

    The guard is the proof of idempotency: a repeated identical transition has
    the same key and writes nothing. A weaker state never overwrites a stronger
    recorded proof, so a late event cannot un-verify or re-publish a handoff.
    """
    if previous is not None and previous.key() == wanted.key():
        return replace(previous, duplicate_writes=previous.duplicate_writes), False
    if (
        previous is not None
        and _RANK[wanted.state] < _RANK[previous.state]
        and previous.state != REJECTED
    ):
        return replace(previous, blockers=wanted.blockers), False
    return wanted, True


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except AttributeError, ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def accept_controller(
    *,
    target: str,
    actor: str,
    client: str,
    claim_id: str,
    expires_at: str,
    head: str = "",
    requested_client: str = "",
    requested_claim_id: str = "",
    now: datetime | None = None,
) -> Receipt:
    """Prove the accepted controller claim before recording it as ownership.

    The claim ID, requesting client and expiry all have to match what this
    handoff asked for. A mismatch is a rejection receipt: the caller must not
    write an accept record or start work.
    """
    now = now or datetime.now(UTC)
    blockers: list[str] = []
    if not CLAIM_ID.fullmatch(claim_id or ""):
        blockers.append(f"accepted claim ID is not a claim UUID: {claim_id or 'missing'}")
    if requested_claim_id and claim_id != requested_claim_id:
        blockers.append(f"claim ID mismatch: requested {requested_claim_id}, accepted {claim_id}")
    if requested_client and client != requested_client:
        blockers.append(f"client mismatch: requested {requested_client}, accepted {client}")
    if not client:
        blockers.append("requesting client is missing from the accepted claim")
    expiry = _parse_time(expires_at)
    if expiry is None:
        blockers.append(f"claim expiry is missing or unreadable: {expires_at or 'missing'}")
    elif expiry <= now:
        blockers.append(f"claim expired at {expires_at} (now {now.isoformat()})")
    if target.startswith("pr:") and not head:
        blockers.append("observed head SHA is missing for the claimed pull request")
    if blockers:
        return Receipt(
            target=target,
            worker=actor,
            mode=MODE_CONTROLLER,
            state=REJECTED,
            head=head,
            claim_id=claim_id,
            client=client,
            expires_at=expires_at,
            store_status=STORE_KNOWN,
            blockers=tuple(blockers),
            next_owner=f"{actor} must reserve the target again",
        )
    return Receipt(
        target=target,
        worker=actor,
        mode=MODE_CONTROLLER,
        state=ACCEPTED,
        head=head,
        claim_id=claim_id,
        client=client,
        expires_at=expires_at,
        store_status=STORE_KNOWN,
        next_owner=f"{actor} holds the work until handoff or release",
        notes=("claim is not merge authorization",),
    )


def accept_manual(
    *,
    target: str,
    worker: str,
    labels: Iterable[str],
    head: str = "",
    store_holder: Mapping[str, object] | None = None,
    store_error: str = "",
    now: datetime | None = None,
) -> Receipt:
    """Record a manual-label accept after rereading the owner state.

    A bare GitHub login is never a worker identity: the item must carry exactly
    one ``agent:<worker>`` label that names this worker. When the store cannot
    be read the receipt says ``unknown`` explicitly; it never infers "free".
    """
    del now  # the observed state is the caller's fresh read; no clock in the key
    names = frozenset(str(name) for name in labels)
    agents = sorted(name for name in names if name.startswith("agent:"))
    expected = f"agent:{worker}"
    store_status = STORE_UNKNOWN if store_error else STORE_KNOWN
    blockers: list[str] = []
    notes: list[str] = []
    if len(agents) > 1:
        blockers.append(
            "competing ownership: " + ", ".join(agents) + "; exactly one agent may hold"
        )
    elif not agents:
        blockers.append(
            f"manual claim needs a unique {expected} label; a shared GitHub login is not ownership"
        )
    elif agents[0] != expected:
        blockers.append(f"competing ownership: {agents[0]} holds this item, not {expected}")
    if store_error:
        notes.append(
            f"store status unknown ({store_error}): ownership is not inferred free; "
            "the manual hold and existing lease stand"
        )
    if store_holder:
        holder = str(store_holder.get("actor") or "")
        holder_client = str(store_holder.get("client") or "")
        if holder and holder != worker:
            blockers.append(
                f"store lease held by @{holder} (client {holder_client or '?'}, "
                f"claim {store_holder.get('claim_id') or '?'}, "
                f"expires {store_holder.get('expires_at') or '?'})"
            )
        elif holder and holder_client and holder_client != "label":
            blockers.append(
                f"store lease for @{holder} is client {holder_client}, not the manual label claim"
            )
    if target.startswith("pr:") and not head:
        blockers.append("observed head SHA is missing for the held pull request")
    if blockers:
        return Receipt(
            target=target,
            worker=worker,
            mode=MODE_MANUAL_LABEL,
            state=REJECTED,
            head=head,
            client="label",
            store_status=store_status,
            blockers=tuple(blockers),
            next_owner=f"{worker} must resolve the conflict before editing",
            observed_labels=tuple(sorted(names)),
            notes=tuple(notes),
        )
    return Receipt(
        target=target,
        worker=worker,
        mode=MODE_MANUAL_LABEL,
        state=ACCEPTED,
        head=head,
        client="label",
        store_status=store_status,
        next_owner=f"{worker} holds the manual label until it is removed",
        observed_labels=tuple(sorted(names)),
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class Link:
    """One standalone linkage line: full closure or partial scope."""

    kind: str  # full | partial
    number: int
    line: str


def _standalone(line: str) -> str:
    return line.strip().lstrip("-*> ").strip()


def links(body: str) -> tuple[list[Link], list[str]]:
    """Standalone linkages, plus the embedded ones that do not count."""
    found: list[Link] = []
    embedded: list[str] = []
    for raw in body.splitlines():
        line = _standalone(raw)
        if not line:
            continue
        match = _FULL_LINK.match(line)
        if match:
            found.append(Link("full", int(match.group("n")), line))
            continue
        match = _PARTIAL_LINK.match(line)
        if match:
            found.append(Link("partial", int(match.group("n")), line))
            continue
        if _ANY_LINK.search(line):
            embedded.append(line)
    return found, embedded


def linkage(body: str, issue: int | None) -> tuple[str, tuple[str, ...]]:
    """Classify standalone linkage for ``issue`` and name every missing piece.

    ``full`` means a standalone closing keyword for the issue, ``partial`` a
    standalone ``Part of #N``, ``none`` no standalone linkage at all. Prose
    embedded linkage is always a blocker, even when GitHub would close it.
    """
    found, embedded = links(body)
    blockers: list[str] = []
    for line in embedded:
        blockers.append(
            f"prose-embedded issue linkage is not standalone: {line!r}; "
            "put 'Closes #N' or 'Part of #N' on its own line"
        )
    if issue is None:
        return ("", tuple(blockers))
    matching = [link for link in found if link.number == issue]
    if any(link.kind == "full" for link in matching):
        return ("full", tuple(blockers))
    if any(link.kind == "partial" for link in matching):
        return ("partial", tuple(blockers))
    others = ", ".join(sorted({f"{link.kind} #{link.number}" for link in found})) or "none"
    blockers.append(
        f"missing standalone linkage for #{issue}: expected 'Closes #{issue}' "
        f"or 'Part of #{issue}' (found {others})"
    )
    return ("none", tuple(blockers))


def normalize_model(value: str) -> str:
    """Compare a declared lane model with a commit trailer without inventing ids."""
    last = value.strip().rsplit("/", 1)[-1].lower().removesuffix(":free")
    return re.sub(r"[\s_]+", "-", last)


def validate_publication(
    *,
    target: str,
    worker: str,
    expected_head: str,
    actual_head: str,
    body: str,
    issue: int | None = None,
    labels: Iterable[str] = (),
    commit_models: Iterable[str] = (),
    declared_model: str = "",
    author_lane: str = "",
    checks: str = "unknown",
    gates_complete: bool = False,
    partial_authorized: bool = False,
    previous: Receipt | None = None,
) -> Receipt:
    """Reread facts into one publication receipt; never a merge decision.

    ``checks`` is ``passed``, ``review-ready`` (green picked checks only, so
    never verified), ``failed``, ``waiting`` or ``unknown``. Pending
    checks leave the pull request published and waiting for evidence. The
    ``verified`` state needs no blocker, passed checks, complete evidence and
    ``gates_complete``; the factory drain remains the merge authority.
    """
    names = frozenset(str(name) for name in labels)
    models = tuple(str(model) for model in commit_models)
    blockers: list[str] = []
    notes: list[str] = []

    if not actual_head:
        blockers.append("publication has no current head SHA")
    elif expected_head and actual_head != expected_head:
        blockers.append(f"head moved: expected {expected_head}, actual {actual_head}")

    kind, linkage_blockers = linkage(body, issue)
    blockers.extend(linkage_blockers)
    if issue is not None and kind == "partial" and not partial_authorized:
        blockers.append(
            f"partial linkage: 'Part of #{issue}' does not close the claimed issue; "
            f"use 'Closes #{issue}' or split the issue"
        )

    stages = sorted(names & STAGE_LABELS)
    if len(stages) > 1:
        blockers.append("conflicting stage labels: " + ", ".join(stages))
    elif not stages:
        blockers.append(
            "missing factory stage label (one of " + ", ".join(sorted(STAGE_LABELS)) + ")"
        )
    vias = sorted(name for name in names if name.startswith("via:"))
    if len(vias) > 1:
        blockers.append("conflicting via: provenance labels: " + ", ".join(vias))
    lane_model = ""
    if vias:
        match = VIA_LABEL.fullmatch(vias[0])
        if match is None:
            blockers.append(f"malformed via: provenance label: {vias[0]}")
        else:
            lane_model = match.group("model")
            if author_lane and vias[0] != author_lane:
                blockers.append(f"via: label {vias[0]} does not name the author lane {author_lane}")
    elif author_lane:
        blockers.append(f"missing via: provenance label for the author lane {author_lane}")

    declared = declared_model or lane_model
    provenance = "unknown"
    if not models:
        blockers.append("no delivered commit carries a 'Model:' trailer")
        provenance = "missing"
    elif declared:
        wanted_model = normalize_model(declared)
        mismatched = [model for model in models if normalize_model(model) != wanted_model]
        if mismatched:
            provenance = "mismatch"
            blockers.append(
                "commit provenance does not match the declared model "
                f"{declared}: " + ", ".join(sorted(set(mismatched)))
            )
        else:
            provenance = "match"
    else:
        notes.append(
            "declared model identity is unknown; commit trailers recorded but not compared"
        )

    if checks == "failed":
        blockers.append(f"required CI failed at head {actual_head or '?'}")
    elif checks not in ("passed", "review-ready", "waiting", "unknown"):
        blockers.append(f"required CI state is not readable: {checks}")

    if blockers:
        state = PUBLISHED if actual_head else WAITING
    elif checks == "passed" and gates_complete:
        state = VERIFIED
    else:
        state = PUBLISHED if actual_head else WAITING

    if any(line.startswith("head moved") for line in blockers):
        next_owner = f"{worker} must hand off the new head"
    elif any("CI failed" in line for line in blockers):
        next_owner = f"{worker} for ci-repair"
    elif blockers:
        next_owner = f"{worker} must fix the named blocker"
    elif checks in ("waiting", "unknown"):
        next_owner = "factory CI"
    elif state == VERIFIED:
        next_owner = "factory drain (merge authority)"
    else:
        next_owner = "factory review"

    wanted = Receipt(
        target=target,
        worker=worker,
        mode=MODE_CONTROLLER,
        state=state,
        head=actual_head,
        blockers=tuple(blockers),
        next_owner=next_owner,
        checks=checks,
        linkage=kind,
        provenance=provenance,
        observed_labels=tuple(sorted(names)),
        notes=tuple(notes),
    )
    final, _ = transition(previous, wanted)
    return final


def receipt_lines(receipt: Receipt) -> list[str]:
    """Small markdown block for a status comment or handoff packet."""
    lines = [
        f"Ownership: {receipt.mode} by {receipt.worker}"
        + (f", claim `{receipt.claim_id}`" if receipt.claim_id else "")
        + (f", expires {receipt.expires_at}" if receipt.expires_at else ""),
        f"Observed head: `{receipt.head or 'none'}`",
        f"Store: {receipt.store_status}",
        f"State: {receipt.state}{' (not verified)' if receipt.state != VERIFIED else ''}",
    ]
    for blocker in receipt.blockers:
        lines.append(f"Blocker: {blocker}")
    for note in receipt.notes:
        lines.append(f"Note: {note}")
    if receipt.next_owner:
        lines.append(f"Next owner: {receipt.next_owner}")
    return lines
