from __future__ import annotations

from typing import Any

import pytest
from tests.test_factory_line_review import FILES, REVIEWED_HEAD, FakeGitHub, record, review, wire


class Inventory(FakeGitHub):
    def __init__(self, count: object, pages: list[object], head: str = REVIEWED_HEAD) -> None:
        super().__init__()
        self.count, self.pages, self.head = count, pages, head

    def __call__(self, args: list[str], *, input_json: object = None, **_kw: object) -> object:
        path = args[-1]
        if path.endswith("/pulls/7"):
            return {"head": {"sha": self.head}, "changed_files": self.count}
        if "/files?" in path:
            if "--slurp" in args:
                return self.pages
            page = int(path.rsplit("page=", 1)[1])
            return self.pages[page - 1]
        return super().__call__(args, input_json=input_json)


@pytest.mark.parametrize(
    ("count", "pages", "head"),
    [
        (2, [FILES[:1]], REVIEWED_HEAD),
        (2, [[FILES[0], FILES[0]]], REVIEWED_HEAD),
        (2, [[FILES[0], None]], REVIEWED_HEAD),
        (None, [FILES], REVIEWED_HEAD),
        (True, [FILES[:1]], REVIEWED_HEAD),
        (2, [FILES], "b" * 40),
        (3001, [FILES], REVIEWED_HEAD),
    ],
)
def test_unproven_inventory_returns_to_review_without_publication(
    monkeypatch: pytest.MonkeyPatch, count: object, pages: list[object], head: str
) -> None:
    github = Inventory(count, pages, head)
    module, _, _ = wire(monkeypatch, record(), github)
    assert review(module, "approve")["status"] == "review-diff-unavailable"
    assert not github.posted and not github.resolved


def test_complete_two_page_inventory_preserves_review(monkeypatch: pytest.MonkeyPatch) -> None:
    files: list[dict[str, Any]] = [{"filename": f"f{i}", "status": "added"} for i in range(101)]
    github = Inventory(101, [files[:100], files[100:]])
    module, _, _ = wire(monkeypatch, record(), github)
    assert review(module, "approve")["status"] == "ready"
    assert len(github.posted) == 1


def test_head_change_during_pagination_stops_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    class MovingHead(Inventory):
        def __call__(self, args: list[str], *, input_json: object = None, **_kw: object) -> object:
            result = super().__call__(args, input_json=input_json)
            if "/files?" in args[-1]:
                self.head = "b" * 40
            return result

    github = MovingHead(2, [FILES])
    module, _, _ = wire(monkeypatch, record(), github)
    assert review(module, "approve")["status"] == "review-diff-unavailable"
    assert not github.posted and not github.resolved
