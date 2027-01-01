"""Issue criteria extraction, deferral and citation rules for exact-head acceptance.

Context headings: a bug report's observed behavior, repro steps, related work,
file list and verbatim reporter evidence describe the problem. No changed file
can prove them, so they are never criteria. The same applies to a structured
``## Files`` list, a ``Blocked by:`` dependency line, the bold labels an
unstructured bug report uses (``Reported by``, ``Repro``, ``Actual``,
``Cleanup``) and any ``<details>`` diagnostic block. A heading is context when it starts with a
context word, or when a later segment (after ``/`` or ``(``) starts with one
and the heading names no criteria section such as "requirements".
"User-visible problem", "Reported examples" and "Symptoms" describe the bug
too, unless the heading also names "acceptance", "criteria" or "definition
of done".

Verify after merge: a criterion that instructs verification in a deployed
environment cannot be proven by a pre-merge diff. Two conditions are both
required. The criterion text starts with "Verify", "Re-verify", "Confirm",
"Observe", "Record", "Smoke test" or "After deploy". It also names a deployed
environment: "in a deployed ...", "in production", "on prod", "after deploy"
or "post-deploy". Descriptive text such as "Verified on production" or a
criterion about production code stays strict. Explicit post-merge or post-deploy
verification section headings also defer their contents, including nested sections,
unless a nested pre-merge heading explicitly overrides the phase. A deferred criterion keeps its
number, never blocks approval, and post-merge closure keeps the issue open
until its checkbox is checked.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from factory_issue_references import reference_only

HEADINGS = (
    "scope",
    "implementation required",
    "requirements",
    "acceptance",
    "verification before",
    "required evidence",
    "completion evidence",
    "expected behavior",
    "outcome",
)
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
PROBLEM_HEADINGS = ("user-visible problem", "user visible problem", "reported example", "symptom")
CONTEXT_HEADINGS = (
    "observed",
    "repro",
    "steps to reproduce",
    "notes",
    "related",
    "background",
    "context",
    "original report",
    "reporter evidence",
    "verification checks",
    "verbatim",
    "file",
    "files",
    "blocked by",
    "blocked-by",
    "dependencies",
    "out of scope",
    "non-goals",
    "non goals",
    "follow-up",
    "follow up",
    *PROBLEM_HEADINGS,
)
_EXPLICIT_CRITERIA = re.compile(r"\b(?:acceptance|criteria|definition of done)\b")
# An unstructured bug report uses bold or plain labels instead of headings. The
# label names context, never a requirement, unless an explicit criteria heading
# owns the bullets (that case is checked by the caller).
_CONTEXT_LABEL = re.compile(
    r"(?i)^[\s*_`>#-]*"
    r"(?:reported by|report type|reporter|reproduction|repro|steps to reproduce|"
    r"actual(?:\s+(?:behavior|result))?|observed(?:\s+behavior)?|verified|"
    r"also reproduced|pre-fill|prefill|cleanup|context|notes?|background|related|"
    r"original report|reporter evidence|verbatim|environment|diagnostic information|"
    r"blocked by|dependencies|files?)\b"
)
_DETAILS = re.compile(r"(?is)<details\b.*?</details\s*>")
# A dependency line is verified by the separate factory dependency gate, under
# any heading. It is never a criterion even inside a criteria section.
_DEPENDENCY_LINE = re.compile(
    r"(?i)^(?:blocked by|depends on|requires|after)\s*:?\s*#\d+(?:\s*[,/]\s*#\d+)*\.?$"
)
_SEGMENT_SPLIT = re.compile(r"[/()]")
_CRITERIA_WORD = re.compile(r"\b(?:" + "|".join(map(re.escape, HEADINGS)) + r")\b")
_VERIFY_FIRST = re.compile(
    r"(?i)^(?:(?:re-?)?verify|confirm|observe|record|smoke[- ]test|"
    r"after\s+(?:merge\s+and\s+)?deploy(?:ment)?)\b"
)
_DEPLOYED = re.compile(
    r"(?i)\b(?:in|on|against)\s+(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,2}deployed\b"
    r"|\b(?:in|on|against)\s+(?:the\s+)?(?:production|prod)\b(?!\s+code)"
    r"|\bafter\s+(?:merge\s+and\s+)?deploy(?:ment)?\b|\bpost-deploy(?:ment)?\b"
)
VERIFY_AFTER_MERGE = "verify_after_merge"
# Recognize an explicit phase at the beginning of a heading, not incidental
# mentions of production, deployment or a discussion about post-merge work.
_POST_PHASE = re.compile(
    r"(?i)^(?:required\s+)?(?:post[- ](?:merge|deploy(?:ment)?)|"
    r"after\s+(?:merge|deploy(?:ment)?))\b"
    r"(?=\s*$|\s*[:—-]|.*\b(?:verification|verify|acceptance|checks?|validation|evidence|requirements?)\b)"
)
_PRE_PHASE = re.compile(
    r"(?i)^(?:required\s+)?(?:pre[- ](?:merge|deploy(?:ment)?)|"
    r"before\s+(?:merge|deploy(?:ment)?))\b"
)
_CITATION_SPLIT = re.compile(r",(?!\d)\s*|;\s*|\s+and\s+")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*$")
_RANGE_ONLY = re.compile(r"^\d+(?:-\d+)?$")
_CHECKED = re.compile(r"(?m)^\s*[-*+]\s+\[[xX]\]\s+(.*\S)\s*$")
FAILURE_LIMIT = 20


@dataclass(frozen=True)
class Criterion:
    """One numbered issue requirement and how acceptance treats it."""

    text: str
    verify_after_merge: bool = False


def is_context_heading(heading: str) -> bool:
    """Return whether a heading introduces context rather than criteria."""
    lowered = heading.lower()
    if lowered.startswith(PROBLEM_HEADINGS) and _EXPLICIT_CRITERIA.search(lowered):
        return False
    if lowered.startswith(CONTEXT_HEADINGS):
        return True
    segments = [part.strip() for part in _SEGMENT_SPLIT.split(lowered)[1:]]
    return any(part.startswith(CONTEXT_HEADINGS) for part in segments) and not (
        _CRITERIA_WORD.search(lowered)
    )


def is_criteria_heading(heading: str) -> bool:
    """Return whether a heading explicitly owns acceptance criteria.

    An explicit criteria section is trusted even when one of its bullets starts
    with a context word such as ``Verified`` or ``Files``.
    """
    lowered = heading.lower()
    return lowered.startswith(HEADINGS) or bool(_EXPLICIT_CRITERIA.search(lowered))


def is_verify_after_merge(text: str) -> bool:
    """Return whether a criterion is an instruction to verify in a deployed environment.

    Args:
        text: The criterion text without its heading.
    """
    return bool(_VERIFY_FIRST.match(text) and _DEPLOYED.search(text))


def _entries(body: str) -> list[tuple[str, str, bool]]:
    """Return ``(heading, text, deferred)`` for each criterion; raise ValueError when there is none."""
    body = _DETAILS.sub("", body)
    section = "Issue"
    entries: list[tuple[bool, str, str, bool]] = []
    headings: list[tuple[int, str]] = []
    current: list[str] = []

    def flush() -> None:
        """Finish an entry without losing continuation lines."""
        if current:
            text = " ".join(current)
            if _DEPENDENCY_LINE.fullmatch(text):
                current.clear()
                return
            context = is_context_heading(section) or (
                not is_criteria_heading(section) and _CONTEXT_LABEL.match(text) is not None
            )
            phase = next(
                (name for _, name in reversed(headings)
                 if _POST_PHASE.match(name) or _PRE_PHASE.match(name)),
                None,
            )
            # A verification checks subsection is a requirement, not report
            # context, when a parent explicitly declares its phase.
            if phase is not None and section.lower().startswith("verification checks"):
                context = False
            after_merge = (
                bool(_POST_PHASE.match(phase)) if phase is not None
                else is_verify_after_merge(text)
            )
            entries.append((context, section, text, after_merge))
            current.clear()

    for source in body.splitlines():
        line = source.strip()
        if line.startswith("<!--") and line.endswith("-->"):
            continue
        heading = HEADING.match(source)
        if heading:
            flush()
            section = heading.group(1).strip()
            level = len(source) - len(source.lstrip("#"))
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, section))
            continue
        if not line:
            flush()
            continue
        item = BULLET.match(source)
        if item:
            flush()
            line = re.sub(r"^\[[ xX]\]\s*", "", item.group(1)).strip()
        # Dependency links are verified by the separate factory dependency gate.
        if reference_only(line):
            continue
        if line:
            current.append(line)
    flush()
    if not entries:
        raise ValueError("Issue has no reviewable criteria, clarification required")
    kept = [(section, text, later) for context, section, text, later in entries if not context]
    return kept or [(section, text, later) for _, section, text, later in entries]


def requirements(body: str) -> list[str]:
    """Preserve every issue requirement, including unrecognized headings and prose.

    Args:
        body: Complete authoritative issue body.

    Returns:
        Ordered paragraphs and bullets with their heading context.

    Raises:
        ValueError: If the issue provides no reviewable requirement text.
    """
    return [f"{section}: {text}" for section, text, _ in _entries(body)]


def criteria(body: str) -> list[Criterion]:
    """Number-aligned criteria with their verify-after-merge classification."""
    return [
        Criterion(f"{section}: {text}", later)
        for section, text, later in _entries(body)
    ]


def deferred(body: str) -> list[tuple[str, str]]:
    """Return ``(id, text)`` for every criterion verified only after merge."""
    return [
        (f"A{index}", item.text)
        for index, item in enumerate(criteria(body), 1)
        if item.verify_after_merge
    ]


def pending_after_merge(body: str) -> list[tuple[str, str]]:
    """Return deferred criteria whose issue checkbox is not yet checked."""
    try:
        items = deferred(body)
    except ValueError:
        return []
    checked = _CHECKED.findall(body)
    return [(name, text) for name, text in items if not any(done in text for done in checked)]


def cited_files(value: object) -> list[str]:
    """Split one citation field into pathnames, dropping line-range suffixes.

    ``a.tsx, b.tsx``, ``a.tsx; b.tsx`` and ``a.tsx and b.tsx`` name two files.
    ``path.rs:191-342,245-336`` names one file with two line ranges.
    """
    if not isinstance(value, str):
        return []
    files: list[str] = []
    for part in _CITATION_SPLIT.split(value.strip()):
        part = part.strip()
        if not part or (files and _RANGE_ONLY.match(part)):
            continue
        files.append(_LINE_SUFFIX.sub("", part))
    return files


_CITATION_WRAPPERS = "`'\"*"


def _changed_form(path: str, changed: set[str]) -> str:
    """The changed path an exact-equivalent citation names, else the citation itself.

    Models wrap paths in backticks or quotes, prefix ``./``, or copy a diff
    header's ``a/`` or ``b/``. Each is the same file only when the stripped form
    is a path the PR changes, so this never accepts a file the PR left alone.
    """
    if path in changed:
        return path
    cleaned = path.strip(_CITATION_WRAPPERS).strip()
    for prefix in ("", "./", "a/", "b/"):
        if prefix and not cleaned.startswith(prefix):
            continue
        candidate = cleaned[len(prefix):]
        if candidate in changed:
            return candidate
    return path


def uncited(value: object, changed: Iterable[str]) -> list[str] | None:
    """Return cited files the PR does not change, or None when nothing is cited."""
    files = cited_files(value)
    if not files:
        return None
    paths = set(changed)
    return [path for path in files if _changed_form(path, paths) not in paths]


def failure_summary(failures: list[str], limit: int = FAILURE_LIMIT) -> str:
    """List every failure up to ``limit``, then say how many more remain."""
    shown = "; ".join(failures[:limit])
    extra = len(failures) - limit
    more = f"; and {extra} more" if extra > 0 else ""
    return f"{len(failures)} problem(s): {shown}{more}"


def deferred_note(body: str) -> str:
    """Name the criteria the approval leaves for post-merge verification."""
    try:
        items = deferred(body)
    except ValueError:
        return ""
    if not items:
        return ""
    lines = "\n".join(f"- {name}: {text}" for name, text in items)
    return (
        "\n\nVerify after merge (does not block approval; the issue stays open"
        f" until each box is checked):\n{lines}"
    )


CHANGED_PATH_LIMIT = 150


def changed_files_block(changed_paths: Iterable[str]) -> str:
    """The exact PR file list a criterion's ``file`` must come from."""
    paths = sorted({path for path in changed_paths if isinstance(path, str) and path.strip()})
    if not paths:
        return ""
    shown = paths[:CHANGED_PATH_LIMIT]
    more = len(paths) - len(shown)
    tail = f"(and {more} more changed files not listed)\n" if more > 0 else ""
    return (
        "FILE CITATION RULE: each passing criterion's `file` must be ONE path"
        " copied exactly from CHANGED FILES below (or several separated by"
        " commas, optionally with a :line suffix). Issue or docs files the PR"
        " does not change, commit SHAs, URLs, and phrases such as `all slice"
        " files` are rejected by the gate. Pick the changed file that best"
        " implements that criterion.\n"
        "CHANGED FILES (this PR's exact diff):\n" + "\n".join(shown) + "\n" + tail
    )
