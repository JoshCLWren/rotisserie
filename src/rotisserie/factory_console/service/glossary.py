"""Plain-English definitions behind ``baste glossary``.

Factory words (``lease``, ``receipt``, ``store``) are defined here once, in
the words a person outside the factory would use. Label meanings stay in
:mod:`rotisserie.factory_console.service.label_glossary` — the one glossary
``baste labels`` already reads — and are re-presented here grouped under
"Labels & disposition" so this command is the single place a person looks.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import label_glossary

LABELS_CATEGORY = "Labels & disposition"
CLAIMS_CATEGORY = "Claims & ownership"
REVIEWS_CATEGORY = "Reviews & merges"
SYSTEM_CATEGORY = "System parts"
CATEGORIES: tuple[str, ...] = (
    LABELS_CATEGORY,
    CLAIMS_CATEGORY,
    REVIEWS_CATEGORY,
    SYSTEM_CATEGORY,
)

_WORKER = re.compile(r"^factory:[1-9][0-9]*$")

# term -> plain meaning. The term is the word a reader meets in factory text;
# the definition gives the everyday meaning and the word to use instead.
_TERMS: dict[str, dict[str, str]] = {
    LABELS_CATEGORY: {
        "disposition": (
            "What will happen to an item next, in one plain sentence. "
            "Run 'baste disposition --labels a,b,c' or '--pr N' to see one."
        ),
        "label": (
            "A tag on a GitHub issue or PR. Factory labels say who holds the item "
            "and what step it is on. Labels only mirror the real state; "
            "they never hold work by themselves."
        ),
    },
    CLAIMS_CATEGORY: {
        "claim": (
            "A time-limited reservation saying who may work on an issue or PR next. "
            "Say 'claimed by …' or 'unclaimed' instead of owned/unowned."
        ),
        "claimed": (
            "Someone holds the next step. The factory:claimed label means a claim "
            "is requested or held; the status comment names who."
        ),
        "unclaimed": (
            "Nobody currently holds the next step, so any worker can take it. "
            "The label is factory:unowned."
        ),
        "lease": (
            "The reservation record itself, with an expiry time. One lease controls "
            "a mutation target, and expired leases are released safely."
        ),
        "release": "Give up a claim or lease so someone else can take the work.",
        "settle": (
            "After a merge, finish up cleanly: clear the claim and set the labels "
            "to match. ('claim.sh settle' is the script name.)"
        ),
        "handoff": (
            "Passing a claim to another worker or agent, with evidence recorded "
            "so the new holder can show why it holds the work."
        ),
        "hand-back": (
            "Old wording for a worker that finished its slice and returned the PR. Say "
            "'returned for review'."
        ),
        "lane": (
            "One worker session slot, working in its own isolated checkout. "
            "The --lane flag names the job kind: implement, repair, review or merge."
        ),
        "eligible": (
            "Allowed to be picked up. For work: an item may be picked up next. "
            "For a chat bridge: the tab is open and able to receive work."
        ),
        "hold": (
            "To pause work or keep it from being sent to a worker. A claimed or parked item "
            "is on hold."
        ),
        "held": "Paused or kept from being sent to a worker.",
        "slot map": (
            "The assignment of which worker (provider/model pair) fills which numbered "
            "session slot. Say 'worker-to-model assignment map'."
        ),
        "port slot": (
            "A per-session dev-server port offset number (1–9) so local servers do not "
            "collide. Say 'port number'."
        ),
    },
    REVIEWS_CATEGORY: {
        "exact-head": (
            "Old wording. It meant the review should be of one specific commit: "
            "the PR's current head SHA. New text says 'current commit'."
        ),
        "head": (
            "The latest commit on a PR's branch. A new head replaces the old commit and "
            "invalidates reviews and checks made on it."
        ),
        "receipt": (
            "Old wording for the review result record: the structured result a reviewer "
            "session writes (verdict, commit, status) that the merge step parses "
            "instead of trusting chat."
        ),
        "review result record": (
            "The structured record a reviewer writes for one commit. The merge step "
            "reads this record, not chat messages, to decide whether review passed."
        ),
        "gate": (
            "Old wording. The required checks that must pass before a PR counts as "
            "ready to merge, or before new work starts. Say 'required checks'."
        ),
        "required checks": (
            "The checks that must pass on the PR's current commit before it can merge: "
            "review approval, CI checks, and the other merge rules."
        ),
        "formal approval": (
            "GitHub's formal APPROVED review decision on the PR's current commit. "
            "This is the approval a merge counts. The factory:approved label alone "
            "is not this and never by itself authorizes a merge."
        ),
        "conductor": (
            "Old wording for the serialized merge runner: the single process that "
            "merges ready PRs one at a time, waiting for main's checks to pass "
            "between merges. (Its file is still called merge_conductor.py.)"
        ),
        "serialized merge runner": (
            "The single process that merges ready PRs one at a time so merges never "
            "race. It waits for main's checks to go green between merges."
        ),
        "drain": (
            "Old wording. Working through all currently ready PRs one at a time "
            "until none are left. Say 'work through all ready PRs'."
        ),
        "self-review": (
            "The model that wrote the code reviewing its own work. Normally banned; "
            "a person can allow it for one commit with the factory:allow-self-review label."
        ),
        "ci-repair": (
            "A repair run sent because a required CI check failed on the PR's current commit."
        ),
    },
    SYSTEM_CATEGORY: {
        "store": (
            "Old wording for the factory database: a small database (Turso/libSQL) "
            "holding claims, leases, model reservations and delivery records. "
            "Say 'factory database'."
        ),
        "factory database": (
            "The database holding claims, leases, model reservations and delivery "
            "records. Only trusted controller jobs may read or write it."
        ),
        "frontier": (
            "Old wording for the ranked list of next selectable work items a worker "
            "may claim. Say 'next selectable work'. ('baste ready'/'baste next' print it.)"
        ),
        "ready pool": (
            "Old wording for the same ranked list of next selectable work. Say 'next "
            "selectable work'."
        ),
        "next selectable work": (
            "The ranked list of issues and PRs a worker may claim next, in the order "
            "the factory would take them."
        ),
        "intake": (
            "Admitting new issues into the next selectable work list. Intake pauses when a "
            "work-in-progress limit is reached."
        ),
        "sweep": (
            "A periodic automated pass that re-checks every PR and lane and fixes up labels "
            "or state. Say 'periodic check-and-cleanup pass'."
        ),
        "wakeup": (
            "Old wording for a triggering event: something that starts a factory run. A PR "
            "wakeup names one PR so the dispatcher reads that PR instead of scanning the "
            "repo."
        ),
        "triggering event": (
            "Whatever starts a factory run, such as a new PR, a label change, or a schedule."
        ),
        "enrollment": (
            "Old wording for registering an open PR in the factory label system (adding the "
            "factory marker and default labels) so the fleet will work on it. Say "
            "'registered in the factory label system'."
        ),
        "fenced": (
            "Guard wording: a write is blocked unless its claim or commit is still "
            "current, so a stale worker cannot act on outdated state. "
            "Say 'blocked unless still current'."
        ),
        "in flight": (
            "Already sent to a worker and not yet answered or finished. Say 'already sent' "
            "or 'already being worked on'."
        ),
        "churn": (
            "Pointless repeat activity that changes state without progress: re-runs, "
            "rebases, handoffs and re-reviews triggered by transients."
        ),
        "andon": (
            "A stop-the-line log of factory friction incidents (symptom, evidence, root "
            "cause, countermeasure). Say 'stop-the-line fix log'. (The file is still called "
            "ANDON.md.)"
        ),
        "watchdog": (
            "Two different things shared this word: live bridge supervisor agents that keep "
            "outside-agent bridges fed and unstuck, and a retired 5-minute automation "
            "(disabled 2026-12-19). Say 'bridge supervisor' for the live agents."
        ),
        "standing orders": (
            "A fixed rule preamble prepended to messages sent to an outside-agent bridge. "
            "(The command flag is still --no-standing-orders.)"
        ),
        "backpressure": (
            "Automatic pausing when there is too much queued work: intake stops at a "
            "work-in-progress limit."
        ),
        "backoff": (
            "An automatic pause after failures: a failing model or provider is not retried "
            "until a cooldown ends. Say 'paused after failures'."
        ),
        "benched": (
            "Old wording for a model or provider in a backoff pause after failures. Say 'paused'."
        ),
        "cooling": (
            "Old wording for a cooldown pause. The label factory:cooling means no worker "
            "goes to the PR until the pause ends."
        ),
        "quarantined": (
            "Excluded from work after repeated failures. Say 'excluded after repeated failures'."
        ),
        "resume packet": (
            "Old wording for the handoff note: the compact GitHub comment a worker leaves "
            "before stopping so the next worker can resume. (Its marker is still "
            "factory-resume.)"
        ),
        "handoff note": (
            "The compact GitHub comment a worker leaves before stopping so the next worker "
            "can resume the work."
        ),
        "semantic strike": (
            "Old wording for a penalty point against a reviewer or worker for a bad review. "
            "Say 'penalty point for a bad review'."
        ),
        "baste": (
            "The factory status console (this program's short name). 'baste turning' "
            "answers whether work is actually moving."
        ),
        "heartbeat": (
            "A scheduled prompt that wakes a session to run one coordination round. Say "
            "'scheduled check-in prompt'."
        ),
        "adopter": (
            "Old wording for a repository that has Rotisserie installed. Say 'repository "
            "using Rotisserie'. (Some filenames still say adopter.)"
        ),
        "self-hosted": (
            "A GitHub Actions runner on our own machine rather than GitHub's servers, so "
            "jobs run with local hardware and access."
        ),
        "preflight": (
            "Setup checks run before a job or session starts, so obvious problems fail fast."
        ),
    },
}


@dataclass(frozen=True)
class GlossaryEntry:
    term: str
    category: str
    definition: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "term": self.term,
            "category": self.category,
            "definition": self.definition,
            "detail": self.detail,
        }


def _label_entry(label: label_glossary.Entry) -> GlossaryEntry:
    detail = f"Set by: {label.set_by} Cleared by: {label.cleared_by} Effect: {label.effect}"
    return GlossaryEntry(label.name, LABELS_CATEGORY, label.meaning, detail)


def grouped() -> dict[str, list[GlossaryEntry]]:
    """Every definition, grouped in display order. Labels come from label_glossary."""
    found: dict[str, list[GlossaryEntry]] = {category: [] for category in CATEGORIES}
    for label in label_glossary.ENTRIES:
        found[LABELS_CATEGORY].append(_label_entry(label))
    for category, terms in _TERMS.items():
        for term, definition in terms.items():
            found[category].append(GlossaryEntry(term, category, definition))
    return found


def _plain(term: str) -> GlossaryEntry | None:
    lowered = term.strip().lower()
    for category, terms in _TERMS.items():
        for key, definition in terms.items():
            if key.lower() == lowered:
                return GlossaryEntry(key, category, definition)
    return None


def _label(term: str) -> GlossaryEntry | None:
    found = label_glossary.BY_NAME.get(term) or label_glossary.BY_NAME.get(term.lower())
    if found is not None:
        return _label_entry(found)
    if _WORKER.fullmatch(term):
        return _label_entry(label_glossary.BY_NAME["factory:<worker id>"])
    for prefix in label_glossary.PREFIXES:
        if term.startswith(prefix) and term != prefix:
            return _label_entry(label_glossary.BY_NAME[prefix + "*"])
    if ":" in term:
        try:
            legacy = label_glossary.lookup(term)
        except runtime.RuntimeUnavailableError:
            return None  # no runtime: the caller falls back to suggestions
        return _label_entry(legacy) if legacy is not None else None
    return None


def lookup_term(term: str) -> GlossaryEntry | None:
    """The entry for one word or label, or None. Short forms ('building') resolve too."""
    found = _label(term) or _plain(term)
    if found is not None:
        return found
    prefixed = _label(f"factory:{term.strip().lower()}")
    if prefixed is not None:
        return prefixed
    return _plain(term)


def all_keys() -> list[str]:
    keys: list[str] = []
    for entries in grouped().values():
        keys.extend(entry.term for entry in entries)
    return keys


def suggestions(term: str) -> list[str]:
    """Closest known terms, for a mistyped lookup."""
    return difflib.get_close_matches(term.strip().lower(), all_keys(), n=3, cutoff=0.5)
