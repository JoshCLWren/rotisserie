"""Choose a complete source for retry history before the dispatcher ranks work."""

import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import factory_attempt_history_store as snapshots
import factory_gh_budget
import factory_recorded_comments as recorded
from factory_attempt_history import Comment, read_comment_history

ROLLOUT = "FACTORY_RECORDED_RETRY_HISTORY"


class RetryHistoryUnavailable(RuntimeError):
    """No authoritative retry evidence; trying subsequent workers cannot help."""

    pass_level = True


def load(
    repo: str, now: int, *, target: int | None, reset_seconds: int,
    gh_json: Callable[[list[str]], object],
    recorded_pages: Callable[[str, int | None, int, int, int], list[list[Comment]]],
) -> list[Comment]:
    """Use verified recorded history only on opt-in, otherwise retain the live path."""
    if target is not None and target <= 0:
        raise ValueError("target_pr must be a positive PR number")

    cache = os.environ.get("FACTORY_ATTEMPT_HISTORY_CACHE")
    scope = f"{repo}:pr:{target}" if target is not None else repo
    start = max(0, now - reset_seconds)

    def read(source: str) -> list[Comment]:
        shared = (
            snapshots.for_repo(repo, reset_seconds=reset_seconds, source=source)
            if cache and target is None else None
        )

        def fetch_pages(epoch: int) -> tuple[list[Comment], int]:
            # Round down across dispatchers, not up to a potentially missing interval.
            since = epoch - epoch % 60
            if source == "recorded":
                pages: object = recorded_pages(repo, target, since, start, now)
            else:
                stamp = datetime.fromtimestamp(since, UTC).isoformat().replace("+00:00", "Z")
                path = f"issues/{target}/comments" if target is not None else "issues/comments"
                try:
                    pages = gh_json(
                        ["api", "--paginate", "--slurp", f"repos/{repo}/{path}?since={stamp}&per_page=100"]
                    )
                except json.JSONDecodeError as exc:
                    raise RuntimeError("GitHub retry history returned malformed JSON") from exc
            if (
                not isinstance(pages, list) or not pages
                or any(not isinstance(page, list) for page in pages)
                or any(not isinstance(comment, dict) for page in pages for comment in page)
            ):
                raise RuntimeError("retry history pagination returned an invalid response")
            return [comment for page in pages for comment in page], len(pages)

        # Do not use a partial live delta to fill gaps in an unrelated recorded cache.
        cache_path = Path(cache if source == "recorded" else f"{cache}.github") if cache else None
        return read_comment_history(
            now_epoch=now, reset_seconds=reset_seconds, scope=f"{scope}:{source}",
            cache_path=cache_path, fetch_pages=fetch_pages, shared=shared,
        )

    try:
        if os.environ.get(ROLLOUT) == "1":
            if reset_seconds > recorded.RETENTION_SECONDS:
                raise RetryHistoryUnavailable("retry window exceeds webhook retention")
            try:
                return read("recorded")
            except recorded.CoverageUnavailable as exc:
                print(f"[factory-controller] {exc}; using live GitHub history", file=sys.stderr)
                try:
                    return read("github")
                except factory_gh_budget.GitHubBudgetRefused:
                    raise
                except RuntimeError as fallback:
                    raise RetryHistoryUnavailable(f"{exc}; {fallback}") from fallback
        return read("github")
    except (factory_gh_budget.GitHubBudgetRefused, RetryHistoryUnavailable):
        raise
    except RuntimeError as exc:
        raise RetryHistoryUnavailable(str(exc)) from exc
