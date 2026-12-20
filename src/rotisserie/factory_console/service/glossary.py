"""Plain definitions behind ``baste glossary``.

Factory words (``lease``, ``receipt``, ``store``) get a definition here.
Label meanings stay in
:mod:`rotisserie.factory_console.service.label_glossary`. This module
presents those meanings under "Labels & disposition" for 1-stop lookup.

Every definition follows the ASD-STE100 style subset in
:mod:`rotisserie.factory_console.service.ste_text`. Tests enforce it.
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

# term -> plain meaning. The term is the word a reader meets in factory text.
# The definition gives the everyday meaning and the word to use instead.
_TERMS: dict[str, dict[str, str]] = {
    LABELS_CATEGORY: {
        "disposition": (
            "This text tells you what will happen to an item next. "
            "Run `baste disposition --labels a,b,c` to see an example."
        ),
        "label": (
            "A tag on a GitHub issue or pull request. "
            "Factory labels tell you who holds the item and which step it is on. "
            "Labels only show the real state. "
            "Labels never hold work by themselves."
        ),
    },
    CLAIMS_CATEGORY: {
        "claim": (
            "A reservation for a short time. "
            "It says who may work on an issue or pull request next. "
            "Say 'claimed by …' or 'unclaimed' instead of owned or unowned."
        ),
        "claimed": (
            "A worker holds the next step now. "
            "The label factory:claimed means a worker requested a claim or holds 1 claim. "
            "The status comment names the worker."
        ),
        "unclaimed": (
            "No worker holds the next step now. "
            "Any worker can take the next step. "
            "The label for this state is factory:unowned."
        ),
        "lease": (
            "The claim record itself. "
            "It has an expiry time. "
            "1 lease controls 1 target at a time. "
            "The factory releases expired leases safely."
        ),
        "release": "Release a claim or lease so another worker can take the work.",
        "settle": (
            "After a merge, finish the work cleanly. "
            "Clear the claim. "
            "Set the labels to match the real state. "
            "The script name is `claim.sh settle`."
        ),
        "handoff": (
            "Pass a claim to another worker or agent. "
            "Record the evidence for the change. "
            "The new holder can then show why it holds the work."
        ),
        "hand-back": (
            "Old wording. "
            "It meant a worker finished its part and returned the pull request. "
            "Say 'returned for review'."
        ),
        "lane": (
            "A lane is 1 worker session. "
            "The session uses its own separate checkout. "
            "The flag --lane names the job kind. "
            "The kinds are implement, repair, review and merge."
        ),
        "eligible": (
            "A worker may pick up this item next. "
            "For a chat bridge, the tab is open and can receive work."
        ),
        "hold": (
            "To hold is to pause work or keep it from a worker. "
            "A claimed item is on hold. "
            "A parked item is on hold."
        ),
        "held": "Paused now. A worker does not have this work.",
        "slot map": (
            "Old wording. "
            "It meant the map that shows which worker uses each numbered worker position. "
            "Say 'worker-to-model assignment map'."
        ),
        "port slot": (
            "Old wording. "
            "It meant a small offset number for a local server port. "
            "Each session uses a different number from 1 to 9. "
            "Say 'port number'."
        ),
    },
    REVIEWS_CATEGORY: {
        "exact-head": (
            "Old wording. "
            "It meant a review must check 1 specific commit. "
            "The commit is the current commit on the pull request branch. "
            "New text says 'current commit'."
        ),
        "head": (
            "The newest commit on a pull request branch. "
            "A new commit replaces the old commit. "
            "Reviews and checks on the old commit no longer count."
        ),
        "receipt": (
            "Old wording for the review result record. "
            "A reviewer writes this structured record for 1 commit. "
            "The record gives the verdict, the commit and the status. "
            "The merge step reads the record. "
            "The merge step does not trust chat text."
        ),
        "review result record": (
            "A structured record from a reviewer for 1 commit. "
            "The merge step reads this record. "
            "The merge step does not read chat messages to decide if the review passed."
        ),
        "gate": (
            "Old wording. "
            "It meant the required checks. "
            "The checks must pass before a pull request can merge. "
            "New work also waits for the checks. "
            "Say 'required checks'."
        ),
        "required checks": (
            "The checks must pass on the current commit. "
            "The checks include a review approval, the CI checks, and the other merge rules."
        ),
        "formal approval": (
            "GitHub records a formal APPROVED review decision on the current commit. "
            "A merge counts this approval. "
            "The label factory:approved does not count as this approval. "
            "The label factory:approved never by itself authorizes a merge."
        ),
        "conductor": (
            "Old wording for the serialized merge runner. "
            "The runner merges ready pull requests 1 at a time. "
            "It waits for the main checks to pass between merges. "
            "Its file name is `merge_conductor.py`."
        ),
        "serialized merge runner": (
            "1 process merges ready pull requests 1 at a time. "
            "Merges never race each other. "
            "The runner waits for the main checks to pass between merges."
        ),
        "drain": (
            "Old wording. "
            "It meant a worker works through all ready pull requests. "
            "The worker merges 1 pull request at a time until none remain. "
            "Say 'work through all ready pull requests'."
        ),
        "self-review": (
            "The model that wrote the code reviews its own work. "
            "The factory normally bans this action. "
            "A person can allow it for 1 commit. "
            "The person uses the label factory:allow-self-review."
        ),
        "ci-repair": (
            "A repair run starts because a required CI check failed. "
            "The check failed on the current commit."
        ),
    },
    SYSTEM_CATEGORY: {
        "store": (
            "Old wording for the factory database. "
            "The database holds claims, leases, model reservations and delivery records. "
            "It uses Turso/libSQL technology. "
            "Say 'factory database'."
        ),
        "factory database": (
            "The database holds claims, leases, model reservations and delivery records. "
            "Only trusted controller jobs can read or write the database."
        ),
        "frontier": (
            "Old wording for the ranked list of next selectable work. "
            "A worker can claim items from this list. "
            "Say 'next selectable work'. "
            "The commands `baste ready` and `baste next` print this list."
        ),
        "ready pool": ("Old wording for the same ranked list. Say 'next selectable work'."),
        "next selectable work": (
            "A ranked list of issues and pull requests. "
            "A worker may claim the next item from this list. "
            "The factory takes items in this order."
        ),
        "intake": (
            "The factory adds new issues to the next selectable work list. "
            "The factory adds no new issues after the limit."
        ),
        "sweep": (
            "Old wording. "
            "It meant a periodic automated pass. "
            "The pass checks every pull request and lane again. "
            "The pass fixes labels and state. "
            "Say 'periodic check-and-cleanup pass'."
        ),
        "wakeup": (
            "Old wording for a triggering event. "
            "An event starts a factory run. "
            "An event for a pull request names that pull request. "
            "The dispatcher then reads that pull request only. "
            "It does not scan the repository."
        ),
        "triggering event": (
            "An event that starts a factory run. "
            "Examples are a new pull request, a label change, or a schedule."
        ),
        "enrollment": (
            "Old wording. "
            "It meant the factory registers an open pull request in the label system. "
            "The factory adds the factory marker and default labels. "
            "The fleet then works on the pull request. "
            "Say 'registered in the factory label system'."
        ),
        "fenced": (
            "Old wording for a safety block on writes. "
            "A write stops unless the claim or commit is still current. "
            "A worker with old state cannot act on old state. "
            "Say 'blocked unless still current'."
        ),
        "in flight": (
            "A worker has the work now. "
            "No answer came back yet. "
            "The work is not finished yet. "
            "Say 'already sent'."
        ),
        "churn": (
            "Pointless repeat activity with no progress. "
            "Examples are repeat CI runs, rebases, handoffs and repeat reviews "
            "after short failures."
        ),
        "andon": (
            "A stop-the-line fix log for factory problems. "
            "Each entry gives the symptom, the evidence, the root cause and the fix. "
            "Say 'stop-the-line fix log'. "
            "Its file name is `ANDON.md`."
        ),
        "watchdog": (
            "2 different things used this word in the past. "
            "Live bridge supervisor agents keep outside bridges working. "
            "A retired automation ran every 5 minutes until 2026-12-19. "
            "Say 'bridge supervisor' for the live agents."
        ),
        "standing orders": (
            "A fixed set of rules at the start of each bridge message. "
            "The flag --no-standing-orders still uses the old words."
        ),
        "backpressure": (
            "The factory pauses new work automatically. "
            "Too much work waits in the queue. "
            "The factory adds no new work after the limit."
        ),
        "backoff": (
            "An automatic pause after failures. "
            "The factory does not retry a failing model or provider during the pause. "
            "Say 'paused after failures'."
        ),
        "benched": (
            "Old wording for a paused model or provider. The pause follows failures. Say 'paused'."
        ),
        "cooling": (
            "Old wording for a pause after failures. "
            "The label factory:cooling means no worker goes to the pull request during the pause."
        ),
        "quarantined": (
            "Excluded from work after repeated failures. Say 'excluded after repeated failures'."
        ),
        "resume packet": (
            "Old wording for the handoff note. "
            "A worker writes a short GitHub comment before it stops. "
            "The next worker reads the comment and continues the work. "
            "Its marker is `factory-resume`."
        ),
        "handoff note": (
            "A short GitHub comment from a worker. "
            "The worker writes the comment before it stops. "
            "The next worker reads the comment and continues the work."
        ),
        "semantic strike": (
            "Old wording for a penalty point. "
            "A reviewer or worker gets a point for a bad review. "
            "Say 'penalty point for a bad review'."
        ),
        "baste": (
            "The factory status console. "
            "This program uses the short name baste. "
            "The command `baste turning` tells you if work moves."
        ),
        "heartbeat": (
            "A scheduled prompt wakes a session. "
            "The session then runs 1 coordination round. "
            "Say 'scheduled check-in prompt'."
        ),
        "adopter": (
            "Old wording for a repository with Rotisserie installed. "
            "Say 'repository using Rotisserie'. "
            "Some file names still use the old word."
        ),
        "self-hosted": (
            "A runner on our own machine. "
            "GitHub Actions jobs run on this machine. "
            "The jobs do not run on GitHub servers."
        ),
        "preflight": (
            "Setup checks before a job or session starts. The checks catch obvious problems early."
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
