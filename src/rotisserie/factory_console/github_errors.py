"""Typed failures and request descriptions for the ``gh`` wrapper.

Split out of ``github.py`` so the client itself stays within the file-size
cap; ``github.py`` re-exports these names, so existing imports and exception
identity are unchanged.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from typing import cast


class GitHubError(RuntimeError):
    """GitHub could not complete a request."""

    exit_code = 5
    # Which call failed, as method and routes only (never field values).
    request: str = ""


class GitHubTimeoutError(GitHubError):
    """GitHub did not answer within the time a bounded operation allowed."""


class GitHubAuthError(GitHubError):
    """The GitHub CLI is missing or not logged in with enough access."""


class GitHubRateLimitError(GitHubError):
    """GitHub throttled the request. A retry time may or may not be known."""

    def __init__(
        self,
        message: str,
        *,
        secondary: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.secondary = secondary
        self.retry_after_seconds = retry_after_seconds


class GitHubNotFoundError(GitHubError):
    """The requested GitHub object does not exist or is not visible."""


class GitHubGraphQLUnavailableError(GitHubError):
    """This login or network allows the REST API but refuses GitHub GraphQL.

    ``definitive`` is true only when GitHub says GraphQL is not available at all,
    not for a refusal that could be transient.
    """

    def __init__(self, message: str, *, definitive: bool = False) -> None:
        super().__init__(message)
        self.definitive = definitive


def _classify(message: str) -> GitHubError:
    lower = message.lower()
    if "rate limit" in lower or "abuse detection" in lower:
        secondary = "secondary rate limit" in lower or "abuse detection" in lower
        # `gh` may include the server's Retry-After response in the error text.
        match = re.search(r"retry[- ]after\s*[:=]?\s*(\d+)\s*(?:seconds?|s)?", lower)
        retry = int(match.group(1)) if match else None
        if retry is None:
            match = re.search(r"retry (?:the request )?after (\d+) seconds?", lower)
            retry = int(match.group(1)) if match else None
        return GitHubRateLimitError(
            "GitHub is applying a secondary rate limit."
            if secondary
            else "GitHub's API rate limit is exhausted.",
            secondary=secondary,
            retry_after_seconds=retry,
        )
    if (
        "gh auth login" in lower
        or "authentication" in lower
        or "http 401" in lower
        or "bad credentials" in lower
        or "must authenticate" in lower
    ):
        return GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")
    if "http 403" in lower and ("permission" in lower or "resource not accessible" in lower):
        return GitHubAuthError(
            "Your GitHub login lacks permission for this repository "
            "(it needs repo and workflow access). Run: gh auth refresh -s repo,workflow"
        )
    if "graphql" in lower and ("http 403" in lower or "not available" in lower):
        return GitHubGraphQLUnavailableError(
            "GitHub GraphQL is not available to this login; only the REST API answers.",
            definitive="not available" in lower,
        )
    if "http 404" in lower or "not found" in lower or "could not resolve to" in lower:
        return GitHubNotFoundError("GitHub says that does not exist or you cannot see it.")
    detail = message.strip().splitlines()[-1] if message.strip() else "no details"
    return GitHubError(f"GitHub request failed: {detail}")


def required_check_output(completed: subprocess.CompletedProcess[str], args: Sequence[str]) -> str:
    """Translate the check inventory's transport result without masking failures."""
    from rotisserie.factory_console import runtime

    try:
        return cast(str, runtime.module("factory_quick_checks").required_check_output(completed))
    except RuntimeError:
        error = _classify(completed.stderr or completed.stdout)
        error.request = describe_request(args)
        raise error from None


VALUE_FLAGS = frozenset(
    {"-f", "-F", "--field", "--raw-field", "--input", "--body", "-b", "--jq", "-q"}
)


def describe_request(args: Sequence[str]) -> str:
    """``gh`` subcommand, method and routes of a call, without any field value."""
    words: list[str] = []
    method = "GET"
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in VALUE_FLAGS:
            skip = True
            continue
        if arg in ("--method", "-X") and index + 1 < len(args):
            method = args[index + 1]
            skip = True
            continue
        if arg.startswith("-"):
            continue
        words.append(arg)
    if words[:1] == ["api"]:
        return f"{method} {' '.join(words[1:])}".strip()
    return " ".join(words)
