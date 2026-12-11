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


@pytest.mark.parametrize("body", [
    "```markdown\n- **Issue type:** docs-only\n```",
    "~~~markdown\nIssue type: docs-only\n~~~",
    "  ````\n```\nIssue type: docs-only\n````",
    "```\n``` extra\nIssue type: docs-only",
    "    **Issue type**: docs-only",
    "\t- **Issue type:** docs-only",
])
def test_code_examples_cannot_select_a_nonimplementation_type(body):
    assert delivery.is_implementation_issue(body)
    assert not delivery.is_implementation_issue("Work type: docs-only\n\n" + body)


def test_declaration_after_closing_fence_is_still_authoritative():
    assert not delivery.is_implementation_issue("~~~\nexample\n~~~~\n\n- **Issue type:** docs-only")


@pytest.mark.parametrize("body", [
    "<!-- Issue type: docs-only -->",
    "<!--\n- **Issue type:** docs-only\n-->",
    "Some text <!-- invisible note\n**Issue type**: docs-only\n-->",
    "<!--\n```\n-->\n<!--\nWork type: planning",
])
def test_invisible_comments_cannot_select_a_nonimplementation_type(body):
    assert delivery.is_implementation_issue(body)
    assert not delivery.is_implementation_issue("  Work type: docs-only\n\n" + body)


@pytest.mark.parametrize("spaces", [1, 2, 3])
def test_valid_markdown_indentation_for_top_level_types(spaces):
    assert not delivery.is_implementation_issue(
        "<!-- old example\nWork type: implementation\n-->\n\n" + " " * spaces + "- **Issue type:** docs-only"
    )


def test_html_comment_syntax_inside_a_fence_does_not_hide_following_declaration():
    assert not delivery.is_implementation_issue("```html\n<!--\n```\nWork type: docs-only")


def test_html_comment_syntax_inside_indented_code_does_not_hide_real_declaration():
    assert not delivery.is_implementation_issue("    <!-- sample\n\n- Issue type: docs-only")


def test_adjacent_comment_spans_keep_hidden_declarations_out_of_delivery_policy():
    body = "<!-- first\n--><!-- second --> <!-- third\nIssue type: docs-only\n-->"
    assert delivery.is_implementation_issue(body)
    assert not delivery.is_implementation_issue(body + "\n\nIssue type: docs-only")


def test_visible_suffix_after_adjacent_inline_comments_is_still_read():
    assert not delivery.is_implementation_issue("<!-- first --><!-- second -->Issue type: docs-only")
    assert delivery.is_implementation_issue("Text <!-- comment -->Issue type: docs-only")
