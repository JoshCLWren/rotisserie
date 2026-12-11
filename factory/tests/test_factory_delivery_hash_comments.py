"""Behavioral edits to unquoted fragments are not comment-only changes."""

import pytest
from tests.test_factory_implementation_delivery import delivery, patch


@pytest.mark.parametrize(("path", "lines"), [
    (".github/workflows/ci.yml", ["jobs:", "  fetch:", "    steps:", "      - run: curl https://example.org/file#OLD"]),
    ("Makefile", ["fetch:", "\tcurl https://example.org/file#OLD"]),
])
def test_unquoted_fragments_preserve_real_changes_but_ignore_comments(path, lines):
    modified = [line.replace("#OLD", "#NEW") for line in lines]
    assert delivery.pr_delivers_implementation("Fix the URL", [path], patch(path, lines, modified))[0]
    assert not delivery.pr_delivers_implementation(
        "Fix the URL", [path], patch(path, [*lines[:-1], lines[-1] + " # old"], [*lines[:-1], lines[-1] + " # new"]),
    )[0]


@pytest.mark.parametrize("line", [
    "**Issue type**: docs-only",
    "- **Issue type:** docs-only",
    "* **Deliverable type:** test-only",
])
def test_structural_markdown_type_is_recognized(line):
    assert not delivery.is_implementation_issue(line)


@pytest.mark.parametrize("line", [
    "This is a docs-only example, not an issue type.",
    "Issue type: docs-only or implementation",
    "> **Issue type**: docs-only",
])
def test_prose_does_not_override_implementation_requirement(line):
    assert delivery.is_implementation_issue(line)


def test_make_variable_and_toml_hash_comments_without_spaces_still_do_not_count():
    for path, line in (("Makefile", "FLAGS := -Wall"), ("settings.toml", "retries = 2")):
        assert not delivery.pr_delivers_implementation(
            "Fix settings", [path], patch(path, [line + "#old"], [line + "#new"]),
        )[0]
