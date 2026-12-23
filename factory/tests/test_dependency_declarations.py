"""Repository-scoped dependency declaration grammar."""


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
