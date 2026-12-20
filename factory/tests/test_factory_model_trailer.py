"""Model trailer provenance (issue #544): one tolerant reader, one strict
validator for new commits, and a review gate that fails closed when a
head's author cannot be resolved at all."""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest
from tests.shell_split_support import primitives_text

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
policy = importlib.import_module("factory_review_policy")
exclusion = importlib.import_module("factory_review_exclusion")

CLI = SCRIPTS / "check-model-trailer.py"
PR = 7
HEAD, FIRST = "3" * 40, "1" * 40
MODEL = "opencode-go/deepseek-v4.1-flash"

SHAPES = {
    "contiguous Model last": f"fix\n\nAuthoring session: s\nModel: {MODEL}\n",
    "contiguous Model first": f"fix\n\nModel: {MODEL}\nAuthoring session: s\n",
    "split Model then session": f"fix\n\nModel: {MODEL}\n\nAuthoring session: s\n",
    "session paragraph then Model": f"fix\n\nAuthoring session: s\n\nModel: {MODEL}\n",
    "Model only final paragraph": f"fix\n\nModel: {MODEL}\n",
}
# The canonical writer spelling: hyphenated tokens parse in git itself.
CANONICAL = f"fix\n\nAuthoring-session: s\nModel: {MODEL}\n"


@pytest.mark.parametrize("message", SHAPES.values())
def test_reader_accepts_every_legacy_shape(message: str) -> None:
    """Split paragraphs hide the trailer from git, never from our reader."""
    assert policy.model_trailer_models(message) == {MODEL}


def test_reader_and_validator_accept_multiword_model_names() -> None:
    """A display model name with spaces is still exactly one usable trailer."""
    message = "fix\n\nAuthoring-session: s\nModel: GPT-6.2 Astra Medium\n"
    assert policy.model_trailer_models(message) == {"GPT-6.2 Astra Medium"}
    assert policy.validate_model_trailer(message) is None


def test_reader_missing_and_ambiguous_shapes() -> None:
    assert policy.model_trailer_models("fix\n\nbody\n") == set()
    assert policy.model_trailer_models(None) == set()
    assert policy.model_trailer_models("fix\n\nModel: a-1\nModel: b-2\n") == {"a-1", "b-2"}


@pytest.mark.parametrize(
    "message",
    [
        CANONICAL,
        SHAPES["session paragraph then Model"],
        SHAPES["Model only final paragraph"],
        f"fix\n\nModel: {MODEL}\nModel: {MODEL}\n",
        f"fix\n\nIssue: 7\nBase-commit: abc\nModel: {MODEL}\n",
    ],
)
def test_validator_accepts_git_parseable_trailers(message: str) -> None:
    assert policy.validate_model_trailer(message) is None


@pytest.mark.parametrize(
    ("message", "needle"),
    [
        ("fix\n\nbody\n", "no 'Model: <exact model id>' trailer"),
        ("", "no 'Model: <exact model id>' trailer"),
        (SHAPES["split Model then session"], "separated from the end"),
        (SHAPES["contiguous Model last"], "not a git trailer block"),
        (f"fix\n\nModel: {MODEL}\nThanks!\n", "not a git trailer block"),
        ("fix\n\nModel: a-1\nModel: b-2\n", "ambiguous 'Model:' trailers"),
    ],
)
def test_validator_fails_closed_with_actionable_message(message: str, needle: str) -> None:
    problem = policy.validate_model_trailer(message)
    assert problem is not None and needle in problem


def _run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=cwd, text=True, capture_output=True, check=False,
    )  # fmt: skip


def test_cli_message_file_and_stdin(tmp_path: Path) -> None:
    good = tmp_path / "good.txt"
    good.write_text(CANONICAL, encoding="utf-8")
    assert _run_cli("--message-file", str(good), cwd=tmp_path).returncode == 0
    bad = tmp_path / "bad.txt"
    bad.write_text(SHAPES["split Model then session"], encoding="utf-8")
    failed = _run_cli("--message-file", str(bad), cwd=tmp_path)
    assert failed.returncode == 1 and "separated from the end" in failed.stderr


def test_cli_range_validates_each_non_merge_commit(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    git("commit", "-q", "--allow-empty", "-m", f"base\n\nModel: {MODEL}")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", f"good\n\nModel: {MODEL}")
    (tmp_path / "a.txt").write_text("b\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "bad repair\n\nno trailer here")
    failed = _run_cli("--range", "HEAD~2..HEAD", cwd=tmp_path)
    assert failed.returncode == 1
    assert "no 'Model: <exact model id>' trailer" in failed.stderr
    git("commit", "-q", "--amend", "-m", f"bad repair\n\nModel: {MODEL}")
    assert _run_cli("--range", "HEAD~2..HEAD", cwd=tmp_path).returncode == 0


class World:
    """GitHub reads for one PR head, shaped like the review-gate tests."""

    def __init__(self, message: str) -> None:
        self.paths: dict[str, object] = {
            f"commits/{HEAD}": {
                "sha": HEAD,
                "parents": [{"sha": FIRST}],
                "commit": {"message": message},
            }
        }

    def fetch(self, path: str) -> object:
        return self.paths.get(path)


def _author(model: str, head: str) -> str:
    return policy.agent_model_author_marker(pr=PR, head=head, model=model, agent="40")


def _reviewed(model: str) -> str:
    return policy.reviewer_model_marker(pr=PR, head=HEAD, reviewer_model=model, reviewer_agent="17")


@pytest.mark.parametrize(
    "message",
    [
        SHAPES["contiguous Model last"],
        SHAPES["split Model then session"],
        SHAPES["session paragraph then Model"],
    ],
)
def test_exclusion_reads_the_head_author_from_every_shape(message: str) -> None:
    found = exclusion.resolve(
        World(message).fetch, pr=PR, head=HEAD, base_branch="main", comments=[]
    )
    assert found.source == "trailer"
    assert found.excluded == (MODEL,)
    verdict = policy.evaluate_review_eligibility(
        [_reviewed(MODEL)], pr=PR, head=HEAD, excluded=found.excluded
    )
    assert verdict.status == "self-review" and not verdict.eligible
    other = policy.evaluate_review_eligibility(
        [_reviewed("zai/glm-4.6")], pr=PR, head=HEAD, excluded=found.excluded
    )
    assert other.eligible


def test_exclusion_missing_trailer_is_unattributable_and_counts_any_approval() -> None:
    comments = [_author("zai/glm-4.6", FIRST)]
    found = exclusion.resolve(
        World("repair\n\nno trailer\n").fetch,
        pr=PR,
        head=HEAD,
        base_branch="main",
        comments=comments,
    )
    assert found.source == "unattributable"
    assert found.excluded == ("zai+glm-4.6",)
    assert "cannot be resolved" in found.describe()
    # Owner ruling 2026-12-15: the resolver still reports the earlier author
    # for selection-time avoidance, but the gate counts any recorded approval
    # by attestation -- neither model is proven the head author.
    for reviewer in ("zai/glm-4.6", "mistral/devstral-2"):
        verdict = policy.evaluate_review_eligibility(
            [*comments, _reviewed(reviewer)],
            pr=PR,
            head=HEAD,
            approvers={"17"},
            excluded=found.excluded,
            author_unresolved=True,
        )
        assert verdict.status == "eligible" and verdict.eligible
        assert verdict.author_unresolved and verdict.author_models == ()


def test_writers_emit_a_model_trailer_on_every_advance_commit() -> None:
    primitives = primitives_text(SCRIPTS / "free-model-factory-worker-primitives.sh")
    assert primitives.count('-m "Model: ${RUNTIME_MODEL}"') == 2
    for name in ("nvidia-factory-worker.sh", "omniroute-factory-worker.sh"):
        assert (SCRIPTS / name).read_text().count('-m "Model: ${MODEL}"') == 2, name
    checkpoint = (SCRIPTS / "factory-work-checkpoint.sh").read_text()
    assert "Base-commit: %s\\nModel: %s\\n" in checkpoint


def test_validator_runs_in_the_hook_and_in_ci() -> None:
    commit_msg = (ROOT / ".githooks" / "commit-msg").read_text()
    assert "check-model-trailer.py" in commit_msg
    assert "--message-file" in commit_msg
    prepare = (ROOT / ".githooks" / "prepare-commit-msg").read_text()
    assert "OPENCODE_MODEL" in prepare and "interpret-trailers" in prepare
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "check-model-trailer.py" in ci and "--range" in ci
    assert (SCRIPTS / "check-model-trailer.py").exists()
    overlay = (ROOT / "factory" / "install" / "overlay-paths.txt").read_text()
    assert ".github/scripts/check-model-trailer.py" in overlay or ".github/scripts/" in overlay
