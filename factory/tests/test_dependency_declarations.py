"""Repository-scoped dependency declaration grammar."""

import scripts.factory_eligibility as eligibility


def test_issue_list_dependency_grammar_and_repo_identity() -> None:
    import _rotisserie_native as native

    for body, expected in [
        ("Depends on:#12", {(None, 12)}),
        ("Depends on [#5](https://github.com/a/b/issues/5)", {("a/b", 5)}),
        ("After #12", {(None, 12)}),
        ("- Depends on #12 and #34", {(None, 12), (None, 34)}),
        ("* Blocked by #1,#2, and #3", {(None, 1), (None, 2), (None, 3)}),
        ("Requires #1 & #2.", {(None, 1), (None, 2)}),
        (
            "Waits on Acme/Api#12 and https://github.com/Other/Code/issues/12",
            {("acme/api", 12), ("other/code", 12)},
        ),
        ("Depends on:\n- #12, acme/api#13\n* #14", {(None, 12), ("acme/api", 13), (None, 14)}),
        ("The panel loads after #12 lands. We depend on #34.", set()),
        ("Depends on https://not-github.example/a/b/issues/8", set()),
    ]:
        assert native.declared_issue_refs(body) == expected
        assert native.parse_declared_dependencies(body) == {
            n for repo, n in expected if repo is None
        }


def test_issue_link_suffix_never_substitutes_foreign_identity() -> None:
    import _rotisserie_native as native

    for link in (
        "https://github.com/acme/other/issues/12?notification_referrer_id=42",
        "https://github.com/acme/other/issues/12#issuecomment-42",
        "https://github.com/acme/other/issues/12?x=1&y=2#issuecomment-42",
    ):
        for reference in (link, f"[#12]({link})"):
            assert native.declared_issue_refs(f"Depends on {reference} and #7") == {
                ("acme/other", 12),
                (None, 7),
            }


def test_qualified_current_repository_reference_blocks_actual_eligibility() -> None:
    verdict = eligibility.explain_issue_eligibility(
        number=14,
        state="OPEN",
        labels={"factory:unowned"},
        body="Depends on [#12](https://github.com/Acme/Widgets/issues/12)",
        open_numbers={12, 14},
        repository="acme/widgets",
    )
    assert not verdict.eligible
    assert verdict.reasons == ("unresolved dependencies: #12",)


def test_foreign_reference_never_blocks_equal_local_number() -> None:
    verdict = eligibility.explain_issue_eligibility(
        number=14,
        state="OPEN",
        labels={"factory:unowned"},
        body="Depends on [#12](https://github.com/acme/other/issues/12#issuecomment-42)",
        open_numbers={12, 14},
        repository="acme/widgets",
    )
    assert verdict.eligible


def test_candidate_ranking_and_graph_keep_current_repository_edges() -> None:
    import factory_deps
    from factory_work_policy_candidates import build_candidates

    rows = [
        {
            "number": 12,
            "state": "OPEN",
            "title": "Prerequisite",
            "body": "",
            "labels": [{"name": "factory:unowned"}],
        },
        {
            "number": 14,
            "state": "OPEN",
            "title": "Dependent",
            "body": "Depends on [#12](https://github.com/Acme/Widgets/issues/12#issuecomment-42)",
            "labels": [{"name": "factory:unowned"}],
        },
    ]
    assert factory_deps.graph(rows, repository="acme/widgets").blockers(14) == (12,)
    assert factory_deps.graph(rows, repository="acme/other").blockers(14) == ()
    assert 14 not in {c.number for c in build_candidates(rows, [], repository="acme/widgets")}
    assert 14 in {c.number for c in build_candidates(rows, [], repository="acme/other")}


def test_dispatch_precheck_and_ralph_selector_use_current_repository() -> None:
    from factory_dispatch_precheck import decide
    from scripts.next_task import explain_issue

    body = "Depends on [#12](https://github.com/acme/widgets/issues/12?x=1#issuecomment-42)"
    rows = {
        12: {"number": 12, "state": "open", "body": ""},
        14: {"number": 14, "state": "open", "body": body},
    }
    allowed, reason = decide("issue:14", rows.__getitem__, "acme/widgets")
    assert not allowed and "#12" in reason
    assert decide("issue:14", rows.__getitem__, "acme/other")[0]
    payload = {
        "number": 14,
        "body": body,
        "title": "Dependent",
        "labels": [{"name": "ralph-task"}, {"name": "ralph-status:pending"}],
        "url": "https://github.com/acme/widgets/issues/14",
    }
    assert not explain_issue(payload, open_numbers={12, 14})["eligible"]
    payload["url"] = "https://github.com/acme/other/issues/14"
    assert explain_issue(payload, open_numbers={12, 14})["eligible"]
