"""The release comment is an exact, fenced projection, not lease authority."""

from __future__ import annotations

import json
from typing import Any

import pytest

from rotisserie.factory_console.service.claim_status import STATUS_MARKER, status_comment


class CommentTarget:
    repo = "example/factory"

    def __init__(self, prior: str) -> None:
        self.prior = prior
        self.writes: list[str] = []

    def gh(self, *args: str) -> str:
        if args[1] == "--paginate":
            return json.dumps(
                [
                    [
                        {
                            "id": 1,
                            "author_association": "OWNER",
                            "body": f"{STATUS_MARKER}\n{self.prior}",
                        }
                    ]
                ]
            )
        self.writes.append(args[-1])
        return "{}"


@pytest.mark.parametrize(
    ("prior", "free", "expected"),
    [
        ("Claim: `old`, expires tomorrow.", True, "written"),
        ("Released agent; claim `old`.\nAwaiting trusted check.", True, "written"),
        ("Claim: `new`, expires tomorrow.", True, "claim-mismatch"),
        ("Claim: `old`, expires tomorrow.", False, "fence-lost"),
    ],
)
def test_release_updates_only_its_own_free_status(prior: str, free: bool, expected: str) -> None:
    github: Any = CommentTarget(prior)
    release = "Released agent; claim `old`."
    assert (
        status_comment(
            github,
            1,
            [release, "Handoff refused: a matching decisive verdict was not found."],
            expected_claim="old",
            expected_release=release,
            write_allowed=lambda: free,
        )
        == expected
    )
    assert len(github.writes) == (expected == "written")
