"""Why a pull request is or is not merging, read at its exact current head.

``baste why`` used to refuse pull requests and point at ``baste status``, which
lists only items with a live worker. An idle PR (a dead local lease, pending
checks, no approval at the new head, a stacked base) then had no explanation
anywhere. This reads the same facts the merge gate reads and says, in operator
words, what stands between the PR and a merge.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, Obj, obj, string
from rotisserie.factory_console.service import checks, label_explain, label_glossary

BLOCK = "block"  # a person or worker must act before it can merge
WAIT = "wait"  # it merges once something already running finishes
NOTE = "note"  # true and worth knowing, but it does not hold the merge

LOCAL_OWNER = "factory:local"
MAX_NAMED_CHECKS = 5


@dataclass(frozen=True)
class PrReason:
    """One thing between a pull request and a merge.

    ``code`` is stable for front ends to switch on; ``severity`` is ``block``,
    ``wait`` or ``note``; ``text`` is the default English sentence.
    """

    code: str
    severity: str
    text: str


@dataclass(frozen=True)
class PrAnswer:
    pr: int
    title: str
    state: str  # open | merged | closed
    status: str  # mergeable | waiting | blocked | merged | closed
    head: str = ""
    base: str = ""
    default_branch: str = ""
    labels: tuple[str, ...] = ()
    next: str | None = None
    checks: dict[str, int] = field(default_factory=dict)
    failing: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    approval: dict[str, object] = field(default_factory=dict)
    reasons: tuple[PrReason, ...] = ()
    url: str = ""

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["ref"] = f"pr:{self.pr}"
        return data


def is_pull_request(github: GitHub, number: int) -> bool:
    """Whether ``#number`` is a pull request (GitHub serves both under ``issues/``)."""
    return "pull_request" in obj(github.repo_api(f"issues/{number}"))


def _label_names(pull: Obj) -> list[str]:
    raw = pull.get("labels")
    rows = raw if isinstance(raw, list) else []
    return sorted(str(row["name"]) for row in rows if isinstance(row, Mapping) and row.get("name"))


def _label_reasons(labels: list[str]) -> list[PrReason]:
    work = runtime.module("factory_work_policy_base")
    reasons: list[PrReason] = []
    owners = [label for label in labels if work.OWNER_RE.fullmatch(label)]
    if len(owners) > 1:
        reasons.append(
            PrReason(
                "owner-conflict",
                NOTE,
                f"It carries {len(owners)} owner labels ({', '.join(owners)}); keep exactly one.",
            )
        )
    stages = [label for label in labels if label in work.STAGE_LABELS]
    if len(stages) > 1:
        reasons.append(
            PrReason(
                "stage-conflict",
                NOTE,
                f"It carries {len(stages)} stage labels ({', '.join(stages)}); "
                f"the factory reads {work.stage_of(labels)}.",
            )
        )
    if LOCAL_OWNER in labels:
        reasons.append(
            PrReason(
                "local-lease",
                NOTE,
                "A local worker lease (factory:local) holds it, so the remote factory skips it. "
                "If no local worker is on it, replace factory:local with factory:unowned.",
            )
        )
    unknown = [
        label
        for label in labels
        if label.startswith("factory:") and label_glossary.lookup(label) is None
    ]
    if unknown:
        reasons.append(
            PrReason(
                "unknown-label",
                NOTE,
                f"{', '.join(unknown)} is not a factory label; nothing reads it. Remove it.",
            )
        )
    return reasons


def _check_summary(
    runs: list[Obj],
) -> tuple[dict[str, int], tuple[str, ...], tuple[str, ...]]:
    failing: list[str] = []
    pending: list[str] = []
    passed = 0
    for run in runs:
        if string(run, "status") != "completed":
            pending.append(string(run, "name"))
        elif string(run, "conclusion") in checks.FAILED:
            failing.append(string(run, "name"))
        else:
            passed += 1  # success, neutral and skipped do not hold a merge
    counts = {"passed": passed, "failing": len(failing), "pending": len(pending)}
    return counts, tuple(sorted(failing)), tuple(sorted(pending))


def _named(names: tuple[str, ...]) -> str:
    shown = ", ".join(names[:MAX_NAMED_CHECKS])
    extra = len(names) - MAX_NAMED_CHECKS
    return f"{shown} and {extra} more" if extra > 0 else shown


def approval_verdict(github: GitHub, number: int, *, carry: bool = True) -> dict[str, object]:
    """The merge gate's own outside-approval verdict for the current head.

    With ``carry=False`` an approval from an earlier head of the same patch is
    not accepted: only a marker that names the exact current head counts. That
    is what a batch drain needs before arming an unattended merge.
    """
    gate = runtime.module("factory_outside_approval")
    fetch: Callable[[str], object] = github.repo_api
    owner = github.repo.split("/", 1)[0]
    try:
        found: dict[str, object] = gate.evaluate(
            fetch, number, owner=owner, diff=github.diff if carry else None
        ).to_dict()
    except (GitHubError, RuntimeError, ValueError) as exc:
        return {"approved": False, "reason": f"the approval could not be read ({exc})"}
    return found


def explain_pr(github: GitHub, number: int) -> PrAnswer:
    """Everything between pull request ``number`` and a merge, at its current head."""
    pull = obj(github.repo_api(f"pulls/{number}"))
    title = string(pull, "title")
    url = string(pull, "html_url")
    if pull.get("merged") is True or pull.get("merged_at"):
        return PrAnswer(number, title, "merged", "merged", url=url)
    if string(pull, "state") != "open":
        return PrAnswer(number, title, "closed", "closed", url=url)

    head = string(obj(pull.get("head")), "sha")
    base_side = obj(pull.get("base"))
    base = string(base_side, "ref")
    default_branch = string(obj(base_side.get("repo")), "default_branch")
    labels = _label_names(pull)
    reasons: list[PrReason] = []

    if pull.get("draft") is True:
        reasons.append(PrReason("draft", BLOCK, "It is a draft; mark it ready for review."))
    if default_branch and base and base != default_branch:
        reasons.append(
            PrReason(
                "stacked-base",
                BLOCK,
                f"It is based on {base}, not {default_branch}. Once {base} merges, merge "
                f"{default_branch} into it and retarget: "
                f"gh pr edit {number} --base {default_branch}",
            )
        )
    if pull.get("mergeable") is False or string(pull, "mergeable_state") == "dirty":
        reasons.append(
            PrReason(
                "conflict", BLOCK, f"It conflicts with {base or 'its base'}; merge the base in."
            )
        )

    counts, failing, pending = (
        _check_summary(checks.latest_runs(github, head)) if head else ({}, (), ())
    )
    if failing:
        reasons.append(
            PrReason(
                "checks-failing",
                BLOCK,
                f"{len(failing)} check(s) fail at this head: {_named(failing)}. "
                f"See why: baste failures pr:{number}",
            )
        )
    if pending:
        reasons.append(
            PrReason(
                "checks-pending", WAIT, f"{len(pending)} check(s) still running: {_named(pending)}."
            )
        )

    if string(pull, "reviewDecision") == "CHANGES_REQUESTED":
        reasons.append(
            PrReason(
                "changes-requested",
                BLOCK,
                "A reviewer requested changes at this head; repair the review findings.",
            )
        )
    approval = approval_verdict(github, number)
    if approval.get("approved") is not True:
        reasons.append(
            PrReason(
                "no-approval",
                BLOCK,
                f"No accepted approval: {approval.get('reason')}. "
                f"After reviewing: baste approve pr:{number} --model MODEL",
            )
        )
    reasons.extend(_label_reasons(labels))

    severities = {reason.severity for reason in reasons}
    status = "blocked" if BLOCK in severities else "waiting" if WAIT in severities else "mergeable"
    next_step = label_explain.next_step(labels)
    if status != "mergeable" and "factory:ready" in labels:
        # The label is stale: never print "every merge gate passes" beside a failing gate.
        next_step = None
    return PrAnswer(
        pr=number,
        title=title,
        state="open",
        status=status,
        head=head,
        base=base,
        default_branch=default_branch,
        labels=tuple(labels),
        next=next_step,
        checks=counts,
        failing=failing,
        pending=pending,
        approval=approval,
        reasons=tuple(reasons),
        url=url,
    )
