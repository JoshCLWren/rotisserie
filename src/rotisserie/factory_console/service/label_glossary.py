"""What each factory label means: the one glossary behind ``baste labels`` and both control rooms.

Every entry restates a rule from the factory runtime (``factory/.github/scripts``)
or ``factory-visibility.cjs``. ``tests/test_label_glossary.py`` reads the label
constants of those modules and fails when one has no entry here.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from rotisserie.factory_console import runtime


@dataclass(frozen=True)
class Entry:
    name: str
    group: str
    meaning: str
    set_by: str
    cleared_by: str
    effect: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


_NO_WORKER = "The pool sends no worker to the item while it is on."
_PRIORITY = "Changes the pick-up order only."

_ROWS: tuple[tuple[str, str, str, str, str, str], ...] = (
    (
        "factory",
        "marker",
        "Factory work: the factory manages this item.",
        "A person sets it on an issue. The factory sets it on its own pull requests. "
        "The registration program sets it on new pull requests.",
        "A person.",
        "The label doctor and the controllers change labels only on items with it. "
        "A PR on a branch outside factory/ enters the work queue only with it.",
    ),
    (
        "factory:<worker id>",
        "owner",
        "Factory worker N holds the next step.",
        "The worker when it takes the item.",
        "The worker's release, or the reconciler when the lease is stale.",
        "No other worker takes the item, and it is not offered for a claim.",
    ),
    (
        "factory:local",
        "owner",
        "The local factory session holds the next step.",
        "A local session when it takes the item.",
        "Its release, or the reconciler after the local lease expires (24 hours by default).",
        "No other worker takes the item, and it is not offered for a claim.",
    ),
    (
        "factory:unowned",
        "owner",
        "No worker claims this factory work now.",
        "A worker releases the item. The controllers set it on new factory work.",
        "A worker that takes the item.",
        "Any worker can take the next step. It cannot stay in factory:building.",
    ),
    (
        "factory:building",
        "stage",
        "A factory worker implements or repairs the work.",
        "The worker that takes the item.",
        "The worker's push or release, which moves the stage.",
        "The label doctor drops it from an unowned item.",
    ),
    (
        "factory:review",
        "stage",
        "The current commit needs a review or a repeat review.",
        "The controllers after a push.",
        "The review controller, with its verdict.",
        "The next step is a review by a model that did not write the code.",
    ),
    (
        "factory:changes-requested",
        "stage",
        "Review findings block progress.",
        "The review controller on a change request.",
        "A repair push, which sends the head back to review.",
        "The next step is a review-findings repair.",
    ),
    (
        "factory:ci",
        "stage",
        "Review passed. The factory runs the required checks on the current commit.",
        "The review controller on an approval.",
        "The controllers when the checks pass or fail.",
        "The next step is CI repair when a required check fails.",
    ),
    (
        "factory:ready",
        "stage",
        "All required checks pass on the current commit. "
        "The checks include a formal APPROVED review.",
        "The controllers set it when the last required check passes, "
        "or when a formal APPROVED review promotes the item.",
        "The controllers clear it. The merge closes the item.",
        "The pool sends no worker to it. It waits for the merge. The label alone grants no merge.",
    ),
    (
        "factory:blocked",
        "stage",
        "A human, credential or external blocker remains.",
        "A controller or a person sets it. The migration lane sets it. Post-merge closure sets it.",
        "A person, or the controller that set it, when the blocker is gone.",
        _NO_WORKER,
    ),
    (
        "factory:approved",
        "review",
        "Old label for visibility only. "
        "A code review passed on some commit in the past. "
        "The label never proves approval.",
        "Nobody sets it now. The controllers do not set it anymore.",
        "The serialized merge runner removes it when no formal APPROVED review "
        "exists on the current commit.",
        "Information only. It is not a stage and never grants a merge. "
        "Only a formal APPROVED review on the current commit counts as approval.",
    ),
    (
        "factory:merge-conflict",
        "derived",
        "GitHub reports a conflict with main on this pull request.",
        "The PR state reconciler, from GitHub's mergeability.",
        "The same program clears it. The label doctor removes it from issues.",
        "The next step is merge-conflict work. It is never a stage.",
    ),
    (
        "factory:available",
        "claim",
        "Open for an outside claim on its next step.",
        "The label doctor sets it from the next selectable work list. "
        "The label doctor also reads the factory database.",
        "The label doctor, when a lease, an owner, a block or a claim appears.",
        "Add factory:claimed to claim it.",
    ),
    (
        "factory:claimed",
        "claim",
        "A claim is requested or held. The status comment names the claimant.",
        "A person or an outside agent.",
        "The claimant finishes the work. "
        "Or the label doctor clears it 10 minutes after no claim record backs it "
        "in the factory database.",
        "Bypasses the loop breaker, the split hold and incident PR closure.",
    ),
    (
        "factory:claim-rejected",
        "claim",
        "The last claim request was refused. The status comment says why.",
        "The label claim controller.",
        "An accepted claim, or the label doctor after one hour.",
        "Information only.",
    ),
    (
        "factory:override",
        "claim",
        "The owner picked this work, so it goes first.",
        "An accepted label claim, a claim hand-off, or the owner sets it.",
        "A person. No factory code removes it.",
        "Ranks ahead of all work except incident work. "
        "Bypasses the loop breaker and the split hold.",
    ),
    (
        "factory:parked",
        "state",
        "The factory stops sending workers at this commit. Read the Parked comment for the reason.",
        "The periodic check program sets it. The label doctor sets it.",
        "A new head, factory:override, a claim, incident work, or a targeted run.",
        "It mirrors the park record in the factory database. "
        "No worker goes to the pull request while the park holds.",
    ),
    (
        "factory:needs-split",
        "state",
        "Too large for one factory task. The factory splits it.",
        "The dispatcher sets it. The label doctor sets it.",
        "The issue fits, or it gets factory:override or a claim.",
        "No implement run starts until the split. The periodic check program sends 1 split run.",
    ),
    (
        "factory:gate-rejected",
        "state",
        "The acceptance check rejected an approval at this commit.",
        "The review controller sets it. The periodic check program sets it. "
        "The label doctor sets it.",
        "A new commit clears it. Or the required checks pass on the current commit.",
        "It mirrors a record in the factory database.",
    ),
    (
        "factory:duplicate",
        "state",
        "Another open PR delivers the same issue. This one is newer.",
        "The periodic check program sets it. The label doctor sets it.",
        "One PR is left.",
        "The periodic check program keeps 1 pull request from the group. "
        "It closes the other pull requests.",
    ),
    (
        "factory:cooling",
        "state",
        "A pause after failures holds this pull request. It is not a park.",
        "The periodic check program sets it.",
        "The hold expires.",
        "No worker works on this pull request until the pause ends.",
    ),
    (
        "factory:incident-work",
        "state",
        "Work for an active incident. factory:incident on the issue declares it.",
        "The periodic check program sets it. The label doctor sets it.",
        "The incident ends.",
        "A mirror only. Incident work ranks first and is never parked.",
    ),
    (
        "factory:split-user-bug",
        "state",
        "It comes from a split of a user-reported bug. No user reported this item itself.",
        "The trusted split creation or reconciliation controller.",
        "The child is no longer related to that parent defect.",
        "It keeps the user-bug scheduling lane. It is not a claim, a stage, or incident work.",
    ),
    (
        "factory:incident",
        "owner input",
        "The owner declared an incident on this issue.",
        "baste incident start, or the owner.",
        "A person removes the label to end the incident. "
        "The dispatcher removes it after the issue closes.",
        "Incident work ranks first. The issue skips intake limits. "
        "New intake of other issues pauses.",
    ),
    (
        "factory:allow-self-review",
        "owner input",
        "The owner lets the model that wrote this head review it.",
        "A person (a bot or GitHub Actions does not count).",
        "The periodic check program clears it. "
        "The pull request reconciler clears it when the pull request closes "
        "or its current commit changes.",
        "It covers 1 commit. Every other required check still applies.",
    ),
    (
        "factory:migration-wait",
        "lane",
        "Another PR of the same migration family finishes first.",
        "The migration lane controller.",
        "The migration lane controller when the PR's turn comes.",
        "Comes with factory:blocked and factory:unowned, so no worker goes to it.",
    ),
    (
        "agent:*",
        "outside agent",
        "An outside agent holds a claim on the item in the factory database (agent:NAME).",
        "The outside agent. The label claim controller records the claim or removes the label.",
        "The agent clears it. The label doctor clears it when no database claim backs it.",
        "The factory sends no worker, and the label doctor leaves the item alone.",
    ),
    (
        "via:*",
        "information",
        "The provider and model whose saved work is the current tip.",
        "The checkpoint hand-off.",
        "Replaced when another model's work becomes the tip.",
        "Information only.",
    ),
    (
        "ralph-status:blocked",
        "status",
        "Blocked, the same as factory:blocked.",
        "Post-merge closure sets it. The migration lane sets it.",
        "A person or the controller that set it.",
        _NO_WORKER,
    ),
    (
        "ralph-status:done",
        "status",
        "The work is done.",
        "The factory controllers.",
        "Post-merge closure when the issue reopens.",
        "The work policy clears its owner and stage. The pool skips the issue.",
    ),
    (
        "ralph-status:*",
        "status",
        "A status that some controllers keep beside the stage labels.",
        "The factory controllers.",
        "The factory controllers.",
        "The factory stage label decides the next step, not this one.",
    ),
    (
        "wontfix",
        "blocking",
        "GitHub default label. The factory reads it as blocked.",
        "A person.",
        "A person.",
        _NO_WORKER,
    ),
    (
        "invalid",
        "blocking",
        "GitHub default label. The factory reads it as blocked.",
        "A person.",
        "A person.",
        _NO_WORKER,
    ),
    (
        "duplicate",
        "blocking",
        "GitHub default label. The factory reads it as blocked.",
        "A person.",
        "A person.",
        _NO_WORKER,
    ),
    (
        "epic",
        "split",
        "A large body of work, not one task.",
        "A person.",
        "A person.",
        "The pool never sends an implement run to it. "
        "The periodic check program does not split it.",
    ),
    (
        "prd",
        "split",
        "A product requirements document, not one task.",
        "A person.",
        "A person.",
        "The pool never sends an implement run to it. "
        "The periodic check program does not split it.",
    ),
    (
        "umbrella",
        "split",
        "Too large for one task.",
        "A person sets it. The factory sets it on the second closed attempt of an issue.",
        "A person.",
        "No implement run. The factory adds factory:needs-split and splits the issue.",
    ),
    (
        "tracking",
        "split",
        "A parent that tracks other issues.",
        "A person sets it. The periodic check program sets it on a parent it split.",
        "A person.",
        "No implement run. The factory adds factory:needs-split unless it already split it.",
    ),
    (
        "main-breakage",
        "priority",
        "Main is broken. On a PR, this label marks the fix for red main.",
        "Whoever files or triages the issue, or opens the main-fix PR.",
        "A person.",
        "On issues, it gets the first pick-up lane by default. "
        "On a PR, it uses the direct main-repair fast lane on red main. "
        "Unlabeled ready PRs may need a merged-tree CI preview.",
    ),
    (
        "deploy-fix",
        "priority",
        "A fix for a failed deploy.",
        "Whoever files or triages the issue.",
        "A person.",
        "Same lane as main-breakage. " + _PRIORITY,
    ),
    (
        "user-reported",
        "priority",
        "A user reported it. With bug, it is a user bug.",
        "A person.",
        "A person.",
        "With bug, the user-bug lane. " + _PRIORITY,
    ),
    (
        "bug",
        "priority",
        "A defect. With user-reported, it is a user bug.",
        "Whoever files or triages the issue.",
        "A person.",
        "With user-reported, the user-bug lane. " + _PRIORITY,
    ),
    (
        "e2e-discovered",
        "priority",
        "An end-to-end run found it.",
        "Whoever files or triages the issue.",
        "A person.",
        "The e2e lane. " + _PRIORITY,
    ),
)

_INFRA: tuple[str, ...] = (
    "infrastructure",
    "e2e-infrastructure",
    "policy-change",
    "docs",
    "documentation",
    "quality-control",
)
_PRIORITIES: tuple[str, ...] = (
    "ralph-priority:critical",
    "priority:P0",
    "priority: P0",
    "ralph-priority:high",
    "priority:high",
    "priority: high",
    "ralph-priority:medium",
    "ralph-priority:low",
)

ENTRIES: tuple[Entry, ...] = (
    *(Entry(*row) for row in _ROWS),
    *(
        Entry(
            name,
            "priority",
            "Infrastructure work.",
            "A person.",
            "A person.",
            "The infrastructure lane, last by default. " + _PRIORITY,
        )
        for name in _INFRA
    ),
    *(
        Entry(
            name,
            "priority",
            "An explicit priority inside a lane.",
            "A person.",
            "A person.",
            "Higher priority goes first inside its lane. " + _PRIORITY,
        )
        for name in _PRIORITIES
    ),
)
LEGACY = Entry(
    "legacy",
    "legacy",
    "Obsolete: no Rotisserie or adopter code reads it.",
    "Older factory versions.",
    "The label doctor (--repair). --delete-legacy also deletes its definition.",
    "None.",
)
BY_NAME = {entry.name: entry for entry in ENTRIES}
WORKER_OWNER = re.compile(r"^factory:[1-9][0-9]*$")
PREFIXES = ("agent:", "via:", "ralph-status:")


def legacy_labels() -> list[str]:
    return sorted(runtime.module("factory_label_policy").LEGACY_LABELS)


def lookup(label: str) -> Entry | None:
    """The glossary entry for one label name, or None for a label the factory does not use."""
    if label in BY_NAME:
        return BY_NAME[label]
    if runtime.module("factory_label_policy").is_legacy(label):
        return LEGACY
    if WORKER_OWNER.fullmatch(label):
        return BY_NAME["factory:<worker id>"]
    prefix = next((p for p in PREFIXES if label.startswith(p) and label != p), None)
    return BY_NAME[prefix + "*"] if prefix else None


def glossary() -> dict[str, object]:
    return {
        "entries": [entry.to_dict() for entry in ENTRIES],
        "legacy": {**LEGACY.to_dict(), "labels": legacy_labels()},
    }
