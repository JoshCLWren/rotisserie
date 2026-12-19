"""``baste refresh``: merge main into approved branches and regenerate the snapshot.

The stale-branch treadmill: every merge to main conflicts approved branches that
touch a shared registration file or the generated API snapshot, so each one
waits for a manual update lane. ``refresh`` predicts those conflicts in a
throwaway clone (dry run by default) and, with ``--execute``, performs the ones
it can do safely:

- clean merges are committed and pushed to the pull request's own branch;
- conflicts confined to ``--snapshot-path`` files are resolved by running the
  repository's own regenerate and check commands, never by hand-merging the
  generated file;
- anything else is skipped with its file list for a person.

It never force-pushes, never touches labels or claims, and never pushes to the
default branch. A refreshed head is a new head, so the approval on the current commit has
to be renewed afterwards.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.commands.parser_insight import _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHub, GitHubError, items, obj
from rotisserie.factory_console.service import refresh, refresh_git, sync
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console
from rotisserie.factory_console.verdicts import EXIT_CODES

READ_TIMEOUT = 60.0
DETECT_TIMEOUT = 30.0

HELP = """\
Merge main into approved pull request branches in a throwaway clone.

  baste refresh                       dry run: every open approved branch
  baste refresh 123 456               only those pull requests
  baste refresh --execute             merge, regenerate and push what is safe
  baste refresh --execute --snapshot-path frontend/src/generated/openapi.json

Dry run reports, for each approved-at-head pull request behind main: how many
commits behind, whether a trial merge conflicts, and one verdict:

  REFRESHABLE-CLEAN       merges cleanly; --execute pushes the merge
  CONFLICT-SNAPSHOT-ONLY  only generated snapshot files conflict; --execute
                          regenerates them with the repository's commands
  CONFLICT-OTHER          other files conflict; a person resolves this
  SKIP-<reason>           not a candidate: not-approved, behind-0, numeric-owner,
                          blocked, claimed, draft, fork, unknown, fetch-failed

Skipped are pull requests without a GitHub APPROVED review at the current
head (the factory:ready label alone does not count: it can predate the head),
already contain main,
are held by a numeric worker label or a local claim, or carry a
blocked/parked label. Nothing is claimed, no label is changed, and the push is
never forced: if the branch moved, the push is refused and reported.

The trial merge and any merge happen in a temporary shared clone, so the
operator's checkout is untouched. --regenerate-command and --check-command run
only in that clone, bounded by --build-timeout.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "refresh",
        help="merge main into approved branches; regenerate snapshot-only conflicts",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "pulls", nargs="*", metavar="PR", help="pull request numbers (default: every open one)"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="merge, regenerate and push what is safe (default: report only)",
    )
    parser.add_argument("--checkout", default="", help="local checkout (default: this one)")
    parser.add_argument(
        "--snapshot-path",
        action="append",
        default=[],
        metavar="PATH",
        help="generated file to regenerate instead of hand-merging (repeatable; default none)",
    )
    parser.add_argument(
        "--regenerate-command",
        default="pnpm run generate:api-contract",
        help="the repository's snapshot regenerate command (pnpm run generate:api-contract)",
    )
    parser.add_argument(
        "--check-command",
        default="pnpm run check:api-contract",
        help="the repository's snapshot drift check (pnpm run check:api-contract)",
    )
    parser.add_argument(
        "--timeout", type=float, default=120.0, help="seconds for reads and git (120)"
    )
    parser.add_argument(
        "--build-timeout",
        type=float,
        default=1800.0,
        help="seconds for regeneration and its check (1800)",
    )
    _common(parser)


def _numbers(values: list[str]) -> tuple[int, ...]:
    found: list[int] = []
    for value in values:
        text = value.removeprefix("pr:")
        if not text.isdigit() or int(text) < 1:
            raise UsageError(f"pull requests are numbers: {value!r} is not one")
        found.append(int(text))
    return tuple(dict.fromkeys(found))


def _checkout(context: Context, explicit: str) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_dir():
            raise UsageError(f"--checkout {explicit} is not a directory")
        return path
    budget = refresh_git.Budget(DETECT_TIMEOUT)
    found = refresh_git.detect_checkout(Path.cwd(), context.repo, budget=budget)
    if found is None:
        raise UsageError(f"Run refresh from a checkout of {context.repo}, or pass --checkout PATH.")
    return found


def _reviews(github: GitHub, number: int) -> tuple[refresh.Review, ...]:
    rows = items(github.repo_api(f"pulls/{number}/reviews?per_page=100"))
    return refresh.parse_reviews(rows)


def _compare_behind(github: GitHub, main: str, head: str) -> int | None:
    value = obj(github.repo_api(f"compare/{main}...{head}")).get("behind_by")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _skip(pull: refresh.Pull, code: str, reason: str, *, behind: int | None = None) -> refresh.Plan:
    return refresh.Plan(
        pr=pull.number,
        title=pull.title,
        head=pull.head,
        branch=pull.branch,
        behind=behind,
        verdict="SKIP-" + code,
        reason=reason,
    )


def _plan_one(
    context: Context,
    repo: Path,
    pull: refresh.Pull,
    main: str,
    snapshot_paths: tuple[str, ...],
    budget: refresh_git.Budget,
) -> refresh.Plan:
    reason = refresh.holds(pull)
    if reason:
        return refresh.plan(pull, behind=None, conflicts=None, reason=reason)
    # Approval on the current commit is always re-read: neither the factory:ready label
    # nor a row-level reviewDecision is tied to this head SHA here.
    try:
        reviews = _reviews(context.github, pull.number)
    except GitHubError as exc:
        return _skip(pull, "unknown", f"reviews unreadable: {exc}")
    if not refresh.approved_at_head(reviews, pull.head):
        return _skip(pull, "not-approved", "no approval at the current head")
    pull = replace(pull, approved=True, ready=False)
    local = refresh_git.object_exists(repo, pull.head, budget=budget)
    try:
        behind = (
            refresh_git.behind_count(repo, pull.head, main, budget=budget)
            if local
            else _compare_behind(context.github, main, pull.head)
        )
    except GitHubError as exc:
        return _skip(pull, "unknown", f"the behind count could not be read: {exc}")
    if behind is None:
        return _skip(pull, "unknown", "the behind count could not be read")
    if behind == 0:
        return refresh.plan(pull, behind=0, conflicts=())
    if not local:
        found, detail = refresh_git.fetch_head(
            repo, pull.number, pull.branch, pull.head, budget=budget
        )
        if not found:
            return refresh.plan(pull, behind=behind, conflicts=None, reason=detail)
    conflicts = refresh_git.merge_tree(repo, main, pull.head, budget=budget)
    return refresh.plan(pull, behind=behind, conflicts=conflicts, snapshot_paths=snapshot_paths)


def _execute_one(
    repo: Path,
    item: refresh.Plan,
    main: str,
    *,
    base: str,
    snapshot_paths: tuple[str, ...],
    arguments: argparse.Namespace,
    budget: refresh_git.Budget,
    build_budget: refresh_git.Budget,
) -> dict[str, object]:
    result: dict[str, object] = {"pr": item.pr, "branch": item.branch}
    if item.branch == base:
        return {**result, "status": "skipped", "reason": f"refusing to push to {base}"}
    try:
        merged = refresh_git.merge_main(repo, item.head, main, budget=budget)
    except refresh_git.GitError as exc:
        return {**result, "status": "error", "reason": str(exc)}
    if not merged.clean:
        verdict = refresh.classify(merged.conflicts, snapshot_paths)
        if verdict != refresh.CONFLICT_SNAPSHOT_ONLY:
            refresh_git.abort_merge(repo, budget=budget)
            files = ", ".join(merged.conflicts) or "unknown files"
            return {**result, "status": "skipped", "reason": f"conflicts: {files}"}
        # A regenerate command could stage changes itself; snapshot the
        # index so staged non-snapshot edits cannot ride into the commit.
        index_before = refresh_git.staged_index(repo, budget=budget)
        regenerated = refresh_git.run_command(
            repo, arguments.regenerate_command, budget=build_budget
        )
        if not regenerated.ok:
            refresh_git.abort_merge(repo, budget=budget)
            return {
                **result,
                "status": "skipped",
                "reason": f"regeneration failed: {regenerated.tail(200)}",
            }
        checked = refresh_git.run_command(repo, arguments.check_command, budget=build_budget)
        if not checked.ok:
            refresh_git.abort_merge(repo, budget=budget)
            return {
                **result,
                "status": "skipped",
                "reason": f"the regenerated snapshot does not check: {checked.tail(200)}",
            }
        index_after = refresh_git.staged_index(repo, budget=budget)
        staged_changed = [
            path
            for path in set(index_before) | set(index_after)
            if index_before.get(path) != index_after.get(path)
        ]
        pending = refresh_git.pending_paths(repo, budget=budget)
        outside = [
            path
            for path in [*pending, *staged_changed]
            if not refresh.snapshot_match(path, snapshot_paths)
        ]
        if outside:
            refresh_git.abort_merge(repo, budget=budget)
            return {
                **result,
                "status": "skipped",
                "reason": "regeneration changed more than the snapshot: " + ", ".join(outside),
            }
        refresh_git.add(
            repo,
            [path for path in pending if refresh.snapshot_match(path, snapshot_paths)],
            budget=budget,
        )
        message = (
            f"Merge {base} into {item.branch}\n\n"
            "The generated snapshot conflicted. It was regenerated with "
            f"`{arguments.regenerate_command}` and checked with "
            f"`{arguments.check_command}`, never hand-merged."
        )
    else:
        message = f"Merge {base} into {item.branch}"
    try:
        sha = refresh_git.commit(repo, message, budget=budget)
        pushed = refresh_git.push(repo, item.branch, item.head, budget=budget)
    except refresh_git.GitError as exc:
        return {**result, "status": "error", "reason": str(exc)}
    if not pushed.ok:
        return {**result, "status": "skipped", "reason": f"push refused: {pushed.tail(200)}"}
    return {**result, "status": "pushed", "head": sha}


def _detail(item: refresh.Plan) -> str:
    if item.snapshot:
        return "snapshot: " + ", ".join(item.snapshot)
    if item.conflicts:
        return ", ".join(item.conflicts)
    return item.reason


def _show(console: Console, plans: list[refresh.Plan]) -> None:
    console.heading(f"Refresh main into approved branches ({len(plans)})")
    if not plans:
        console.line("Nothing to consider: no open approved pull request is behind main.")
        return
    console.table(
        ["PR", "Behind", "Verdict", "Detail"],
        [
            [
                f"#{item.pr}",
                "?" if item.behind is None else str(item.behind),
                item.verdict,
                _detail(item)[:70],
            ]
            for item in plans
        ],
    )


def _report(console: Console, result: dict[str, object]) -> None:
    status = str(result["status"])
    text = f"PR #{result['pr']}: {status}"
    if result.get("head"):
        text += f" {result['head']}"
    if result.get("reason"):
        text += f" ({result['reason']})"
    if status == "pushed":
        console.ok(text)
    elif status == "error":
        console.fail(text)
    else:
        console.warn(text)


def cmd_refresh(context: Context, arguments: argparse.Namespace) -> Outcome:
    if arguments.timeout <= 0 or arguments.build_timeout <= 0:
        raise UsageError("--timeout and --build-timeout must be more than zero")
    numbers = _numbers(arguments.pulls)
    checkout = _checkout(context, arguments.checkout)
    snapshot_paths = tuple(arguments.snapshot_path)
    budget = refresh_git.Budget(arguments.timeout)
    build_budget = refresh_git.Budget(arguments.build_timeout)
    console = context.console
    context.github.timeout = min(context.github.timeout, max(1.0, arguments.timeout))
    degraded: list[str] = []
    plans: list[refresh.Plan] = []
    results: list[dict[str, object]] = []
    main = ""
    base = "main"
    try:
        with refresh_git.temp_clone(checkout, budget=budget) as repo:
            refresh_git.point_origin(
                repo, refresh_git.origin_url(checkout, budget=budget), budget=budget
            )
            with context.github.bounded(min(arguments.timeout, READ_TIMEOUT)):
                rows = sync.open_pull_rows(context.github)
            pulls = [p for row in rows if (p := refresh.Pull.from_row(row)) is not None]
            base = next((pull.base for pull in pulls if pull.base), base)
            main, note = refresh_git.main_revision(repo, base, budget=budget)
            if note:
                if arguments.execute:
                    raise UsageError(
                        f"could not fetch current {base}; refusing to execute "
                        f"against a stale local ref: {note}"
                    )
                degraded.append(note)
            if not main:
                raise UsageError(f"cannot read {base} in {checkout}: {note}")
            if numbers:
                known = {pull.number for pull in pulls}
                pulls = [pull for pull in pulls if pull.number in numbers]
                for missing in numbers:
                    if missing not in known:
                        verdict, reason = "SKIP-not-found", "no such pull request"
                        try:
                            found = obj(context.github.repo_api(f"pulls/{missing}"))
                        except GitHubError:
                            found = {}
                        if found.get("state") or found.get("number"):
                            verdict, reason = "SKIP-closed", "pull request is not open"
                        plans.append(
                            refresh.Plan(
                                pr=missing,
                                title="",
                                head="",
                                branch="",
                                verdict=verdict,
                                reason=reason,
                            )
                        )
            pulls.sort(key=lambda pull: pull.number)
            for pull in pulls:
                try:
                    plans.append(_plan_one(context, repo, pull, main, snapshot_paths, budget))
                except refresh_git.DeadlineExceeded as exc:
                    degraded.append(f"stopped reading after #{pull.number}: {exc}")
                    break
            if arguments.execute:
                console.heading("Executing refresh")
                for item in plans:
                    if not item.actionable:
                        continue
                    result = _execute_one(
                        repo,
                        item,
                        main,
                        base=base,
                        snapshot_paths=snapshot_paths,
                        arguments=arguments,
                        budget=budget,
                        build_budget=build_budget,
                    )
                    results.append(result)
                    _report(console, result)
    except refresh_git.DeadlineExceeded as exc:
        degraded.append(str(exc))
    except refresh_git.GitError as exc:
        raise UsageError(str(exc)) from None
    _show(console, plans)
    for note in degraded:
        console.warn(note)
    if arguments.execute:
        pushed = sum(1 for result in results if result["status"] == "pushed")
        console.note(f"{pushed} of {len(results)} actionable pull request(s) pushed.")
        console.note("A refreshed head needs a new approval on the current commit.")
    else:
        console.line("Dry run: nothing was merged or pushed. Add --execute to do it.")
    data: dict[str, object] = {
        "execute": bool(arguments.execute),
        "main": main,
        "base": base,
        "plans": [item.to_dict() for item in plans],
        "counts": refresh.counts(plans),
        "results": results,
        "degraded": degraded,
    }
    failed = any(result["status"] == "error" for result in results)
    return Outcome(
        Result.FAILED if failed else Result.COMPLETED,
        EXIT_CODES[Result.FAILED] if failed else EXIT_OK,
        data,
    )
