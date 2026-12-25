from __future__ import annotations

import pytest

from rotisserie.domain.epic_preview import missing_link_plan


def test_plan_uses_database_ids_and_preserves_all_other_links() -> None:
    assert missing_link_plan(
        900, {12: 1200, 11: 1100}, [(12, 1200, True), (11, 9100, False), (54, 5400, True)]
    ) == [
        {"number": 11, "issue_id": 1100},
    ]
    assert missing_link_plan(900, {12: 1200, 11: 1100}, [(11, 1100, True), (12, 1200, True)]) == []


@pytest.mark.parametrize("bad_id", [None, True, 0, -1, "1100", 900, 1200])
def test_bad_child_id_fails_closed(bad_id: object) -> None:
    with pytest.raises(ValueError, match="issue ID"):
        missing_link_plan(900, {11: bad_id, 12: 1200}, [])


@pytest.mark.parametrize(
    "existing", [[(11, 9999, True)], [(11, 1100, False)], [(54, 1100, True)], [(11, None, True)]]
)
def test_conflicting_existing_identity_fails_closed(
    existing: list[tuple[int, object, bool]],
) -> None:
    with pytest.raises(ValueError, match="issue ID"):
        missing_link_plan(900, {11: 1100}, existing)


@pytest.mark.parametrize(
    "existing",
    [
        [(11, 1100, True), (11, 1100, True)],
        [(54, 5400, True), (54, 5401, True)],
        [(54, 5400, True), (55, 5400, True)],
        [(11, 9100, False), (12, 9100, False)],
        [(54, 5400, True), (11, 5400, False)],
    ],
)
def test_duplicate_existing_link_identity_fails_closed(
    existing: list[tuple[int, object, bool]],
) -> None:
    with pytest.raises(ValueError, match="issue ID"):
        missing_link_plan(900, {11: 1100, 12: 1200}, existing)
