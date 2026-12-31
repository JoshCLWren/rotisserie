"""The merge gate excludes every known contributor pair (#890)."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))
policy = importlib.import_module("factory_review_policy")
exclusion = importlib.import_module("factory_review_exclusion")

PR = 7
FIRST, SECOND, HEAD, MAIN = "1" * 40, "2" * 40, "3" * 40, "5" * 40
A, B, C = "zai/glm-4.6", "mistral/devstral-2", "opencode-go/hy4-flash-free"


def load_controller() -> ModuleType:
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller_head_author", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def author(model: str, head: str, agent: str = "43") -> str:
    return policy.agent_model_author_marker(pr=PR, head=head, model=model, agent=agent)


def reviewed(model: str, agent: str = "17") -> str:
    return policy.reviewer_model_marker(
        pr=PR, head=HEAD, reviewer_model=model, reviewer_agent=agent
    )


def commit(sha: str, *parents: str, message: str = "work") -> dict[str, object]:
    return {"sha": sha, "parents": [{"sha": p} for p in parents], "commit": {"message": message}}


class World:
    def __init__(self) -> None:
        self.paths: dict[str, object] = {f"pulls/{PR}": {"base": {"ref": "main"}}}

    def push(self, sha: str, parent: str, message: str = "work") -> None:
        self.paths[f"commits/{sha}"] = commit(sha, parent, message=message)

    def sync(self, sha: str, ours: str, *, files: int = 1) -> None:
        self.paths[f"commits/{sha}"] = commit(sha, ours, MAIN)
        self.paths[f"compare/{MAIN}...main"] = {"status": "identical"}
        brought = [{"filename": f"main_{n}.py"} for n in range(files)]
        self.paths[f"compare/{ours}...{sha}"] = {"files": brought}
        self.paths[f"compare/{MAIN}...{sha}"] = {"files": [{"filename": "pr_only.py"}]}

    def fetch(self, path: str) -> object:
        return self.paths.get(path)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch):
    controller = load_controller()
    world = World()

    def gh_json(args: list[str], **_kw: object) -> object:
        return world.fetch(args[1].split("/", 3)[3])

    monkeypatch.setattr(controller, "gh_json", gh_json)

    def verdict(comments: list[str]) -> object:
        return controller.review_eligibility(PR, HEAD, approvers={"17"}, model_comments=comments)

    return world, verdict


def test_incomplete_reage_lineage_withholds_review_without_crashing(gate) -> None:
    world, verdict = gate
    branch = "factory/re-age-8325-aaaaaaaaaaaa"
    repo = {"full_name": "JoshCLWren/comic-pile"}
    world.paths[f"pulls/{PR}"] = {
        "number": PR, "state": "open", "base": {"ref": "main", "repo": repo},
        "head": {"ref": branch, "sha": HEAD, "repo": repo},
        "headRefName": branch, "headRefOid": HEAD,
    }
    world.paths["pulls/8325"] = {
        "number": 8325, "state": "open", "merged": False,
        "head": {"ref": "old", "sha": HEAD, "repo": repo},
        "base": {"ref": "main", "repo": repo},
    }
    found = verdict([author(A, HEAD, "42")])
    assert not found.eligible
    assert "re-age lineage cannot be proven" in found.reason
    assert "withheld" in found.reason


def history() -> list[str]:
    return [author(A, FIRST, "40"), author(B, SECOND, "41"), author(C, HEAD, "42")]


def test_more_syncs_than_the_cap_leave_author_unknown_and_exclude_nobody() -> None:
    world = World()
    chain = [f"{n:x}" * 40 for n in range(6, 6 + exclusion.MAX_BASE_MERGE_CHAIN + 1)]
    for sha, below in zip(chain, [*chain[1:], SECOND], strict=True):
        world.sync(sha, below)
    found = exclusion.resolve(
        world.fetch, pr=PR, head=chain[0], base_branch="main", comments=[author(C, SECOND)]
    )
    assert found.source == "sync-chain-too-long"
    assert found.excluded == ()
