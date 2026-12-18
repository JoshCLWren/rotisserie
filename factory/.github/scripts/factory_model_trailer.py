"""The one ``Model:`` commit-trailer reader and writer-side validator.

Split out of ``factory_review_policy`` (which re-exports both) because it
needs nothing beyond ``re``: the standalone checker, hooks and tests can
import it without the adopter identity the policy module resolves at
import time.

The reader is deliberately tolerant for legacy history: git only parses
trailers from a commit message's final paragraph, so a blank-line split
between ``Model:`` and an ``Authoring session:`` paragraph hides the
trailer from ``git interpret-trailers``. The reader still finds the model
in every such shape. The validator is strict for new commits: a usable
trailer sits in the final contiguous block.
"""

from __future__ import annotations

import re

MODEL_TRAILER_RE = re.compile(r"(?m)^Model:[ \t]*(\S(?:.*\S)?)[ \t]*$")
TRAILER_LINE_RE = re.compile(r"^[A-Za-z0-9-]+:[ \t]*\S")


def model_trailer_models(message: str | None) -> set[str]:
    """Return the distinct ``Model:`` trailer values in one commit message.

    A commit may legitimately carry zero or one trailer. More than one distinct
    value is ambiguous authorship and must fail closed rather than pick one.

    Args:
        message: Raw commit message text.

    Returns:
        Distinct trailer values, empty when none are present.

    """
    if not message:
        return set()
    return set(MODEL_TRAILER_RE.findall(message))


def validate_model_trailer(message: str | None) -> str | None:
    """``None`` when a new commit message carries a usable ``Model:`` trailer.

    Writers must emit one contiguous trailer block at the end of the
    message: git only parses trailers from the final paragraph, so a
    ``Model:`` line separated from the end by a blank line (a split
    paragraph) is invisible to ``git interpret-trailers`` even though
    :func:`model_trailer_models` still reads it from legacy history. New
    commits are held to the strict shape; the reader stays tolerant.

    Returns an actionable error string otherwise: no trailer, more than
    one distinct model, or a ``Model:`` line outside the final block.
    """
    models = model_trailer_models(message)
    if not models:
        return (
            "no 'Model: <exact model id>' trailer: add a contiguous trailer "
            "block at the end of the commit message ending with "
            "'Model: <exact model id>' (for example an 'Authoring-session:' "
            "line followed by the 'Model:' line, with no blank lines inside "
            "the block), then commit again"
        )
    if len(models) > 1:
        return (
            f"ambiguous 'Model:' trailers ({', '.join(sorted(models))}): a "
            "commit carries exactly one producing model; keep one "
            "'Model: <exact model id>' line and remove the others"
        )
    lines = (message or "").splitlines()
    model_rows = [index for index, line in enumerate(lines) if MODEL_TRAILER_RE.match(line)]
    last_model = model_rows[-1]
    end = max(index for index, line in enumerate(lines) if line.strip())
    if any(not lines[index].strip() for index in range(last_model + 1, end + 1)):
        return (
            "the 'Model:' trailer is separated from the end of the commit "
            "message by a blank line, so git does not parse it as a trailer: "
            "move it into the final contiguous trailer block (no blank "
            "lines inside the block, 'Model:' last)"
        )
    start = max(
        (index for index in range(last_model) if not lines[index].strip()), default=-1
    ) + 1
    for line in lines[start : end + 1]:
        if not TRAILER_LINE_RE.match(line):
            return (
                "the final paragraph is not a git trailer block: "
                f"{line.strip()!r} is not a 'Token: value' line (token = "
                "letters, digits, hyphens), so git parses none of it. Move "
                "prose above the trailer block and hyphenate tokens such "
                "as 'Authoring-session:'; keep 'Model:' last"
            )
    return None
