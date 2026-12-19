from __future__ import annotations

import json
from collections.abc import Callable
from io import BytesIO
from typing import Any
from wsgiref.types import StartResponse, WSGIEnvironment
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from rotisserie.hosted_runs import RunSettings, SessionDecision, create_run_app

REPO = "example/reader"
ORIGIN = "https://dashboard.example"
SESSION = "Bearer test-dashboard-session"
RUN_ID = 42
API = f"/repos/{REPO}/actions"
RUN = f"{API}/runs/{RUN_ID}"
LIST = f"{RUN}/artifacts?name=rotisserie-operator-42&per_page=10"
ZIP = f"{API}/artifacts/70/zip"
STORAGE = "result01.blob.core.windows.net"
DOWNLOAD = "https://" + STORAGE + "/result.zip?sig=signed"
ENVELOPE = {"request_id": "sample-request", "exit_code": 0, "result": {"items": []}}
SETTINGS = RunSettings(REPO, ORIGIN, "test-actions-read")
App = Callable[[WSGIEnvironment, StartResponse], list[bytes]]


class Transport:
    def __init__(self, *responses: tuple[int, str | None, bytes]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str], int]] = []

    def __call__(
        self, host: str, path: str, headers: dict[str, str], limit: int
    ) -> tuple[int, str | None, bytes]:
        self.calls.append((host, path, headers, limit))
        return self.responses.pop(0)


class Session:
    def __init__(self, decision: SessionDecision = SessionDecision.ADMIN) -> None:
        self.decision = decision
        self.calls: list[tuple[str, str]] = []

    def __call__(self, repository: str, header: str) -> SessionDecision:
        self.calls.append((repository, header))
        return self.decision


def request(
    app: App,
    *,
    origin: str | None = ORIGIN,
    auth: str = SESSION,
    path: str = "/runs/42",
    method: str = "GET",
) -> tuple[int, dict[str, str], Any]:
    env: WSGIEnvironment = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "HTTP_AUTHORIZATION": auth,
    }
    if origin is not None:
        env["HTTP_ORIGIN"] = origin
    code = 0
    headers: dict[str, str] = {}

    def write(_: bytes, /) -> None:
        raise AssertionError("Expected a returned WSGI body")

    def start(
        status: str, values: list[tuple[str, str]], _exc_info: Any = None, /
    ) -> Callable[[bytes], None]:
        nonlocal code
        code = int(status.split()[0])
        headers.update(values)
        return write

    body = b"".join(app(env, start))
    return code, headers, json.loads(body) if body else None


def api_json(data: object) -> tuple[int, None, bytes]:
    return 200, None, json.dumps(data).encode()


def run_info(**overrides: object) -> tuple[int, None, bytes]:
    run: dict[str, object] = {
        "id": RUN_ID,
        "path": ".github/workflows/rotisserie-operator-read.yml",
        "repository": {"full_name": REPO},
        "status": "in_progress",
        "conclusion": None,
        "html_url": "https://untrusted.example",
    }
    run.update(overrides)
    return api_json(run)


def result_listing(**overrides: object) -> tuple[int, None, bytes]:
    artifact: dict[str, object] = {
        "name": "rotisserie-operator-42",
        "id": 70,
        "expired": False,
        "size_in_bytes": 500,
    }
    artifact.update(overrides)
    return api_json({"artifacts": [artifact]})


def archive(entries: dict[str, bytes]) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, mode="w", compression=ZIP_DEFLATED) as zip_file:
        for name, contents in entries.items():
            zip_file.writestr(name, contents)
    return stream.getvalue()


def test_origin_method_and_session_denials_never_reach_github() -> None:
    transport = Transport()
    session = Session()
    app = create_run_app(SETTINGS, session, get=transport)
    assert request(app, origin=None)[0] == 403
    status, headers, _ = request(app, origin="https://untrusted.example")
    assert status == 403
    assert "Access-Control-Allow-Origin" not in headers
    code, headers, body = request(app, method="OPTIONS", auth="")
    assert (code, body) == (204, None)
    assert headers["Access-Control-Allow-Origin"] == ORIGIN
    assert headers["Access-Control-Allow-Methods"] == "GET, OPTIONS"
    assert request(app, method="POST")[0] == 405
    assert request(app, auth="")[0] == 401
    assert session.calls == []
    for decision, want in (
        (SessionDecision.UNAUTHENTICATED, 401),
        (SessionDecision.FORBIDDEN, 403),
        (SessionDecision.UNAVAILABLE, 503),
    ):
        session.decision = decision
        assert request(app)[0] == want
    assert session.calls == [(REPO, SESSION)] * 3
    assert not transport.calls


def test_in_progress_has_legacy_response_and_does_not_read_artifacts() -> None:
    transport = Transport(run_info())
    session = Session()
    status, headers, body = request(create_run_app(SETTINGS, session, get=transport))
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert body == {
        "run_id": RUN_ID,
        "run_url": f"https://github.com/{REPO}/actions/runs/42",
        "status": "in_progress",
        "conclusion": None,
        "result": None,
    }
    assert session.calls == [(REPO, SESSION)]
    [(host, target, outbound, limit)] = transport.calls
    assert (host, target, limit) == ("api.github.com", RUN, 256 * 1024)
    assert outbound["Authorization"] == "Bearer test-actions-read"


@pytest.mark.parametrize(
    "override",
    [
        {"path": ".github/workflows/ci.yml"},
        {"path": ".github/workflows/rotisserie-operator-read.yml@feature"},
        {"id": 43},
        {"repository": {"full_name": "example/other"}},
    ],
)
def test_mismatched_id_workflow_or_repository_is_hidden(override: dict[str, object]) -> None:
    transport = Transport(run_info(status="completed", **override))
    assert request(create_run_app(SETTINGS, Session(), get=transport))[0] == 404
    assert len(transport.calls) == 1


@pytest.mark.parametrize("path", ["/runs/0", "/runs/1e5", "/runs/18446744073709551616"])
def test_invalid_ids_never_reach_github(path: str) -> None:
    transport = Transport()
    assert request(create_run_app(SETTINGS, Session(), get=transport), path=path)[0] == 404
    assert not transport.calls


@pytest.mark.parametrize("packed", [False, True])
def test_completed_run_reads_only_its_result_with_no_credentials_at_storage(packed: bool) -> None:
    data = json.dumps(ENVELOPE).encode()
    artifact = archive({"rotisserie-result.json": data}) if packed else data
    transport = Transport(
        run_info(
            path=".github/workflows/rotisserie-operator.yml",
            status="completed",
            conclusion="success",
        ),
        result_listing(),
        (302, DOWNLOAD, b""),
        (200, None, artifact),
    )
    status, _, body = request(create_run_app(SETTINGS, Session(), get=transport))
    assert status == 200
    assert body["result"] == ENVELOPE
    assert body["conclusion"] == "success"
    assert [(host, path) for host, path, _, _ in transport.calls] == [
        ("api.github.com", RUN),
        ("api.github.com", LIST),
        ("api.github.com", ZIP),
        (STORAGE, "/result.zip?sig=signed"),
    ]
    assert transport.calls[-1][2:] == ({"User-Agent": "Rotisserie"}, 1024 * 1024)


@pytest.mark.parametrize("listed", [result_listing(expired=True), (404, None, b"")])
def test_missing_or_expired_artifact_is_null_without_download(
    listed: tuple[int, str | None, bytes],
) -> None:
    transport = Transport(run_info(status="completed"), listed)
    status, _, body = request(create_run_app(SETTINGS, Session(), get=transport))
    assert (status, body["result"]) == (200, None)
    assert len(transport.calls) == 2


@pytest.mark.parametrize(
    "location",
    [
        "http://result01.blob.core.windows.net/test",
        "https://user@result01.blob.core.windows.net/test",
        "https://result01.blob.core.windows.net:444/test",
        "https://blob.core.windows.net.attacker.example/test",
    ],
)
def test_untrusted_artifact_redirect_fails_closed(location: str) -> None:
    transport = Transport(run_info(status="completed"), result_listing(), (302, location, b""))
    assert request(create_run_app(SETTINGS, Session(), get=transport))[0] == 503
    assert len(transport.calls) == 3


@pytest.mark.parametrize(
    "contents",
    [
        archive({"a.json": b"{}", "b.json": b"{}"}),
        archive({"large.json": b" " * (1024 * 1024 + 1)}),
        b" " * (1024 * 1024 + 1),
        b"PK invalid archive",
        b'{"bad": 1e400}',
    ],
)
def test_invalid_or_oversized_result_fails_closed(contents: bytes) -> None:
    transport = Transport(
        run_info(status="completed"), result_listing(), (302, DOWNLOAD, b""), (200, None, contents)
    )
    assert request(create_run_app(SETTINGS, Session(), get=transport))[0] == 503
    assert len(transport.calls) == 4


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_github_failure_is_not_a_dashboard_sign_out(status: int) -> None:
    transport = Transport((status, None, b""))
    assert request(create_run_app(SETTINGS, Session(), get=transport))[0] == 503
    assert len(transport.calls) == 1
