"""Signed deliveries are stored once; unsigned ones are refused."""

import hashlib
import hmac
import json
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import factory_github_webhook as webhook
import factory_libsql as libsql

SECRET = b"test-secret"
PAYLOAD = {
    "action": "opened",
    "repository": {"full_name": "o/r"},
    "pull_request": {"number": 7, "head": {"sha": "abc"}},
}


@pytest.fixture
def server(tmp_path: Path) -> Iterator[webhook.Server]:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    libsql.ensure_schema(store)
    running = webhook.Server(("127.0.0.1", 0), SECRET, store, "o/r")
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield running
    running.shutdown()


def send(
    server: webhook.Server,
    secret: bytes,
    delivery: str = "d1",
    *,
    payload: dict[str, object] | None = None,
) -> int:
    body = json.dumps(PAYLOAD if payload is None else payload).encode()
    signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}/",
        body,
        {
            "X-Hub-Signature-256": signature,
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": "pull_request",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def rows(server: webhook.Server) -> list[libsql.Row]:
    return server.store.read("SELECT * FROM factory_github_delivery ORDER BY delivery_id")


def test_signed_delivery_is_stored_once(server: webhook.Server) -> None:
    assert send(server, SECRET) == 204
    assert send(server, SECRET) == 204
    (row,) = rows(server)
    assert (row["repo"], row["event"], row["action"]) == ("o/r", "pull_request", "opened")
    assert (row["number"], row["head_sha"]) == (7, "abc")
    assert "repository" not in json.loads(row["payload"])


def test_bad_signature_is_refused(server: webhook.Server) -> None:
    assert send(server, b"wrong") == 401
    assert rows(server) == []


def test_old_rows_are_deleted(server: webhook.Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhook.time, "time", lambda: 1_000.0)
    assert send(server, SECRET, "old") == 204
    monkeypatch.setattr(webhook.time, "time", lambda: 1_000.0 + webhook.RETENTION_SECONDS + 1)
    assert send(server, SECRET, "new") == 204
    assert [row["delivery_id"] for row in rows(server)] == ["new"]


def test_delivery_retention_is_one_day() -> None:
    assert webhook.RETENTION_SECONDS == 86_400


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (PAYLOAD | {"repository": {"full_name": "another/repo"}}, 403),
        ({"pull_request": PAYLOAD["pull_request"]}, 400),
        (PAYLOAD | {"repository": {"full_name": 7}}, 400),
        (PAYLOAD | {"repository": "o/r"}, 400),
    ],
)
def test_valid_signature_does_not_authorize_unscoped_delivery(
    server: webhook.Server, payload: dict[str, object], status: int
) -> None:
    assert send(server, SECRET, payload=payload) == status
    assert rows(server) == []


def test_repository_identity_matches_case_insensitively(server: webhook.Server) -> None:
    assert send(server, SECRET, payload=PAYLOAD | {"repository": {"full_name": "O/R"}}) == 204
    assert [row["repo"] for row in rows(server)] == ["o/r"]


@pytest.mark.parametrize("repo", ["", "o", "o/r/extra", "https://o/r", "o/.."])
def test_invalid_allowed_repository_refuses_startup(tmp_path: Path, repo: str) -> None:
    store = libsql.FileStore(tmp_path / "store.sqlite")
    with pytest.raises(ValueError, match="allowed repository"):
        webhook.Server(("127.0.0.1", 0), SECRET, store, repo)


def test_a_delivery_that_cannot_be_stored_is_not_acknowledged(server: webhook.Server) -> None:
    broken = PAYLOAD | {"pull_request": {"number": -1, "head": {"sha": "abc"}}}
    assert send(server, SECRET, payload=broken) == 503
    assert rows(server) == []
