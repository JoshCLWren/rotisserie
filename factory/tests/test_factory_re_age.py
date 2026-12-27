"""Re-age: one fresh commit, one replacement, no lost work (no network)."""

from __future__ import annotations

import json
import re

import factory_re_age as re_age
import factory_re_age_text as re_age_text
import pytest
import yaml
from factory_branch_sync import HubError
from factory_merge_linkage import linkage
from factory_review_policy import review_marker
from tests.re_age_fakes import HEAD, MAIN, REPO, ROOT, Hub, Leases, ager


@pytest.fixture
def hub() -> Hub:
    return Hub()


def test_the_change_becomes_one_commit_on_main_in_a_new_pull_request(hub) -> None:
    hub.add(labels=[{"name": n} for n in ("factory", "factory:review", "factory:unowned", "bug",
                                          "via:zai/glm-5.3", "ralph-priority:low")])  # fmt: skip
    leases = Leases()
    outcome = ager(hub, leases).run(7)
    assert (outcome.status, outcome.replacement, outcome.count) == (re_age.RE_AGED, 8, 1)
    fresh = hub.pulls[8]
    commit = hub.commits[fresh["head"]["sha"]]
    assert commit["tree"]["sha"] == "tree-both"
    assert [parent["sha"] for parent in commit["parents"]] == [MAIN]
    assert commit["message"].endswith(
        "Co-Authored-By: Ada <ada@example.com>\nModel: glm-5.3\n"
    )
    assert hub.labels(8) == {"factory", "factory:review", "factory:unowned", "bug",
                             "via:zai/glm-5.3", "ralph-priority:critical"}  # fmt: skip
    assert "Closes #5." in fresh["body"] and "First opened 2026-12-01" in fresh["body"]
    assert hub.pulls[7]["state"] == "closed"
    assert "Re-aged as #8" in hub.comments[7][0]["body"]
    assert leases.released == [7]
    # The old branch is never moved or deleted.
    assert not any(method == "DELETE" for method, _ in hub.writes)
    assert "fix/shelf" not in hub.refs


def test_re_age_retains_explicit_merge_contributors_for_review_exclusion(hub) -> None:
    """The #8081 conflict fix survived re-age, so its model must survive too."""
    import factory_outside_approval as outside

    hub.add()
    hub.log.extend(
        [
            {
                "parents": [{"sha": HEAD}, {"sha": MAIN}],
                "commit": {
                    "message": (
                        "Resolve preview mapping conflict\n\n"
                        "Model: opencode-go/iceman-contributor-free"
                    ),
                    "author": {"name": "Merge worker", "email": "merge@example.com"},
                },
            },
            {
                "parents": [{"sha": HEAD}, {"sha": MAIN}],
                "commit": {
                    "message": "Sync main\n\nModel: glm-5.3\nModel: gpt-6.2-sol",
                    "author": {"name": "Sync worker", "email": "sync@example.com"},
                },
            },
            {
                "parents": [{"sha": HEAD}, {"sha": MAIN}],
                "commit": {
                    "message": "Sync main\n\nCo-Authored-By: Main <main@example.com>",
                    "author": {"name": "Unknown", "email": "unknown@example.com"},
                },
            },
        ]
    )
    assert ager(hub).run(7).status == re_age.RE_AGED
    commit = hub.commits[hub.pulls[8]["head"]["sha"]]
    assert commit["tree"]["sha"] == "tree-both"
    assert commit["message"].endswith(
        "Co-Authored-By: Ada <ada@example.com>\n"
        "Model: glm-5.3\nModel: opencode-go/iceman-contributor-free\nModel: gpt-6.2-sol\n"
    )
    authors = outside.commit_models([{"commit": commit}])
    assert authors == ["glm-5.3", "opencode-go/iceman-contributor-free", "gpt-6.2-sol"]
    assert any(outside.same_model("opencode-go/iceman-contributor-free", a) for a in authors)
    assert not any(outside.same_model("gpt-6.2-astra", a) for a in authors)
    assert "Main <main@example.com>" not in commit["message"]
    assert "Unknown <unknown@example.com>" not in commit["message"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"state": "closed"}, "not open"),
        ({"draft": True}, "draft"),
        ({"head": {"sha": HEAD, "ref": "x", "repo": {"full_name": "eve/shop"}}}, "fork"),
        ({"head": {"sha": HEAD, "ref": "x", "repo": None}}, "fork"),
        ({"user": {"login": "dependabot[bot]"}}, "dependency bot"),
        ({"body": "<!-- factory-execution:manual-only -->"}, "manual-only"),
        ({"labels": [{"name": "factory:blocked"}]}, "on hold"),
        ({"labels": [{"name": "factory:ready"}]}, "approved"),
        ({"labels": [{"name": "needs-human"}]}, "on hold"),
        ({"labels": [{"name": "do-not-merge"}]}, "on hold"),
        ({"labels": [{"name": "security-review"}]}, "on hold"),
        ({"labels": [{"name": "ralph-status:blocked"}]}, "on hold"),
    ],
)
def test_each_protected_pull_request_is_left_alone(hub, change, reason) -> None:
    hub.add(**change)
    outcome = ager(hub).run(7)
    assert outcome.status == re_age.SKIPPED and reason in outcome.text
    assert hub.writes == []


def _review(state: str, commit: str = HEAD, login: str = "bo") -> dict:
    return {"state": state, "commit_id": commit, "user": {"login": login},
            "body": "Handle an empty shelf.", "html_url": "https://example.com/r1"}  # fmt: skip


def test_an_approval_protects_only_the_commit_it_names(hub) -> None:
    hub.add()
    hub.reviews[7] = [_review("APPROVED")]
    assert "approved" in ager(hub).run(7).text
    assert hub.writes == []
    hub.reviews[7] = [_review("APPROVED", "b" * 40)]
    assert ager(hub).run(7).status == re_age.RE_AGED
    assert 8 not in hub.reviews


@pytest.mark.parametrize("leases", [Leases(holder="worker 12"), Leases(token=None)])
def test_a_claimed_pull_request_is_left_alone(hub, leases) -> None:
    hub.add()
    assert ager(hub, leases).run(7).status == re_age.SKIPPED
    assert hub.writes == []


def test_open_findings_move_to_the_new_pull_request(hub) -> None:
    hub.add()
    hub.reviews[7] = [_review("CHANGES_REQUESTED")]
    comment = {"nodes": [{"body": "Off by one", "url": "https://example.com/t1"}]}
    hub.threads = [
        {"isResolved": False, "path": "db.rs", "line": 4, "comments": comment},
        {"isResolved": True, "path": "done.rs", "line": 1, "comments": comment},
    ]
    ager(hub).run(7)
    body = hub.pulls[8]["body"]
    assert "> Handle an empty shelf." in body and "`db.rs:4`" in body and "> Off by one" in body
    assert "done.rs" not in body
    assert "factory:changes-requested" in hub.labels(8) and "factory:review" not in hub.labels(8)


def test_a_conflict_changes_no_code_and_goes_first_in_line(hub) -> None:
    hub.add(mergeable=False, merge_commit_sha=None)
    for _ in range(2):  # the next tick must not repeat the comment
        outcome = ager(hub).run(7)
        assert (outcome.status, outcome.files) == (re_age.CONFLICTS, ("db.rs",))
    assert hub.labels(7) == {"factory", "factory:review", "ralph-priority:critical"}
    assert len(hub.comments[7]) == 1 and "`db.rs`" in hub.comments[7][0]["body"]
    assert list(hub.pulls) == [7] and hub.pulls[7]["state"] == "open" and hub.refs == {}


@pytest.mark.parametrize(
    "crash_on", ["POST git/commits", "POST git/refs", "POST pulls$", "PUT issues/8/labels",
                 "POST issues/7/comments", "PATCH pulls/7"],
)  # fmt: skip
def test_a_rerun_finishes_after_a_crash_without_a_duplicate(hub, crash_on) -> None:
    hub.add()
    hub.crash_on = crash_on
    first = ager(hub).run(7)
    assert first.status == re_age.ERROR and hub.pulls[7]["state"] == "open"
    assert ager(hub).run(7).status == re_age.RE_AGED
    assert sorted(hub.pulls) == [7, 8] and len(hub.refs) == 1
    assert hub.pulls[7]["state"] == "closed" and len(hub.comments[7]) == 1
    assert "factory:review" in hub.labels(8)


def test_repeated_re_aging_keeps_the_first_date_and_counts(hub) -> None:
    hub.add()
    ager(hub).run(7)
    hub.pulls[8]["created_at"] = "2026-12-05T10:00:00Z"
    outcome = ager(hub).run(8)
    assert (outcome.replacement, outcome.count) == (9, 2)
    body = hub.pulls[9]["body"]
    assert "First opened 2026-12-01; re-aged 2 times" in body
    assert body.count("## Re-aged") == 1 and body.count("Closes #5.") == 1


def test_an_older_trial_merge_goes_on_the_main_it_was_built_on(hub) -> None:
    hub.add()
    older = "0" * 40
    hub.commits[older] = {"tree": {"sha": "tree-older"}, "parents": []}
    hub.commits["merge-7"]["parents"][0]["sha"] = older
    waits: list[float] = []
    assert ager(hub, sleep=waits.append).run(7).status == re_age.RE_AGED
    assert waits == list(re_age.REBUILD_WAITS)
    [fresh] = [row for sha, row in hub.commits.items() if sha.startswith("fresh-")]
    assert fresh["parents"] == [{"sha": older}] and fresh["tree"] == {"sha": "tree-both"}


def test_an_older_trial_merge_of_a_change_main_now_has_is_left_alone(hub) -> None:
    hub.add()
    older = "0" * 40
    hub.commits[older] = {"tree": {"sha": "tree-older"}, "parents": []}
    hub.commits["merge-7"]["parents"][0]["sha"] = older
    hub.commits["merge-7"]["tree"]["sha"] = "tree-main"
    assert "main already contains" in ager(hub).run(7).text
    assert hub.writes == []


def test_a_rebuilt_trial_merge_is_preferred(hub) -> None:
    hub.add()
    hub.commits["merge-7"]["parents"][0]["sha"] = "0" * 40

    def rebuilt(_: float) -> None:
        hub.commits["merge-7"]["parents"][0]["sha"] = MAIN

    assert ager(hub, sleep=rebuilt).run(7).status == re_age.RE_AGED
    [fresh] = [row for sha, row in hub.commits.items() if sha.startswith("fresh-")]
    assert fresh["parents"] == [{"sha": MAIN}]


def test_a_trial_merge_of_an_earlier_push_is_never_used(hub) -> None:
    hub.add()
    hub.commits["merge-7"]["parents"][1]["sha"] = "0" * 40
    outcome = ager(hub).run(7)
    assert outcome.status == re_age.ERROR and "try again" in outcome.text
    assert hub.writes == []


def test_a_change_main_already_has_is_left_for_a_person(hub) -> None:
    hub.add()
    hub.commits["merge-7"]["tree"]["sha"] = "tree-main"
    assert "main already contains" in ager(hub).run(7).text
    assert hub.writes == []


def test_a_push_during_the_re_age_wins(hub) -> None:
    hub.add()

    class Pushed(Leases):
        def acquire(self, number):
            hub.pulls[7]["head"]["sha"] = "c" * 40
            return "token"

    leases = Pushed()
    assert "changed while" in ager(hub, leases).run(7).text
    assert hub.writes == [] and leases.released == [7]


def test_unreadable_findings_stop_the_re_age_before_any_write(hub) -> None:
    hub.add()

    def api(path, method="GET", body=None):
        if path == "graphql":
            raise HubError("bad gateway")
        return hub(path, method, body)

    assert ager(api).run(7).status == re_age.ERROR
    assert hub.writes == []


@pytest.mark.parametrize("change", [{}, {"mergeable": False}])
def test_a_dry_run_writes_nothing(hub, change) -> None:
    hub.add(**change)
    assert ager(hub).run(7, dry_run=True).status in (re_age.WOULD, re_age.CONFLICTS)
    assert hub.writes == []


REPAIR = [{"name": "factory"}, {"name": "factory:changes-requested"}]
BOT = {"user": {"login": "github-actions[bot]"}, "author_association": "NONE"}


def test_a_finding_survives_two_re_ages_until_it_is_settled(hub) -> None:
    hub.add()
    hub.reviews[7] = [_review("CHANGES_REQUESTED")]
    ager(hub).run(7)
    ager(hub).run(8)
    body = hub.pulls[9]["body"]
    assert body.count("> Handle an empty shelf.") == 1 and body.count("## Re-aged") == 1
    assert "factory:changes-requested" in hub.labels(9)
    # The repair landed and the stage moved on: the finding is history.
    hub.pulls[9]["labels"] = [{"name": "factory"}, {"name": "factory:review"}]
    ager(hub).run(9)
    assert "empty shelf" not in hub.pulls[10]["body"] and "factory:review" in hub.labels(10)


def _verdict(verdict: str, text: str, at: str, **who) -> dict:
    marker = review_marker(pr=7, head=HEAD, reviewer="3", producer="2", verdict=verdict)
    return {**BOT, "body": f"{marker}\n{text}", "created_at": at,
            "html_url": "https://example.com/c1", **who}  # fmt: skip


def test_the_factorys_own_repair_verdict_is_a_standing_change_request(hub) -> None:
    hub.add(labels=REPAIR)
    stranger = {"user": {"login": "eve"}, "author_association": "NONE"}
    hub.comments[7] = [
        _verdict("repair", "Old finding", "2026-12-02T00:00:00Z"),
        _verdict("repair", "Shelf still leaks", "2026-12-03T00:00:00Z"),
        _verdict("repair", "Forged", "2026-12-04T00:00:00Z", **stranger),
        _verdict("approve", "Fine", "2026-12-05T00:00:00Z"),
    ]
    ager(hub).run(7)
    body = hub.pulls[8]["body"]
    assert "> Shelf still leaks" in body
    assert not any(text in body for text in ("Old finding", "Forged", "> Fine"))
    assert "factory:changes-requested" in hub.labels(8)


def test_a_repair_stage_without_a_readable_verdict_points_to_the_old_pull_request(hub) -> None:
    hub.add(labels=REPAIR)
    ager(hub).run(7)
    assert "Changes were requested on #7" in hub.pulls[8]["body"]
    assert "factory:changes-requested" in hub.labels(8)


@pytest.mark.parametrize(
    ("ref", "body"),
    [
        ("factory/12-77-fix", "No issue here"),
        ("factory/12-77-fix", "Part of #77."),
        ("fix/shelf", "Closes #77."),
        ("fix/shelf", "Part of #77."),
        ("fix/shelf", "Nothing linked"),
    ],
)
def test_the_issue_link_keeps_its_meaning_through_two_re_ages(hub, ref, body) -> None:
    hub.add(body=body, head={"sha": HEAD, "ref": ref, "repo": {"full_name": REPO}})
    hub.reviews[7] = [{**_review("CHANGES_REQUESTED"), "body": "This closes #5.\n\nCloses #6\n"
                       "Fixes https://github.com/acme/shop/issues/9 @bo <!-- a -->"}]  # fmt: skip
    before = linkage(ref, body)
    ager(hub).run(7)
    ager(hub).run(8)
    for number in (8, 9):
        pull = hub.pulls[number]
        after = linkage(pull["head"]["ref"], pull["body"])
        assert (after.issue, after.target) == (before.issue, before.target)
        assert not re.search(r"#[569]\b|issues/9|@bo|<!-- a", pull["body"])


@pytest.mark.parametrize("change", ["push", "approval", "hold"])
def test_a_late_change_keeps_the_old_pull_request_and_withdraws_the_copy(hub, change) -> None:
    hub.add()

    def api(path, method="GET", body=None):
        answer = hub(path, method, body)
        if (method, path) == ("PUT", f"repos/{REPO}/issues/8/labels"):
            if change == "push":
                hub.pulls[7]["head"]["sha"] = "c" * 40
            elif change == "approval":
                hub.reviews[7] = [_review("APPROVED")]
            else:
                hub.pulls[7]["labels"].append({"name": "do-not-merge"})
        return answer

    outcome = ager(api).run(7)
    assert outcome.status == re_age.SKIPPED and "closed its replacement #8" in outcome.text
    assert hub.pulls[7]["state"] == "open" and hub.pulls[8]["state"] == "closed"


def test_an_approval_that_lands_before_the_claim_stops_the_re_age(hub) -> None:
    hub.add()

    class Approved(Leases):
        def acquire(self, number):
            hub.reviews[7] = [_review("APPROVED")]
            return "token"

    assert "approved" in ager(hub, Approved()).run(7).text
    assert hub.writes == []


def test_a_rerun_leaves_a_replacement_a_worker_already_took(hub) -> None:
    hub.add()
    hub.crash_on = "POST issues/7/comments"
    ager(hub).run(7)
    hub.pulls[8]["labels"] = [{"name": "factory:building"}, {"name": "factory:12"}]
    assert ager(hub).run(7).status == re_age.RE_AGED
    assert hub.labels(8) == {"factory:building", "factory:12"}


def test_a_push_after_a_crash_does_not_open_a_second_replacement(hub) -> None:
    hub.add()
    hub.crash_on = "POST issues/7/comments"
    ager(hub).run(7)
    hub.pulls[7]["head"]["sha"] = "c" * 40
    assert "#8 already replaces an earlier commit" in ager(hub).run(7).text
    assert sorted(hub.pulls) == [7, 8]


def test_a_conflict_changes_only_the_priority_label(hub) -> None:
    labels = ("factory:12", "factory:building", "ralph-priority:low")
    hub.add(mergeable=False, merge_commit_sha=None, labels=[{"name": name} for name in labels])
    hub.moved = ["db.rs", *(f"f{n}" for n in range(re_age.COMPARE_LIMIT))]
    outcome = ager(hub).run(7)
    assert hub.labels(7) == {"factory:12", "factory:building", "ralph-priority:critical"}
    assert not any(method == "PUT" for method, _ in hub.writes)
    assert "there may be more" in outcome.text and "there may be more" in hub.comments[7][0]["body"]


def test_the_old_approval_label_is_not_copied(hub) -> None:
    hub.add(labels=[{"name": "factory:review"}, {"name": "factory:approved"}])
    ager(hub).run(7)
    assert "factory:approved" not in hub.labels(8)


def test_long_findings_are_cut_to_what_github_accepts(hub) -> None:
    hub.add(body="x" * 60_000 + "\n\nCloses #5.")
    hub.reviews[7] = [{**_review("CHANGES_REQUESTED"), "body": "y" * 60_000}]
    ager(hub).run(7)
    body = hub.pulls[8]["body"]
    assert len(body) <= re_age_text.BODY_LIMIT and "Cut to fit" in body
    assert linkage("x", body).issue == 5


def test_the_scheduled_run_takes_the_oldest_first_and_stops_at_its_limit(
    hub, tmp_path, monkeypatch, capsys
) -> None:
    for number, digit in ((7, "a"), (8, "b"), (9, "c")):
        hub.add(number, head={"sha": digit * 40, "ref": f"fix/{number}",
                              "repo": {"full_name": REPO}})  # fmt: skip
    rows = [
        {"pr": 7, "status": "stale-preserved", "age_seconds": 10},
        {"pr": 8, "status": "not-stale", "age_seconds": 99},
        {"pr": 9, "status": "stale-preserved", "age_seconds": 20},
    ]
    report = tmp_path / "stale.json"
    report.write_text(json.dumps({"results": rows}))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(re_age, "gh_api", hub)
    monkeypatch.setattr(re_age, "leases_for", lambda *_: Leases())
    assert re_age.main(["--report", str(report), "--holder", "t", "--max", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["pr"] == 9
    assert hub.pulls[7]["state"] == "open" and hub.pulls[9]["state"] == "closed"
    # The replacement goes stale in turn: the run says so where an operator looks.
    report.write_text(json.dumps({"results": [{**rows[0], "pr": 10}]}))
    assert re_age.main(["--report", str(report), "--holder", "t"]) == 0
    assert "::warning title=Pull request went stale again::PR #10" in capsys.readouterr().err


def test_the_dispatcher_re_ages_only_with_a_token_that_starts_checks() -> None:
    path = ROOT / ".github/workflows/fixed-model-factory-dispatch.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])]
    names = [step.get("name") for step in steps]
    step = steps[names.index("Re-age stale pull requests")]
    assert step["env"]["GH_TOKEN"] == "${{ secrets.PR_REBASE_TOKEN }}"
    assert "main_health.outputs.state != 'red'" in step["if"]
    assert names.index("Review aged PRs with Jev without discarding code") < names.index(
        "Re-age stale pull requests"
    )
