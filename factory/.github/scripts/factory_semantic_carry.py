#!/usr/bin/env python3
"""Carry a factory semantic approval across a pure sync/rebase head by patch identity.

A sync that moves the head without changing the PR's own patch would
otherwise discard the approval and re-review a byte-identical patch. The
approval instead carries when the patch identity at both heads matches
(``factory_outside_approval.patch_identity``: ``git patch-id --stable`` plus
a whitespace-exact digest, so indentation-only edits still change it) and
every safeguard holds. Any doubt fails closed: no computed diff, no carry.

Safeguards (issue #520), defined operationally from diff paths:

- Execution context: a base-side change since the approved head branched
  voids the carry when its path is a dependency manifest/lockfile, a
  top-level ``config/``/``.config/`` file, a CI workflow/action file, a
  root-level build/config file, or any path the reviewed patch changes.
- Conflict resolution: at a merge tip, every reviewed path's blob must be
  byte-identical to one parent's blob; matching neither is a new change.
  Conflict markers left in the patch also void.
- A later ``repair``/``reject`` verdict for the same PR vetoes the approval.
- Producer/approver separation is not re-decided here: callers still run
  the exact-head contributor and cross-model gates, and CI still runs on
  the actual (new) head.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import factory_outside_approval as outside
import factory_review_exclusion as exclusion
import factory_review_policy as policy

Fetch = Callable[[str], object]
DiffFetch = Callable[[str], str | None]
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_RESOLUTION_PATHS = 64
STAGE_LABELS = frozenset(
    {
        "factory:building",
        "factory:review",
        "factory:changes-requested",
        "factory:ci",
        "factory:ready",
        "factory:blocked",
        "factory:parked",
    }
)
# Dependency manifests and lockfiles, by lowercased basename at any depth.
DEPENDENCY_BASENAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "yarn.lock",
        "bun.lockb",
        "requirements.txt",
        "pyproject.toml",
        "pipfile",
        "pipfile.lock",
        "poetry.lock",
        "uv.lock",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "gemfile",
        "gemfile.lock",
        "composer.json",
        "composer.lock",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
    }
)
DEPENDENCY_SUFFIXES = (".csproj", ".fsproj", ".vcxproj")
# Root-level build/config basenames (matched against the lowercased basename).
ROOT_CONTEXT_BASENAMES = frozenset({"makefile", "vercel.json", "tox.ini", "setup.cfg"})
CONTEXT_TOP_DIRS = frozenset({"config", ".config"})
CONFLICT_MARKERS = ("<<<<<<<", ">>>>>>>", "|||||||")
VETO_VERDICTS = frozenset({"repair", "reject"})


@dataclass(frozen=True)
class Resolution:
    path: str
    result: str | None
    parents: tuple[str | None, ...]


@dataclass(frozen=True)
class CarryDecision:
    carried: bool
    reason: str
    patch_id: str = ""


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _safe(call: Callable[[str], Any], path: str) -> Any:
    try:
        return call(path)
    except Exception:  # noqa: BLE001 - a failed read carries nothing
        return None


def changed_paths(diff: str) -> tuple[str, ...] | None:
    """Paths a unified diff changes, or ``None`` when they cannot be determined.

    Only the ``---``/``+++`` headers of each file section count, so added
    content that merely looks like a header cannot invent a path. Quoted
    paths fail closed: the caller then carries nothing.
    """
    if not diff or not diff.strip():
        return None
    paths: list[str] = []
    seen: set[str] = set()
    sections = 0
    in_header = False

    def take(raw: str, prefix: str) -> bool:
        target = raw.split("\t", 1)[0].strip()
        if target == "/dev/null":
            return True
        if target.startswith('"') or not target.startswith(prefix):
            return False
        path = target[len(prefix) :]
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
        return True

    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            sections += 1
            in_header = True
        elif in_header and line.startswith("--- "):
            if not take(line[4:], "a/"):
                return None
        elif in_header and line.startswith("+++ "):
            if not take(line[4:], "b/"):
                return None
        elif line.startswith("@@"):
            in_header = False
    return tuple(paths) if sections and paths else None


def is_execution_context_path(path: str, reviewed_paths: frozenset[str]) -> bool:
    """Whether a base-side changed path alters the reviewed code's execution context."""
    normalized = path[2:] if path.startswith("./") else path
    if normalized in reviewed_paths:
        return True
    parts = normalized.split("/")
    base = parts[-1].lower()
    if base in DEPENDENCY_BASENAMES or base.endswith(DEPENDENCY_SUFFIXES):
        return True
    if base.startswith("requirements-") and base.endswith((".txt", ".in")):
        return True
    if base == ".env" or base.startswith(".env."):
        return True
    if parts[0] in CONTEXT_TOP_DIRS:
        return True
    if parts[0] == ".github" and len(parts) > 1 and parts[1] in {"workflows", "actions"}:
        return True
    if len(parts) > 1:
        return False
    return (
        base in ROOT_CONTEXT_BASENAMES
        or base.startswith("dockerfile")
        or base.startswith("docker-compose")
        or (base.startswith("tsconfig") and base.endswith(".json"))
        or base.endswith((".toml", ".ini", ".cfg"))
    )


def has_conflict_markers(diff: str) -> bool:
    """Whether a changed line carries a merge-conflict marker."""
    return any(
        len(line) > 1 and line[0] in "+-" and line[1:].startswith(CONFLICT_MARKERS)
        for line in diff.split("\n")
    )


def decide(
    *,
    approved_diff: str | None,
    current_diff: str | None,
    base_side_paths: Iterable[str] | None,
    resolutions: Iterable[Resolution] | None,
) -> CarryDecision:
    """Whether an approval of ``approved_diff`` carries to ``current_diff``.

    ``base_side_paths`` are the paths the base branch changed since the
    approved head branched; ``resolutions`` are the merge-tip resolutions
    (empty for a linear sync). ``None`` for any input fails closed.
    """
    approved = outside.patch_identity(approved_diff or "")
    current = outside.patch_identity(current_diff or "")
    if approved is None or current is None:
        return CarryDecision(False, "patch identity could not be computed for both heads")
    if approved != current:
        return CarryDecision(False, "the patch changed since the approval")
    reviewed = changed_paths(current_diff or "")
    if reviewed is None:
        return CarryDecision(False, "the current patch's paths could not be determined")
    if has_conflict_markers(current_diff or ""):
        return CarryDecision(False, "the current patch contains conflict markers")
    if resolutions is None:
        return CarryDecision(False, "merge resolution could not be determined")
    for resolution in resolutions:
        if resolution.result not in resolution.parents:
            return CarryDecision(False, f"substantive conflict resolution in {resolution.path}")
    if base_side_paths is None:
        return CarryDecision(False, "base-side changes since the approval are unknown")
    reviewed_set = frozenset(reviewed)
    for path in base_side_paths:
        if is_execution_context_path(path, reviewed_set):
            return CarryDecision(False, f"execution-context path changed by the sync: {path}")
    return CarryDecision(
        True, f"carried across a pure sync: patch-id {current[0]} unchanged", current[0]
    )


def _parsed_markers(bodies: list[str]) -> list[tuple[int, dict[str, str]]]:
    parsed: list[tuple[int, dict[str, str]]] = []
    for index, body in enumerate(bodies):
        first_line = body.splitlines()[0] if body else ""
        marker = policy.parse_review_marker(first_line)
        if marker:
            parsed.append((index, marker))
    return parsed


def _diff_for(diff_fetch: DiffFetch, base_branch: str, head: str) -> str | None:
    diff = _safe(diff_fetch, f"compare/{base_branch}...{head}")
    return diff if isinstance(diff, str) and diff.strip() else None


def _base_side_paths(fetch: Fetch, base_branch: str, old_head: str) -> tuple[str, ...] | None:
    payload = _safe(fetch, f"compare/{old_head}...{base_branch}")
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        return None
    files = payload["files"]
    if len(files) >= exclusion.MAX_BASE_MERGE_FILES:
        return None
    paths: list[str] = []
    for raw in files:
        row = _obj(raw)
        for key in ("filename", "previous_filename"):
            value = row.get(key)
            if value:
                paths.append(str(value))
            elif key == "filename":
                return None
    return tuple(paths)


def _blob_token(fetch: Fetch, path: str, ref: str) -> str | None:
    payload = _safe(fetch, f"contents/{quote(path, safe='/')}?ref={ref}")
    sha = _obj(payload).get("sha")
    return str(sha) if isinstance(sha, str) and sha else None


def _resolutions(
    fetch: Fetch, new_head: str, reviewed: tuple[str, ...]
) -> tuple[Resolution, ...] | None:
    """Merge-tip resolutions for the reviewed paths; ``None`` fails closed."""
    if len(reviewed) > MAX_RESOLUTION_PATHS:
        return None
    commit = _obj(_safe(fetch, f"commits/{new_head}"))
    if str(commit.get("sha") or "") != new_head:
        return None
    parents = [str(_obj(raw).get("sha") or "") for raw in _rows(commit.get("parents"))]
    if not all(HEAD_RE.fullmatch(sha) for sha in parents):
        return None
    if len(parents) == 1:
        return ()
    if len(parents) != 2:
        return None
    return tuple(
        Resolution(
            path,
            _blob_token(fetch, path, new_head),
            (_blob_token(fetch, path, parents[0]), _blob_token(fetch, path, parents[1])),
        )
        for path in reviewed
    )


def carried_approvers(
    comments: Iterable[str],
    *,
    pr: int,
    head: str,
    base_branch: str,
    fetch: Fetch,
    diff_fetch: DiffFetch,
) -> set[str]:
    """Reviewers whose approval of an older head carries to ``head``.

    ``comments`` are trusted bodies in posted order; a later repair/reject
    verdict vetoes an earlier approval. Exact-head approvals are skipped.
    """
    if not HEAD_RE.fullmatch(head) or not base_branch:
        return set()
    bodies = [str(body or "") for body in comments]
    parsed = [(i, m) for i, m in _parsed_markers(bodies) if int(m["pr"]) == pr]
    vetoes = [i for i, m in parsed if m["verdict"] in VETO_VERDICTS]
    current_diff = _diff_for(diff_fetch, base_branch, head)
    if current_diff is None:
        return set()
    reviewed = changed_paths(current_diff)
    if reviewed is None:
        return set()
    current_identity = outside.patch_identity(current_diff)
    base_paths_cache: dict[str, tuple[str, ...] | None] = {}
    carried: set[str] = set()
    for index, marker in reversed(parsed):
        if marker["verdict"] != "approve" or marker["head"] == head:
            continue
        if marker["reviewer"] in carried or any(veto > index for veto in vetoes):
            continue
        old_head = marker["head"]
        old_diff = _diff_for(diff_fetch, base_branch, old_head)
        if old_diff is None or outside.patch_identity(old_diff) != current_identity:
            continue
        if old_head not in base_paths_cache:
            base_paths_cache[old_head] = _base_side_paths(fetch, base_branch, old_head)
        decision = decide(
            approved_diff=old_diff,
            current_diff=current_diff,
            base_side_paths=base_paths_cache[old_head],
            resolutions=_resolutions(fetch, head, reviewed),
        )
        if decision.carried:
            carried.add(marker["reviewer"])
    return carried


def _gh_api(repo: str, path: str, *extra: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["gh", "api", *extra, f"repos/{repo}/{path}"],
        input=input_text,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return proc.stdout


def _gh_fetch(repo: str) -> Fetch:
    return lambda path: json.loads(_gh_api(repo, path) or "null")


def _gh_diff_fetch(repo: str) -> DiffFetch:
    return lambda path: _gh_api(repo, path, "-H", "Accept: application/vnd.github.diff")


def approvers(comments: Iterable[str], *, pr: int, head: str, repo: str) -> set[str]:
    """Exact-head semantic approvers, plus any carried across a pure sync head."""
    bodies = [str(body or "") for body in comments]
    exact = policy.current_head_approvers(bodies, pr=pr, head=head)
    if exact or not repo:
        return exact
    parsed = [(i, m) for i, m in _parsed_markers(bodies) if int(m["pr"]) == pr]
    if not any(m["verdict"] == "approve" and m["head"] != head for _i, m in parsed):
        return exact
    fetch = _gh_fetch(repo)
    pull = _obj(_safe(fetch, f"pulls/{pr}"))
    base_branch = str(_obj(pull.get("base")).get("ref") or "")
    if (
        pull.get("state") != "open"
        or pull.get("draft")
        or str(_obj(pull.get("head")).get("sha") or "") != head
        or not base_branch
    ):
        return exact
    return exact | carried_approvers(
        bodies,
        pr=pr,
        head=head,
        base_branch=base_branch,
        fetch=fetch,
        diff_fetch=_gh_diff_fetch(repo),
    )


def _put_labels(repo: str, pr: int, labels: list[str]) -> None:
    _gh_api(
        repo,
        f"issues/{pr}/labels",
        "--method",
        "PUT",
        "--input",
        "-",
        "--silent",
        input_text=json.dumps({"labels": labels}),
    )


def reconcile(
    repo: str,
    pr: int,
    *,
    fetch: Fetch | None = None,
    diff_fetch: DiffFetch | None = None,
    put_labels: Callable[[str, int, list[str]], None] | None = None,
) -> dict[str, object]:
    """Mint ``factory:approved`` (park at ``factory:ci``) for a carried approval.

    Only the post-sync ``factory:review`` stage is rewritten; any other
    stage, a manual-only PR, or an ``agent:`` hold is left untouched.
    """
    read = fetch or _gh_fetch(repo)
    pull = _obj(_safe(read, f"pulls/{pr}"))
    head = str(_obj(pull.get("head")).get("sha") or "")
    labels = {
        str(row.get("name"))
        for row in _rows(pull.get("labels"))
        if isinstance(row, dict) and row.get("name")
    }
    base_branch = str(_obj(pull.get("base")).get("ref") or "")
    body = str(pull.get("body") or "")
    if (
        pull.get("state") != "open"
        or pull.get("draft")
        or not HEAD_RE.fullmatch(head)
        or not base_branch
        or "factory" not in labels
        or any(label.startswith("agent:") for label in labels)
        or outside.MANUAL_ONLY.search(re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S))
    ):
        return {"pr": pr, "minted": False, "reason": "pull request is not carry-eligible"}
    stages = labels & STAGE_LABELS
    if stages != {"factory:review"}:
        return {"pr": pr, "minted": False, "reason": f"stage is {sorted(stages) or 'unset'}"}
    bodies = policy.trusted_comment_bodies(exclusion.comment_records(read, pr))
    carried = carried_approvers(
        bodies,
        pr=pr,
        head=head,
        base_branch=base_branch,
        fetch=read,
        diff_fetch=diff_fetch or _gh_diff_fetch(repo),
    )
    # The mint is visibility only, but never show an approval from a recorded
    # contributor: the controller's independence gate still decides merges.
    excluded = policy.recorded_pr_contributors(bodies, pr=pr)
    producer = policy.producer_worker_from_pr(
        branch=str(_obj(pull.get("head")).get("ref") or ""), body=body
    )
    if producer is not None:
        excluded.add(producer)
    carried -= excluded
    if not carried:
        return {"pr": pr, "minted": False, "reason": "no carried semantic approval"}
    next_labels = sorted((labels - {"factory:review"}) | {"factory:ci", "factory:approved"})
    (put_labels or _put_labels)(repo, pr, next_labels)
    return {"pr": pr, "minted": True, "carried": sorted(carried), "labels": next_labels}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("reconcile",))
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    print(json.dumps(reconcile(args.repo, args.pr), sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
