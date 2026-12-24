"""Tests for main failure attribution and safe console sync decisions."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    FULL_BACKLOG,
    MAIN_FILE,
    REPO,
    START,
    WORKER,
    FakeGitHub,
    baseline_routes,
    change,
    failing_check,
    fake,
    invoke,
    label_posts,
    live_catalog,
    main_check,
    sync_rows,
    unstick_routes,
)

from rotisserie.factory_console.github import JSON

__all__ = ["fake", "live_catalog"]


def test_a_failure_in_files_the_pr_does_not_change_is_inherited() -> None:
    from rotisserie.factory_console.service import baseline

    verdict = baseline.judge(
        1,
        failing_check(),
        frozenset({"src/mine.rs"}),
        None,
        lambda _p: change("2026-11-22T05:00:00Z"),
    )
    assert verdict.origin == baseline.INHERITED
    assert "shared.rs, which the PR does not change" in verdict.reason
    assert verdict.not_the_prs and not verdict.main_fixed


def test_a_failure_in_the_prs_own_files_is_its_own() -> None:
    from rotisserie.factory_console.service import baseline

    verdict = baseline.judge(1, failing_check(), frozenset({MAIN_FILE}), None, lambda _p: None)
    assert verdict.origin == baseline.OWN


def test_a_failure_without_files_is_inherited_only_when_main_fails_the_same_way() -> None:
    from rotisserie.factory_console.service import baseline

    bare = failing_check(files=(), summary="error[E0308]: mismatched types")
    assert baseline.judge(1, bare, frozenset(), None, lambda _p: None).origin == baseline.OWN
    red_main = baseline.MainCheck(
        "rust-roll", "failure", "e" * 40, "u", "2026-11-22T11:00:00Z",
        "error[E0308]: mismatched types",
    )  # fmt: skip
    verdict = baseline.judge(1, bare, frozenset(), red_main, lambda _p: None)
    assert (verdict.origin, verdict.reason) == (baseline.INHERITED, "main fails the same way")


def test_mixed_failures_wait_on_main_until_main_is_fixed() -> None:
    from rotisserie.factory_console.service import baseline

    both = failing_check(files=(MAIN_FILE, "src/mine.rs"))
    files = frozenset({"src/mine.rs"})
    broken = baseline.judge(1, both, files, None, lambda _p: change("2026-11-22T05:00:00Z"))
    assert broken.origin == baseline.MIXED and not broken.main_fixed
    report = baseline.Report(verdicts=(broken,))
    assert report.waits_on_main(1) and not report.needs_sync(1)
    fixed = baseline.judge(1, both, files, None, lambda _p: change("2026-11-22T13:00:00Z"))
    assert fixed.main_fixed and "already fixed" in fixed.reason
    report = baseline.Report(verdicts=(fixed,))
    assert report.needs_sync(1) and not report.waits_on_main(1)
    # Own failures beside a fixed inherited one: sync first, repair after.
    own = baseline.judge(
        1, failing_check("lint", files=("src/mine.rs",)), files, None, lambda _p: None
    )
    report = baseline.Report(verdicts=(fixed, own))
    assert report.needs_sync(1) and report.own_failures(1, [both]) == [both]


def test_main_moving_past_an_inherited_failure_means_sync_not_repair() -> None:
    from rotisserie.factory_console.service import baseline

    touched = baseline.judge(
        1, failing_check(), frozenset(), None, lambda _p: change("2026-11-22T13:00:00Z")
    )
    assert touched.origin == baseline.FIXED_ON_MAIN
    assert "main changed shared.rs after this run" in touched.reason
    passed = baseline.judge(
        1, failing_check(), frozenset(), main_check("success", "2026-11-22T13:00:00Z"),
        lambda _p: None,
    )  # fmt: skip
    assert passed.origin == baseline.FIXED_ON_MAIN and "passed on main since" in passed.reason
    # A newer main run that still fails outweighs a newer change to the file.
    still = baseline.judge(
        1, failing_check(), frozenset(), main_check("failure", "2026-11-22T14:00:00Z"),
        lambda _p: change("2026-11-22T13:00:00Z"),
    )  # fmt: skip
    assert still.origin == baseline.INHERITED


def test_shared_failures_group_by_root_cause_across_checks_with_evidence() -> None:
    from rotisserie.factory_console.service import baseline

    stale_main = main_check("success", "2026-11-21T03:00:00Z")
    verdicts = [
        baseline.judge(pr, failing_check(name), frozenset(), None, lambda _p: None)
        for pr in (11, 12)
        for name in ("rust-roll", "Rust build")
    ]
    verdicts.append(
        baseline.judge(13, failing_check(), frozenset({MAIN_FILE}), None, lambda _p: None)
    )
    incidents = baseline.group(
        verdicts, {"rust-roll": stale_main}, lambda _p: change("2026-11-22T05:39:14Z")
    )
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.checks == ("rust-roll", "Rust build")
    assert incident.prs == (11, 12)  # #13 changes the file itself
    assert incident.state == "broken" and not incident.confirmed
    assert "(PR #5629) last changed shared.rs on main" in incident.cause
    assert any("none of them change shared.rs" in line for line in incident.evidence)
    assert any("green result is out of date" in line for line in incident.evidence)
    assert "Fix it once on main" in incident.text


def test_unstick_sends_no_worker_to_prs_red_only_because_of_main(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {301: "src/a.rs", 302: "src/b.rs"}, changed_at="2026-11-22T05:39:14Z")
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    targets = {item["task"]["target"] for item in plan["assignments"]}
    assert "pr:301" not in targets and "pr:302" not in targets
    assert "pr:306" in targets  # unaffected PRs are still planned
    assert [item["prs"] for item in plan["waiting_on_main"]] == [[301], [302]]
    [incident] = plan["shared_failures"]
    assert incident["prs"] == [301, 302] and incident["state"] == "broken"
    assert "PR #5629" in incident["cause"]
    code, out = invoke(["unstick", "--dry-run"])
    assert "Failing because of main (1)" in out
    assert "No worker until main is fixed" in out


def test_unstick_syncs_free_prs_once_main_moved_past_the_failure(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {301: "src/a.rs", 305: "src/e.rs"}, changed_at="2026-11-22T13:00:00Z")
    fake.routes[r"issues/301$"] = {"labels": [{"name": "factory:unowned"}]}
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert [(item["pr"], item["head"]) for item in plan["syncs"]] == [(301, f"{301:040d}")]
    assert "pr:301" not in {item["task"]["target"] for item in plan["assignments"]}
    # #305 has a worker: it is left alone, with a note to sync later.
    assert any("sync it with main once its worker finishes" in r["text"] for r in plan["held"])
    assert not any("update-branch" in " ".join(call) for call in fake.calls)
    code, out = invoke(["unstick", "--yes", "--only", "pr:301"])
    puts = [call for call in fake.calls if any("update-branch" in part for part in call)]
    assert len(puts) == 1 and "PUT" in puts[0]
    assert f"expected_head_sha={301:040d}" in puts[0]
    assert "PR #301: merged main into it" in out


def test_sync_leaves_a_pr_a_worker_took_since_the_plan(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.github import GitHub
    from rotisserie.factory_console.service import unstick

    fake.routes[r"pulls/301$"] = {
        "state": "open",
        "head": {"sha": "a" * 40},
        "base": {"ref": "main"},
        "labels": [{"name": f"factory:{WORKER}"}],
    }
    result = unstick.sync(GitHub(REPO), unstick.Sync(301, "a" * 40, "t", "w"))
    assert not result.ok and f"factory:{WORKER} holds it" in result.text
    assert "store leases were not consulted" in result.text
    assert not any("update-branch" in " ".join(call) for call in fake.calls)


def test_unknown_pr_files_never_make_a_failure_inherited(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.github import GitHub
    from rotisserie.factory_console.service import baseline

    fake.routes[f"repos/{REPO}$"] = {"default_branch": "main"}
    fake.routes[r"pulls/9/files"] = []
    report = baseline.analyze(GitHub(REPO), {9: [failing_check()]})
    assert [item.origin for item in report.verdicts] == [baseline.OWN]
    assert not report.incidents and "unknown" in report.problems[0]


def test_checks_command_says_which_failures_main_caused(fake: FakeGitHub) -> None:
    baseline_routes(fake, {5670: "src/a.rs"}, changed_at="2026-11-22T05:39:14Z")
    code, out = invoke(["checks", "pr:5670"])
    assert code == 0
    assert "From main (inherited): fails in shared.rs, which the PR does not change" in out
    assert "Likely cause on main: ffffffff add shared code (PR #5629)" in out
    assert "Nothing here is the PR's to repair" in out and "--action ci-repair" not in out


def test_doctor_fails_when_main_breaks_backlog_prs(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.github import GitHub
    from rotisserie.factory_console.service import doctor

    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {301: "src/a.rs", 302: "src/b.rs"}, changed_at="2026-11-22T05:39:14Z")
    finding = doctor.shared_failures(GitHub(REPO), START)
    assert finding.status == "fail"
    assert "#301, #302" in finding.text and "Likely cause" in finding.hint
    assert not finding.fix


def test_doctor_fix_syncs_free_prs_main_moved_past(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.github import GitHub
    from rotisserie.factory_console.service import doctor

    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {301: "src/a.rs", 305: "src/e.rs"}, changed_at="2026-11-22T13:00:00Z")
    fake.routes[r"issues/301$"] = {"labels": [{"name": "factory:unowned"}]}
    finding = doctor.shared_failures(GitHub(REPO), START)
    assert (finding.status, finding.fix) == ("warn", "sync-main")
    assert finding.targets == (f"pr:301@{301:040d}",)  # #305 has a worker
    assert "#305 also need it once their workers finish" in finding.text
    applied = doctor.apply_fixes(GitHub(REPO), [finding])
    assert [item.fix for item in applied] == ["sync-main"]
    puts = [call for call in fake.calls if any("update-branch" in part for part in call)]
    assert len(puts) == 1 and f"expected_head_sha={301:040d}" in puts[0]


def test_a_conflicting_pr_gets_merge_conflict_work_not_a_sync(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {304: "src/d.rs"}, changed_at="2026-11-22T13:00:00Z")
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert not plan["syncs"]
    work = {item["task"]["target"]: item["task"]["action"] for item in plan["assignments"]}
    assert work["pr:304"] == "merge-conflict"


def test_sync_reports_a_conflict_as_merge_conflict_work(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.github import GitHub, GitHubError
    from rotisserie.factory_console.service import unstick

    fake.routes[r"pulls/301$"] = {
        "state": "open",
        "head": {"sha": "a" * 40},
        "base": {"ref": "main"},
        "labels": [{"name": "factory:unowned"}],
    }

    def conflict() -> JSON:
        raise GitHubError("GitHub request failed: gh: merge conflict between base and head")

    fake.routes[r"pulls/301/update-branch"] = conflict
    result = unstick.sync(GitHub(REPO), unstick.Sync(301, "a" * 40, "t", "w"))
    assert not result.ok and "needs merge-conflict work" in result.text


def test_sync_without_neon_queues_for_the_leased_scheduler_pass(fake: FakeGitHub) -> None:
    fake.routes["pr-list"] = sync_rows((301, "factory:unowned"))
    code, out = invoke(["--json", "sync", "pr:301", "--yes"])
    data = json.loads(out)
    assert code == 0 and data["neon"] is False
    assert [entry["pr"] for entry in data["queued"]] == [301]
    [post] = label_posts(fake)
    assert "POST" in post and "labels[]=factory-sync-main" in post
    assert not any("update-branch" in " ".join(call) for call in fake.calls)


def test_sync_does_not_requeue_an_already_queued_pr(fake: FakeGitHub) -> None:
    fake.routes["pr-list"] = sync_rows((301, "factory:unowned"), extra="factory-sync-main")
    code, out = invoke(["sync", "pr:301", "--yes"])
    assert "already queued" in out and not label_posts(fake)


def test_sync_now_uses_one_snapshot_and_compare_and_swap(fake: FakeGitHub) -> None:
    fake.routes["pr-list"] = sync_rows((301, "factory:unowned"))
    fake.routes[r"compare/main\.\.\."] = {"status": "behind"}
    code, out = invoke(["--json", "sync", "pr:301", "--now", "--yes"])
    data = json.loads(out)
    assert code == 0 and data["synced"][0]["status"] == "synced"
    assert data["synced"][0]["neon"] is False
    api_calls = [call for call in fake.calls if call[0] == "api"]
    # One list (gh pr list) + one compare + one update-branch; no per-PR re-reads.
    assert len(api_calls) == 2
    assert f"expected_head_sha={'d' * 40}" in api_calls[1]
    assert sum(1 for call in fake.calls if call[:2] == ["pr", "list"]) == 1


def test_sync_now_never_touches_a_pr_a_worker_holds(fake: FakeGitHub) -> None:
    fake.routes["pr-list"] = sync_rows((305, f"factory:{WORKER}"))
    code, out = invoke(["sync", "pr:305", "--now", "--yes"])
    assert f"owner label factory:{WORKER} holds it" in out
    assert "The store was not consulted" in out
    assert not any("update-branch" in " ".join(call) for call in fake.calls)


def test_sync_refuses_without_targets_or_with_both(fake: FakeGitHub) -> None:
    assert invoke(["sync"])[0] == 2
    assert invoke(["sync", "pr:1", "--all-stale"])[0] == 2
    assert invoke(["sync", "issue:1"])[0] == 2


def test_sync_all_stale_plans_from_the_shared_evidence(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    baseline_routes(fake, {301: "src/a.rs", 305: "src/e.rs"}, changed_at="2026-11-22T13:00:00Z")
    code, out = invoke(["--json", "sync", "--all-stale", "--dry-run"])
    data = json.loads(out)
    assert [(item["pr"], item["head"]) for item in data["candidates"]] == [(301, f"{301:040d}")]
    assert [item["pr"] for item in data["held"]] == [305]
    assert not label_posts(fake)
    assert not any("update-branch" in " ".join(call) for call in fake.calls)
