#!/usr/bin/env python3
"""Deterministically reconcile merged pull requests into the release ledger."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_GITHUB_API_BASE = "https://api.github.com"
_RATE_LIMIT_PATTERN = re.compile(
    r"Too Many Requests|status.?429|HTTP.?429|rate.?limit",
    re.IGNORECASE,
)
_CONFLICT_PATTERN = re.compile(r"HTTP 409", re.IGNORECASE)


@dataclass(frozen=True)
class Source:
    """Exact merged pull-request identity."""

    number: int
    merged_at: str
    merge_commit_sha: str
    title: str


@dataclass(frozen=True)
class CheckResult:
    """Durable release-ledger lookup result."""

    exists: bool
    release: dict[str, object] | None


class SourceConflictError(RuntimeError):
    """Raised when the ledger reports conflicting source provenance."""


def _repository_parts(repository: str) -> tuple[str, str]:
    parts = repository.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError("repository must use owner/name form")
    return (
        urllib.parse.quote(parts[0], safe=""),
        urllib.parse.quote(parts[1], safe=""),
    )


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(UTC)


def _github_request(url: str) -> object:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "rotisserie-release-reconcile",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.getenv("GH_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise RuntimeError(
            f"GitHub API returned HTTP {exc.code}: {detail[:1000]}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API request failed: {exc.reason}") from exc


def _source_from_pull(item: object) -> Source | None:
    if not isinstance(item, dict):
        return None
    number = item.get("number")
    merged_at = item.get("merged_at")
    merge_sha = item.get("merge_commit_sha")
    title = item.get("title")
    if (
        isinstance(number, int)
        and isinstance(merged_at, str)
        and isinstance(merge_sha, str)
        and isinstance(title, str)
    ):
        return Source(
            number=number,
            merged_at=merged_at,
            merge_commit_sha=merge_sha,
            title=title,
        )
    return None


def _fetch_one(repository: str, number: int) -> Source:
    owner, name = _repository_parts(repository)
    result = _github_request(
        f"{_GITHUB_API_BASE}/repos/{owner}/{name}/pulls/{number}"
    )
    source = _source_from_pull(result)
    if source is None:
        raise RuntimeError(f"PR #{number} is not merged to main")
    if isinstance(result, dict):
        base = result.get("base")
        if isinstance(base, dict) and base.get("ref") != "main":
            raise RuntimeError(f"PR #{number} was not merged to main")
    return source


def _discover(
    repository: str,
    *,
    limit: int,
    since: str | None,
) -> list[Source]:
    if limit < 1:
        raise ValueError("limit must be positive")
    since_dt = _parse_timestamp(since) if since else None
    owner, name = _repository_parts(repository)
    merged: list[Source] = []
    page = 1
    while page <= 100:
        query = urllib.parse.urlencode(
            {
                "state": "closed",
                "base": "main",
                "sort": "updated",
                "direction": "desc",
                "per_page": 100,
                "page": page,
            }
        )
        result = _github_request(
            f"{_GITHUB_API_BASE}/repos/{owner}/{name}/pulls?{query}"
        )
        if not isinstance(result, list):
            raise RuntimeError("GitHub pulls response must be a list")
        if not result:
            break

        last_updated: datetime | None = None
        for item in result:
            source = _source_from_pull(item)
            if source is not None:
                merged_dt = _parse_timestamp(source.merged_at)
                if since_dt is None or merged_dt > since_dt:
                    merged.append(source)
            if isinstance(item, dict) and isinstance(item.get("updated_at"), str):
                last_updated = _parse_timestamp(str(item["updated_at"]))

        merged.sort(key=lambda item: _parse_timestamp(item.merged_at), reverse=True)
        if since_dt is not None:
            if last_updated is not None and last_updated <= since_dt:
                break
        elif len(merged) >= limit and last_updated is not None:
            cutoff = _parse_timestamp(merged[limit - 1].merged_at)
            if last_updated <= cutoff:
                break

        if len(result) < 100:
            break
        page += 1

    if page > 100:
        raise RuntimeError("GitHub pull pagination exceeded safety bound")
    merged.sort(key=lambda item: _parse_timestamp(item.merged_at))
    if since_dt is not None:
        return merged
    return merged[-limit:]


def _run_helper(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/release_writer.py", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def _check_source(repository: str, source: Source) -> CheckResult:
    result = _run_helper(
        (
            "check",
            repository,
            str(source.number),
            source.merge_commit_sha,
        )
    )
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stdout, result.stderr) if part)
        if _CONFLICT_PATTERN.search(detail):
            raise SourceConflictError(detail.strip())
        raise RuntimeError(
            f"release-ledger check failed for PR #{source.number}: {detail.strip()}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"release-ledger check returned invalid JSON for PR #{source.number}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError("release-ledger check response must be an object")
    release = payload.get("release")
    return CheckResult(
        exists=payload.get("exists") is True,
        release=release if isinstance(release, dict) else None,
    )


def _outcome_from_release(release: dict[str, object] | None) -> str:
    staged = bool(os.getenv("RELEASE_WRITER_STAGE_FILE"))
    internal = release is not None and release.get("visibility") == "internal"
    if staged:
        return "staged_internal" if internal else "staged_public"
    return "newly_skipped_internal" if internal else "newly_published"


def _result(source: Source, status: str, **extra: object) -> dict[str, object]:
    return {"pr": source.number, "status": status, **extra, "merge_sha": source.merge_commit_sha}


def _batch_prompt(repository: str, sources: Sequence[Source]) -> str:
    listing = "\n".join(
        f"- #{s.number} ({s.title}), merge_sha={s.merge_commit_sha}, merged_at={s.merged_at}"
        for s in sources
    )
    if os.getenv("RELEASE_WRITER_STAGE_FILE"):
        outcome = "stage exactly one validated public release or internal skip for it"
        closing = "Staging is NOT durable publication: the trusted job validates each candidate."
    else:
        outcome = "create exactly one durable outcome: publish public or record an internal skip"
        closing = "Every listed PR must have exactly one durable outcome."
    return (
        f"Process these {len(sources)} merged PR(s) in {repository}, in this exact order, "
        f"in this one session:\n{listing}\nFor each listed PR, in order:\n"
        "1. Check its exact source first. If it already exists, move on to the next listed PR.\n"
        f"2. If it is missing, inspect it with release_writer.py and {outcome}.\n"
        "3. Run the exact check again before moving to the next listed PR.\n"
        "If any exact check reports a source conflict, stop immediately: do not process later "
        "PRs and never overwrite the conflicting source. Do not process any PR that is not "
        f"listed above, and do not substitute a different source identity. {closing}"
    )


def _run_batch_model(
    repository: str,
    sources: Sequence[Source],
    model: str,
) -> subprocess.CompletedProcess[str]:
    command = [
        "opencode", "run", "-m", model, "--agent", "release-writer", "--auto",
        "--title", f"Release writer batch ({len(sources)} PRs)", _batch_prompt(repository, sources),
    ]
    result = subprocess.run(  # OpenCode 2 rejects `opencode run --dir`.
        command, check=False, capture_output=True, text=True,
        cwd=os.getenv("GITHUB_WORKSPACE", os.getcwd()),
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    if output:
        print(output)
    return result


def _model_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.splitlines() if item.strip()]


def _process_missing_batch(
    repository: str,
    missing: Sequence[tuple[int, Source]],
    models: Sequence[str],
    results: dict[int, dict[str, object]],
) -> int | None:
    """One batched pass over the missing sources; returns a conflict index.

    The controller re-checks each exact source after the pass, so a durable
    record decides per-PR success. A follow-up model re-lists only sources
    still missing; anything merged mid-pass is re-derived by the next drain.
    """
    remaining = list(missing)
    if not remaining:
        return None
    if not models:
        for index, source in remaining:
            results[index] = _result(source, "failed", reason="no healthy models available")
        return None
    false_green: list[str] = []
    rate_limited: list[str] = []
    for model in models:
        print(f"::notice::Reconciling {len(remaining)} PR(s) in one batch run with {model}")
        attempt = _run_batch_model(repository, [s for _i, s in remaining], model)
        still_missing: list[tuple[int, Source]] = []
        for index, source in remaining:
            try:
                after = _check_source(repository, source)
            except SourceConflictError as exc:
                results[index] = _result(source, "conflict", reason=str(exc))
                return index
            except RuntimeError as exc:
                results[index] = _result(source, "failed", reason=str(exc))
                continue
            if after.exists:
                results[index] = _result(source, _outcome_from_release(after.release), model=model)
            else:
                still_missing.append((index, source))
        remaining = still_missing
        if not remaining:
            return None
        combined = "\n".join(p for p in (attempt.stdout, attempt.stderr) if p)
        if attempt.returncode == 0:
            false_green.append(model)
            print(f"::warning::Model {model} exited 0 with {len(remaining)} PR(s) still missing.")
            continue
        if _RATE_LIMIT_PATTERN.search(combined):
            rate_limited.append(model)
            print(f"::warning::Model {model} was rate-limited; trying the next model.")
            continue
        reason = f"release writer exited {attempt.returncode} without a durable source record"
        for index, source in remaining:
            results[index] = _result(source, "failed", reason=reason, model=model)
        return None
    parts = [f"false-green models: {', '.join(false_green)}"] if false_green else []
    if rate_limited:
        parts.append(f"rate-limited models: {', '.join(rate_limited)}")
    reason = "; ".join(parts) or "all model attempts were exhausted"
    for index, source in remaining:
        results[index] = _result(source, "failed", reason=reason)
    return None


def _summary(
    repository: str,
    results: Sequence[dict[str, object]],
    *,
    conflict: bool,
    unexamined: int,
) -> dict[str, object]:
    statuses = [str(item.get("status", "")) for item in results]
    failures = statuses.count("failed")
    conflicts = statuses.count("conflict")
    return {
        "repository": repository,
        "total_merged_prs_examined": len(results),
        "already_present": statuses.count("already_present"),
        "newly_published": statuses.count("newly_published"),
        "newly_skipped_internal": statuses.count("newly_skipped_internal"),
        "staged_public": statuses.count("staged_public"),
        "staged_internal": statuses.count("staged_internal"),
        "conflicts": conflicts,
        "failures": failures,
        "still_missing": failures,
        "stopped_on_conflict": conflict,
        "unexamined_after_conflict": unexamined,
        "results": list(results),
    }


def _write_summary(
    summary: dict[str, object],
    json_path: str | None,
    markdown_path: str | None,
) -> None:
    rendered = json.dumps(summary, indent=2, sort_keys=True)
    print(rendered)
    if json_path:
        Path(json_path).write_text(rendered + "\n", encoding="utf-8")
    if markdown_path:
        lines = [
            "## Release reconciliation",
            "",
            f"- Examined: {summary['total_merged_prs_examined']}",
            f"- Already present: {summary['already_present']}",
            f"- Newly published: {summary['newly_published']}",
            f"- Newly skipped/internal: {summary['newly_skipped_internal']}",
            f"- Staged public (not yet durable): {summary['staged_public']}",
            f"- Staged internal (not yet durable): {summary['staged_internal']}",
            f"- Conflicts: {summary['conflicts']}",
            f"- Failures: {summary['failures']}",
            f"- Still missing: {summary['still_missing']}",
        ]
        unexamined = int(summary["unexamined_after_conflict"])
        if unexamined:
            lines.append(f"- Unexamined after conflict: {unexamined}")
        Path(markdown_path).write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
        )


def reconcile(
    repository: str,
    sources: Sequence[Source],
    models: Sequence[str],
) -> tuple[list[dict[str, object]], bool, int]:
    """Reconcile one drain as one batched run; conflicts stop later sources.

    Ledger ``exists`` short-circuits idempotent re-runs; only missing
    sources reach the model, and every source after a conflict is left
    unexamined for the next drain to re-derive.
    """
    results: dict[int, dict[str, object]] = {}
    missing: list[tuple[int, Source]] = []
    conflict_index: int | None = None
    for index, source in enumerate(sources):
        try:
            before = _check_source(repository, source)
        except SourceConflictError as exc:
            results[index] = _result(source, "conflict", reason=str(exc))
            conflict_index = index
            break
        except RuntimeError as exc:
            results[index] = _result(source, "failed", reason=str(exc))
            continue
        if before.exists:
            results[index] = _result(source, "already_present")
        else:
            missing.append((index, source))
    batch_conflict = _process_missing_batch(repository, missing, models, results)
    if batch_conflict is not None and (conflict_index is None or batch_conflict < conflict_index):
        conflict_index = batch_conflict
    ordered = [results[index] for index in sorted(results)]
    return ordered, conflict_index is not None, len(sources) - len(ordered)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--repository",
        default=os.getenv("GITHUB_REPOSITORY", ""),
    )
    parser.add_argument("--pr", type=int)
    parser.add_argument("--since")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--models",
        default=os.getenv("RELEASE_WRITER_MODELS", ""),
    )
    parser.add_argument("--summary-json")
    parser.add_argument("--summary-markdown")
    return parser


def main() -> int:
    """Run deterministic release reconciliation."""
    args = _parser().parse_args()
    if not args.repository:
        raise SystemExit("--repository or GITHUB_REPOSITORY is required")
    if args.pr is not None and args.since is not None:
        raise SystemExit("--pr and --since are mutually exclusive")
    try:
        if args.pr is not None:
            sources = [_fetch_one(args.repository, args.pr)]
        else:
            sources = _discover(
                args.repository,
                limit=args.limit,
                since=args.since,
            )
        results, conflict, unexamined = reconcile(
            args.repository,
            sources,
            _model_list(args.models),
        )
    except (RuntimeError, ValueError) as exc:
        print(f"release reconciliation failed: {exc}", file=sys.stderr)
        return 1

    summary = _summary(
        args.repository,
        results,
        conflict=conflict,
        unexamined=unexamined,
    )
    _write_summary(summary, args.summary_json, args.summary_markdown)
    return 1 if summary["conflicts"] or summary["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
