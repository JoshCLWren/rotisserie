"""``baste prs --ready``: which open PRs are ready to merge into main."""

from __future__ import annotations

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.service import pr_ready
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console


def cmd_prs_ready(context: Context) -> Outcome:
    console = context.console
    console.waiting("Reading every open pull request and its checks")
    report = pr_ready.read(context.github)
    console.finish()
    _show_ready(console, report)
    return Outcome(Result.COMPLETED, EXIT_OK, report.to_dict())


def _counts_text(pull: pr_ready.ReadyPull) -> str:
    if pull.counts is None:
        return pull.checks_rollup or "no-checks-read"
    counts = pull.counts
    return f"{counts.passed} pass / {counts.failed} fail / {counts.pending} pending"


def _show_ready(console: Console, report: pr_ready.ReadyReport) -> None:
    counts = report.by_class
    console.heading(f"Ready to merge into main ({len(report.ready)} of {len(report.pulls)} open)")
    rows = [
        [
            f"#{pull.number}",
            pull.head_short,
            _counts_text(pull),
            pull.ci_summary or "-",
            pull.title[:60],
        ]
        for pull in report.ready
    ]
    if rows:
        console.table(["PR", "Head", "Checks", "CI Summary", "Title"], rows)
    else:
        console.line("No pull request is ready to merge right now.")
    console.line()
    console.note(
        "By class: "
        + " · ".join(f"{pr_ready.CLASS_TEXT[name]} {counts[name]}" for name in pr_ready.CLASS_ORDER)
    )
    if report.truncated:
        console.warn("GitHub has more open pull requests than one page; the counts are a floor.")
    for pull in report.pulls:
        if pull.readiness == "ready":
            continue
        console.line(
            f"  {console.dot} #{pull.number}  {pr_ready.CLASS_TEXT[pull.readiness]}"
            f"  base {pull.base or '-'}  {pull.mergeable or 'mergeable unknown'}"
            f"  {_counts_text(pull)}  {pull.title[:60]}"
        )
    console.line()
    console.note("One PR: baste checks pr:N. Read-only: nothing was merged or changed.")
