"""``baste refresh``: merge main into an approved branch and regenerate its snapshot.

Every merge to main can conflict every approved branch that touches a shared
registration file or the generated API snapshot, so each one waits for a manual
update lane. This module is the decision half: given one pull request row, its
reviews and the result of a trial merge, it says whether the branch can be
refreshed cleanly, only needs the generated snapshot regenerated, or needs a
person. It reads nothing and runs nothing.

The rules are deliberately conservative:

- only an open, non-draft pull request with a GitHub APPROVED review at its
  current head is a candidate (a factory:ready label alone is not approval:
  it is not tied to a head SHA and can predate the current head);
- a numeric owner label (a worker holds it), a factory:local claim, or a
  blocked/parked label skips it;
- a branch already containing main (behind 0) is skipped;
- conflicts confined to configured snapshot paths are ``CONFLICT-SNAPSHOT-ONLY``
  (regenerate, never hand-merge); any other conflicted file is
  ``CONFLICT-OTHER`` and stays a human lane.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace

REFRESHABLE_CLEAN = "REFRESHABLE-CLEAN"
CONFLICT_SNAPSHOT_ONLY = "CONFLICT-SNAPSHOT-ONLY"
CONFLICT_OTHER = "CONFLICT-OTHER"
SKIP = "SKIP"

ACTIONABLE = frozenset((REFRESHABLE_CLEAN, CONFLICT_SNAPSHOT_ONLY))

OWNER_LABEL = re.compile(r"factory:\d+")
BLOCKING_LABELS = frozenset(("factory:blocked", "factory:parked"))
LOCAL_CLAIM = "factory:local"
READY = "factory:ready"
APPROVED = "APPROVED"


@dataclass(frozen=True)
class Pull:
    """One open pull request, as the console's shared PR listing reports it."""

    number: int
    title: str
    head: str
    branch: str
    labels: tuple[str, ...] = ()
    draft: bool = False
    fork: bool = False
    approved: bool = False
    base: str = ""
    ready: bool = False

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> Pull | None:
        number = row.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return None
        raw: object = row.get("labels")
        entries: list[object] = raw if isinstance(raw, list) else []
        head = row.get("headRefOid")
        labels = tuple(
            sorted(
                str(label.get("name") if isinstance(label, Mapping) else label)
                for label in entries
                if label
            )
        )
        return cls(
            number=number,
            title=str(row.get("title") or ""),
            head=str(head or ""),
            branch=str(row.get("headRefName") or ""),
            labels=labels,
            draft=row.get("isDraft") is True,
            fork=row.get("isCrossRepository") is True,
            approved=str(row.get("reviewDecision") or "") == APPROVED,
            base=str(row.get("baseRefName") or ""),
            ready=READY in labels,
        )


@dataclass(frozen=True)
class Review:
    """One pull request review; the API lists them oldest first."""

    state: str
    commit: str
    author: str


@dataclass(frozen=True)
class Plan:
    """What ``refresh`` would do with one pull request, and why."""

    pr: int
    title: str
    head: str
    branch: str
    behind: int | None = None
    verdict: str = SKIP
    reason: str = ""
    conflicts: tuple[str, ...] = ()
    snapshot: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        return self.verdict in ACTIONABLE

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def holds(pull: Pull) -> str:
    """The skip reason that does not depend on approval, or ""."""
    if pull.draft:
        return "draft"
    if any(OWNER_LABEL.fullmatch(label) for label in pull.labels):
        return "numeric-owner"
    if BLOCKING_LABELS.intersection(pull.labels):
        return "blocked"
    if LOCAL_CLAIM in pull.labels:
        return "claimed"
    if pull.fork:
        return "fork"
    if not pull.head or not pull.branch:
        return "unknown-head"
    return ""


def precheck(pull: Pull) -> str:
    """The cheap skip reason for one pull request, or "" when it is a candidate."""
    reason = holds(pull)
    if reason:
        return reason
    return "" if pull.approved else "not-approved"


def parse_reviews(rows: Iterable[Mapping[str, object]]) -> tuple[Review, ...]:
    """Reviews from REST rows, keeping the order GitHub returned them in."""
    found: list[Review] = []
    for row in rows:
        state = str(row.get("state") or "")
        user = row.get("user")
        author = str(user.get("login") or "") if isinstance(user, Mapping) else ""
        found.append(Review(state=state, commit=str(row.get("commit_id") or ""), author=author))
    return tuple(found)


def approved_at_head(reviews: Sequence[Review], head: str) -> bool:
    """Whether the latest review from some author approves exactly ``head``.

    A later changes-requested review from anyone blocks it, and an approval of
    an older commit does not count: a sync changes the head and needs a new one.
    """
    if not head:
        return False
    latest: dict[str, Review] = {}
    for review in reviews:
        if review.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[review.author or f"?{len(latest)}"] = review
    if any(review.state == "CHANGES_REQUESTED" for review in latest.values()):
        return False
    return any(review.state == APPROVED and review.commit == head for review in latest.values())


def parse_merge_tree(output: str) -> tuple[str, ...]:
    """Conflicted paths from ``git merge-tree --write-tree --name-only``.

    The first line is the written tree, then one path per line until a blank
    line, then informational messages. A stage listing (no --name-only) is also
    understood, as is the older "Merge conflict in PATH" message form.
    """
    lines = output.splitlines()
    if not lines:
        return ()
    found: list[str] = []
    for line in lines[1:]:
        if not line.strip():
            break
        path = line.split("\t", 1)[1] if "\t" in line else line
        found.append(path.strip())
    if not found:
        for match in re.finditer(r"(?m)^CONFLICT \([^)]*\): Merge conflict in (.+?)\s*$", output):
            found.append(match.group(1))
    return tuple(dict.fromkeys(found))


def snapshot_match(path: str, snapshot_paths: Sequence[str]) -> bool:
    """Whether ``path`` is a configured snapshot path (a trailing / is a prefix)."""
    for snapshot in snapshot_paths:
        if snapshot.endswith("/"):
            if path.startswith(snapshot):
                return True
        elif path == snapshot:
            return True
    return False


def classify(conflicts: Sequence[str], snapshot_paths: Sequence[str]) -> str:
    """The merge verdict for one set of conflicted paths."""
    if not conflicts:
        return REFRESHABLE_CLEAN
    if all(snapshot_match(path, snapshot_paths) for path in conflicts):
        return CONFLICT_SNAPSHOT_ONLY
    return CONFLICT_OTHER


def plan(
    pull: Pull,
    *,
    behind: int | None,
    conflicts: Sequence[str] | None,
    snapshot_paths: Sequence[str] = (),
    reason: str = "",
) -> Plan:
    """One pull request's plan from an already-made trial merge.

    ``behind`` is None when it could not be read and ``conflicts`` is None when
    no trial merge was possible; both degrade to a skip with a reason.
    """
    template = Plan(pr=pull.number, title=pull.title, head=pull.head, branch=pull.branch)
    skipped = precheck(pull)
    if skipped:
        return replace(template, verdict=f"{SKIP}-{skipped}", reason=reason or skipped)
    if behind is None:
        return replace(
            template, verdict=f"{SKIP}-unknown", reason=reason or "behind count unreadable"
        )
    if behind == 0:
        return replace(
            template,
            behind=0,
            verdict=f"{SKIP}-behind-0",
            reason=reason or "already contains main",
        )
    if conflicts is None:
        return replace(
            template,
            behind=behind,
            verdict=f"{SKIP}-unknown",
            reason=reason or "trial merge failed",
        )
    verdict = classify(conflicts, snapshot_paths)
    snapshot = (
        tuple(path for path in conflicts if snapshot_match(path, snapshot_paths))
        if verdict == CONFLICT_SNAPSHOT_ONLY
        else ()
    )
    return replace(
        template,
        behind=behind,
        verdict=verdict,
        reason=reason or _verdict_reason(verdict),
        conflicts=tuple(conflicts),
        snapshot=snapshot,
    )


def _verdict_reason(verdict: str) -> str:
    if verdict == REFRESHABLE_CLEAN:
        return "merges cleanly; push the merge"
    if verdict == CONFLICT_SNAPSHOT_ONLY:
        return "only the generated snapshot conflicts; regenerate it"
    return "conflicts outside the snapshot; a person resolves this"


def counts(plans: Iterable[Plan]) -> dict[str, int]:
    """How many plans fall in each verdict."""
    found: dict[str, int] = {}
    for item in plans:
        found[item.verdict] = found.get(item.verdict, 0) + 1
    return dict(sorted(found.items()))
