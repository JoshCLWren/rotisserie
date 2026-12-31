"""Verified predecessor contributor evidence for already re-aged pull requests.

Only a factory re-age branch can trigger predecessor reads. A PR body's link
is not evidence. The original feature branch remains on GitHub: verify the
closed, unmerged predecessor's head against the encoded prefix, the same
repository, and its independently trusted reciprocal closure receipt before
using its complete commit history. Reads cannot grant approval.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import factory_review_policy as policy
from factory_approval_policy import _reviewer_pair, commit_trailer_models, pr_level_review_state
from factory_outside_verdict import lines, owner_authored, verdict_of
from factory_strict_pagination import Fetch, IncompleteHistory, strict_paged_records, strict_pr_commits

BRANCH = re.compile(r"factory/re-age-([1-9][0-9]*)-([0-9a-f]{12})")
HEAD = re.compile(r"[0-9a-f]{40}")
MARKER = re.compile(r"<!-- rotisserie-re-age-v1:to-([1-9][0-9]*) -->")
MAX_ANCESTORS = 5


def _repo(side: object) -> str:
    if not isinstance(side, Mapping):
        return ""
    repo = side.get("repo")
    return str(repo.get("full_name") or "") if isinstance(repo, Mapping) else ""


def _trusted_close(row: Mapping[str, Any], owner: str) -> int | None:
    stamp = _stamp(row.get("created_at"))
    if not stamp or row.get("updated_at") != stamp or policy.performed_via_untrusted_app(row):
        return None
    if not (owner_authored(row, owner) or policy.controller_comment_bodies([row])):
        return None
    first = str(row.get("body") or "").partition("\n")[0]
    found = MARKER.fullmatch(first)
    return int(found[1]) if found else None


def _current_pull(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], expected_head: str | None
) -> Mapping[str, Any]:
    """Normalize only recognized re-age GraphQL inventory; prove the same REST target."""
    flat = str(pull.get("headRefName") or "")
    nested = pull.get("head")
    ref = str(nested.get("ref") or "") if isinstance(nested, Mapping) else ""
    if not (flat.startswith("factory/re-age-") or ref.startswith("factory/re-age-")):
        return pull
    if flat and ref and flat != ref:
        raise IncompleteHistory(f"ambiguous re-age branch on PR #{pr}")
    if flat.startswith("factory/re-age-"):
        sha = str(pull.get("headRefOid") or "")
        if not HEAD.fullmatch(sha) or (expected_head is not None and sha != expected_head):
            raise IncompleteHistory(f"re-age PR #{pr} has an unverified current head")
        try:
            current = fetch(f"pulls/{pr}")
        except Exception as exc:  # noqa: BLE001 - incomplete authority holds closed
            raise IncompleteHistory(f"cannot read re-age PR #{pr}") from exc
        if not isinstance(current, Mapping):
            raise IncompleteHistory(f"cannot read re-age PR #{pr}")
        nested = current.get("head")
        if (
            not isinstance(nested, Mapping) or nested.get("ref") != flat
            or nested.get("sha") != sha or current.get("state") != "open"
        ):
            raise IncompleteHistory(f"re-age PR #{pr} moved during provenance read")
        pull = current
    if (
        pull.get("number") != pr or not isinstance(nested, Mapping)
        or not HEAD.fullmatch(str(nested.get("sha") or ""))
        or (expected_head is not None and nested.get("sha") != expected_head)
    ):
        raise IncompleteHistory(f"invalid re-age target or current head on PR #{pr}")
    return pull


@dataclass(frozen=True)
class HistoricalEvidence:
    """Keep explicit commit model strings distinct from controller record tokens."""

    trailers: tuple[str, ...]
    records: tuple[str, ...]

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(sorted({*self.trailers, *self.records}))

    def __bool__(self) -> bool:
        return bool(self.trailers or self.records)


def predecessor_models(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], *, expected_head: str | None = None
) -> tuple[str, ...]:
    """Selection-time model exclusions; canonical decisions retain typed evidence."""
    return predecessor_evidence(fetch, pr, pull, expected_head=expected_head).models


def predecessor_evidence(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], *, expected_head: str | None = None
) -> HistoricalEvidence:
    """Known model pairs on a verified bounded re-age lineage.

    Missing/mismatching evidence on a re-age branch is incomplete history,
    not unknown contributor identity. Ordinary PRs have zero additional reads.
    """
    trailers: set[str] = set()
    records: set[str] = set()
    seen = {pr}
    current = _current_pull(fetch, pr, pull, expected_head)
    for depth in range(MAX_ANCESTORS + 1):
        side = current.get("head")
        branch = str(side.get("ref") or "") if isinstance(side, Mapping) else ""
        if not branch.startswith("factory/re-age-"):
            return HistoricalEvidence(tuple(sorted(trailers)), tuple(sorted(records)))
        match = BRANCH.fullmatch(branch)
        repo = _repo(side)
        if not match or not repo or repo.lower() != _repo(current.get("base")).lower():
            raise IncompleteHistory(f"unproven re-age target for PR #{pr}")
        if depth == MAX_ANCESTORS:
            raise IncompleteHistory(f"re-age lineage exceeds {MAX_ANCESTORS} ancestors")
        old, prefix = int(match[1]), match[2]
        if old in seen or old >= pr:
            raise IncompleteHistory(f"invalid re-age ancestor #{old} for PR #{pr}")
        seen.add(old)
        try:
            previous = fetch(f"pulls/{old}")
        except Exception as exc:  # noqa: BLE001 - incomplete authority must hold closed
            raise IncompleteHistory(f"unreadable predecessor PR #{old}") from exc
        if not isinstance(previous, Mapping):
            raise IncompleteHistory(f"unreadable predecessor PR #{old}")
        previous_head = previous.get("head")
        sha = str(previous_head.get("sha") or "") if isinstance(previous_head, Mapping) else ""
        if (
            previous.get("number") != old or previous.get("state") != "closed"
            or previous.get("merged") is not False or not HEAD.fullmatch(sha)
            or not sha.startswith(prefix) or _repo(previous_head).lower() != repo.lower()
            or _repo(previous.get("base")).lower() != repo.lower()
        ):
            raise IncompleteHistory(f"predecessor PR #{old} cannot prove re-age lineage")
        comments = strict_paged_records(fetch, f"issues/{old}/comments")
        closes = {
            target for row in comments
            if (target := _trusted_close(row, repo.split("/", 1)[0])) is not None
        }
        if closes != {pr}:
            raise IncompleteHistory(f"predecessor PR #{old} has no unique trusted closure to #{pr}")
        for commit in strict_pr_commits(fetch, old, head=sha, pull=previous):
            trailers.update(commit_trailer_models(commit["commit"]["message"]))
        records.update(policy.known_author_models(policy.controller_comment_bodies(comments), pr=old))
        pr, current = old, previous
    raise AssertionError("bounded ancestor loop must return or fail")


def known_historical_pair(state: Mapping[str, Any], evidence: HistoricalEvidence) -> bool:
    """Compare the authoritative record encoding or exact raw provider/model pair."""
    model = state.get("model")
    provider = state.get("provider")
    if not isinstance(model, str) or not model:
        return False
    record_tokens = {token.casefold() for token in evidence.records}
    if state.get("source") == "controller_comment":
        # The v2 writer preserves the provider boundary with a plus. No suffix or
        # provider alias inference: compare tokens produced by the actual codec.
        recorded = {policy.model_record_token(a).casefold() for a in evidence.trailers}
        if model.casefold() in record_tokens | recorded:
            return True
        # Only a proved v1 reviewer receipt permits its legacy hyphen spelling.
        if state.get("legacy_model_record") is True:
            legacy = {policy.marker_model_token(a).casefold() for a in evidence.trailers}
            legacy.update(policy.marker_model_token(a.replace("+", "/")).casefold()
                          for a in evidence.records)
            return model.casefold() in legacy
        return False
    full = f"{provider}/{model}" if provider else model
    pair = _reviewer_pair(f"Model: {full}")
    if any(_reviewer_pair(f"Model: {author}") == pair for author in evidence.trailers):
        return True
    # Encode explicit native Model evidence using the writer codec; never parse
    # an opaque legacy marker token as an invented raw provider/model identifier.
    return policy.model_record_token(full).casefold() in record_tokens


def _stamp(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        return ""
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return ""
    return value


def _matches_source(row: Mapping[str, Any], owner: str, name: str, head: str, before: str) -> bool:
    if policy.performed_via_untrusted_app(row) or not owner_authored(row, owner):
        return False
    body = str(row.get("body") or "")
    model_lines = [line for line, fenced in lines(body) if not fenced and line.startswith("Model:")]
    if verdict_of(body) != "approve" or model_lines != [f"Model: {name}"]:
        return False
    if "submitted_at" in row:
        stamp = _stamp(row.get("submitted_at"))
        bound = row.get("state") == "COMMENTED" and row.get("commit_id") == head
    else:
        stamp = _stamp(row.get("created_at"))
        bound = row.get("updated_at") == stamp and any(
            re.search(rf"\b{head}\b", line) for line, fenced in lines(body) if not fenced
        )
    return bool(bound and stamp and before and stamp < before)


def _mirror_historical_state(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], state: dict[str, Any],
    authors: HistoricalEvidence, reviews: Sequence[Mapping[str, Any]], comments: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Bind a legacy generated native mirror only to an exact matching source receipt.

    A parenthetical worker label alone is not a model. Only a genuine outside
    owner source receipt on the same reviewed SHA, submitted earlier, names the
    exact provider/model. A mirror that names a historical author without a
    provable source is ambiguous; withhold approval rather than guess identity.
    """
    native = next((row for row in reviews if row.get("id") == state.get("review_id")), {})
    head = str(state.get("reviewed_sha") or "")
    body = str(native.get("body") or "")
    if not HEAD.fullmatch(head):
        return state
    mirror = re.fullmatch(
        rf"Independent factory review \(([^()\n]+)\) approved {head} "
        r"and the required checks pass\.\n\nVerdict: approve", body
    )
    if not mirror:
        return state
    names = [
        name for name in mirror[1].split(", ")
        if known_historical_pair(_reviewer_pair(f"Model: {name}"), authors)
    ]
    if not names:
        return state
    owner = _repo(pull.get("base")).split("/", 1)[0]
    before = _stamp(state.get("submitted_at"))
    if any(_matches_source(row, owner, name, head, before) for row in reviews for name in names):
        return {**state, "approved": False, "status": "not_independent"}
    rows = comments if comments is not None else strict_paged_records(fetch, f"issues/{pr}/comments")
    if any(_matches_source(row, owner, name, head, before) for row in rows for name in names):
        return {**state, "approved": False, "status": "not_independent"}
    return {**state, "approved": False, "status": "unproven_re_age_source"}


def formal_state(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], state: dict[str, Any] | None,
    reviews: Sequence[Mapping[str, Any]] = (), comments: Sequence[Mapping[str, Any]] | None = None,
    authors: HistoricalEvidence | None = None,
) -> dict[str, Any] | None:
    """A named historical author cannot grant native authority to its own re-age."""
    history = predecessor_evidence(fetch, pr, pull) if authors is None else authors
    if not history or not state or not state.get("approved"):
        return state
    if known_historical_pair(state, history):
        return {**state, "approved": False, "status": "not_independent"}
    if not state.get("model"):
        return _mirror_historical_state(fetch, pr, pull, state, history, reviews, comments)
    return state


def formal_state_allows(
    fetch: Fetch, pr: int, pull: Mapping[str, Any], repo: str,
    reviews: list[dict[str, Any]], comments: list[dict[str, Any]], authors: HistoricalEvidence,
) -> bool:
    """Use the same state guard for outside formal lane without rereading history."""
    state = pr_level_review_state(reviews, author_login=str((pull.get("user") or {}).get("login") or ""), repo=repo)
    found = formal_state(fetch, pr, pull, state, reviews, comments, authors)
    return bool(found and found.get("approved"))


def roster_candidates(
    candidates: list[Any], pulls: list[dict[str, Any]], fetch: Fetch
) -> list[Any]:
    """Add ancestry exclusions at roster admission; leave ordinary PR reads unchanged."""
    re_aged = {
        int(row["number"]): row for row in pulls
        if str(row.get("headRefName") or "").startswith("factory/re-age-")
    }
    selected = []
    for candidate in candidates:
        recorded = re_aged.get(candidate.number) if candidate.kind == "pr" and candidate.stage == "factory:review" else None
        if recorded is None:
            selected.append(candidate)
            continue
        try:
            pull = fetch(f"pulls/{candidate.number}")
            if (
                not isinstance(pull, Mapping) or not isinstance(pull.get("head"), Mapping)
                or pull["head"].get("sha") != recorded.get("headRefOid")
                or pull["head"].get("ref") != recorded.get("headRefName")
            ):
                raise IncompleteHistory("re-age PR changed during roster admission")
            authors = predecessor_models(fetch, candidate.number, pull)
        except (ValueError, RuntimeError, OSError) as exc:
            # Unverified lineage is not unknown model identity: don't offer the PR.
            print(f"PR #{candidate.number}: review withheld; {exc}", file=sys.stderr)
            continue
        selected.append(replace(candidate, head_author_models=frozenset(
            {*candidate.head_author_models, *authors}
        )))
    return selected
