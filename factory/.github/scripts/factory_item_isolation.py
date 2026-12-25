"""One failing dispatch item never takes the whole pass down.

The dispatcher has two fault classes, and the boundary is deliberate:

* **Global** -- adopter/configuration errors, an unavailable or blocked factory
  store, and GitHub credential or App-identity failures. Continuing is
  meaningless because every later item would fail the same way, so the
  exception propagates and the pass aborts.
* **Item-local** -- anything else raised while resolving or leasing one worker,
  candidate, issue, or PR (a surprising payload shape, an unreadable single
  target, an unexpected ``KeyError``). It is recorded with the item identity,
  the exception and the action taken, and the caller moves to the next item.

``annotate`` attaches the failures and the duplicate-PR decision to whatever
JSON result the pass already prints, so operators see what was skipped and why.
Skipped is never reported as succeeded.
"""

from __future__ import annotations

import sys

import factory_duplicate_pr_selection as duplicate_prs

_FAILURES: list[dict[str, object]] = []
AUTH_TOKENS = (
    "bad credentials",
    "http 401",
    "http 403",
    "resource not accessible",
    "installation access",
    "app authentication",
    "token expired",
    "not configured",
)
GLOBAL_ERROR_NAMES = frozenset(
    {
        "AdopterConfigError",
        "AdopterInputError",
        "ControlError",
        "StoreError",
        "StoreUnavailable",
        "StoreBlocked",
        "StoreContention",
        "StoreAmbiguous",
        "ClaimsPaused",
        "UsageError",
    }
)


def classify(exc: BaseException) -> str | None:
    """Name the global fault class, or ``None`` when only this item failed."""
    name = type(exc).__name__
    if name in GLOBAL_ERROR_NAMES or getattr(exc, "pass_level", False):
        return name
    try:  # The adopter/config and store errors are the authoritative boundary.
        from factory_adopter import AdopterConfigError

        if isinstance(exc, AdopterConfigError):
            return "adopter configuration"
    except ImportError:
        pass
    try:
        from factory_libsql import StoreError

        if isinstance(exc, StoreError):
            return "factory store"
    except ImportError:
        pass
    from factory_crash import GitHubCallError

    text = str(exc).lower()
    if isinstance(exc, GitHubCallError) and any(token in text for token in AUTH_TOKENS):
        return "GitHub credentials or App identity"
    if "adopter repository unknown" in text or "malformed factory configuration" in text:
        return "adopter configuration"
    return None


def reset() -> None:
    """Start one pass with no inherited failures or duplicate decision."""
    _FAILURES.clear()
    duplicate_prs.reset()


def record(
    item: str, exc: BaseException, *, action: str = "skipped; pass continued"
) -> dict[str, object]:
    """Record one item-local failure and return it for an inline log line."""
    failure: dict[str, object] = {
        "item": item,
        "reason": f"{type(exc).__name__}: {exc}"[:500],
        "action": action,
    }
    _FAILURES.append(failure)
    return failure


def failures() -> list[dict[str, object]]:
    """The item-local failures recorded so far, in encounter order."""
    return [dict(row) for row in _FAILURES]


def annotate(result: dict[str, object]) -> dict[str, object]:
    """Add per-item failures and the duplicate-PR decision to a pass result."""
    extra: dict[str, object] = {}
    if _FAILURES:
        extra["item_failures"] = failures()
    selection = duplicate_prs.last()
    if selection is not None:
        extra["duplicate_prs"] = selection.as_dict()
    return {**result, **extra}


def log(item: str, exc: BaseException, *, action: str = "skipped; pass continued") -> None:
    """Print and record one item-local failure with its identity and reason."""
    failure = record(item, exc, action=action)
    print(
        f"[factory-controller] item failure {failure['item']}: {failure['reason']} "
        f"({failure['action']})",
        file=sys.stderr,
    )


def note_global(item: str, exc: BaseException) -> None:
    """Print the global fault that is about to abort the pass."""
    print(
        f"[factory-controller] global fault while processing {item}: "
        f"{type(exc).__name__}: {exc}; aborting the pass",
        file=sys.stderr,
    )
