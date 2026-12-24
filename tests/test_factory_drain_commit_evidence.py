"""The drain must not authorize a PR from a capped commit history."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import FakeGitHub, fake  # type: ignore[import-not-found]
from test_factory_drain import (  # type: ignore[import-not-found]
    HEAD,
    approval,
    check,
    graphql,
    node,
    one,
    pull,
    routes,
    run,
    writes,
)

__all__ = ["fake"]


def test_capped_commit_history_is_not_armable(fake: FakeGitHub) -> None:
    fake.routes[r"graphql"] = graphql(node(41, "factory:unowned", "factory:review"))
    commits = [
        {"sha": f"{i:040x}", "commit": {"message": "Work\n\nModel: gpt-5.2"}} for i in range(1, 250)
    ] + [{"sha": HEAD, "commit": {"message": "Head\n\nModel: gpt-5.2"}}]
    pr = {**pull(41), "commits": 251}
    routes(fake, pr=pr, runs=[check("Lint")], comments=[approval()], commits=commits)
    code, data = run("drain")
    assert code == 0
    assert one(data)["verdict_text"] == "SKIP-no-approval"
    assert writes(fake) == []
