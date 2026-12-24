"""Repository-qualified declarations: never look up another repository's ID locally."""

from __future__ import annotations

from dataclasses import dataclass

import _rotisserie_native
from rotisserie.factory_console.github import GitHub, GitHubError, obj, string


@dataclass(frozen=True, order=True)
class Reference:
    repository: str
    number: int

    def display(self, repo: str) -> str:
        return f"{'' if self.repository == repo.lower() else self.repository}#{self.number}"


def declared(repo: str, body: str, number: int) -> tuple[Reference, ...]:
    current = repo.lower()
    refs = {
        Reference(owner or current, n) for owner, n in _rotisserie_native.declared_issue_refs(body)
    }
    refs.discard(Reference(current, number))
    return tuple(sorted(refs))


def read_states(
    github: GitHub,
    refs: tuple[Reference, ...],
    known_open: set[int],
    cache: dict[Reference, str],
) -> dict[Reference, str]:
    """An absent row may be private/deleted/unreadable. It isn't evidence of closure."""
    for ref in refs:
        if ref.repository == github.repo.lower() and ref.number in known_open:
            cache[ref] = "open"
        if ref not in cache:
            try:
                value = github.api(f"repos/{ref.repository}/issues/{ref.number}")
                state = string(obj(value), "state").lower()
            except GitHubError:
                state = "unknown"
            cache[ref] = state if state in {"open", "closed"} else "unknown"
    return {ref: cache[ref] for ref in refs}
