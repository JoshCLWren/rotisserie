"""Paged self-heal history never reads an unreadable page as complete."""

from __future__ import annotations

from typing import Any

import factory_self_heal as heal
import pytest


class PagedHub:
    repo = "acme/widgets"

    def __init__(self, pages: list[object]) -> None:
        self.pages = pages

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        assert path.startswith("pulls?state=open")
        page = int(path.rsplit("page=", 1)[1])
        return self.pages[page - 1] if page <= len(self.pages) else []


def test_open_pulls_never_reads_an_error_page_as_an_empty_inventory() -> None:
    with pytest.raises(ValueError):
        heal.open_pulls(PagedHub([{"message": "rate limited"}]))


def test_open_pulls_never_reads_a_malformed_middle_page_as_complete() -> None:
    full = [{"number": number} for number in range(100)]
    with pytest.raises(ValueError):
        heal.open_pulls(PagedHub([full, {"message": "rate limited"}]))


def test_open_pulls_caps_an_endless_listing() -> None:
    full = [{"number": number} for number in range(100)]
    with pytest.raises(ValueError):
        heal.open_pulls(PagedHub([full] * 31))


def test_gh_cli_comment_history_never_reads_an_unreadable_page_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = heal.GhCli("acme/widgets")
    for body in ('{"message": "rate limited"}', ""):
        monkeypatch.setattr(client, "_run", lambda args, payload=None, body=body: body)
        with pytest.raises(ValueError):
            client.comments(1)
