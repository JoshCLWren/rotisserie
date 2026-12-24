"""Native prerequisite pagination must not hide a later open blocker."""

import json
from unittest.mock import patch

import factory_post_merge_closure_github as github
import pytest

FIRST = [{"number": n, "state": "closed"} for n in range(1, 101)]


def test_later_open_dependency_is_not_lost():
    with (
        patch.object(github, "_repo_slug", return_value="owner/repo"),
        patch.object(
            github, "_run_gh", side_effect=[json.dumps(FIRST), '[{"number": 101, "state": "open"}]']
        ),
    ):
        assert github._native_open_blockers(200) == [101]


@pytest.mark.parametrize("second", ["null", "[null]", "{}", '[{"number": 101}]'])
def test_unreadable_later_page_refuses_closure(second):
    with (
        patch.object(github, "_repo_slug", return_value="owner/repo"),
        patch.object(github, "_run_gh", side_effect=[json.dumps(FIRST), second]),
        pytest.raises(RuntimeError),
    ):
        github._native_open_blockers(200)
