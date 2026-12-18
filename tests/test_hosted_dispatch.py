"""HTTP-contract tests for the opt-in dispatch gateway, with no network or credentials."""

from __future__ import annotations

import io
import json
import time
from typing import Any
from unittest.mock import Mock, patch
from wsgiref.util import setup_testing_defaults

import pytest

from rotisserie import hosted_dispatch

ORIGIN = "https://operator.example"
BASE = {
    "ROTISSERIE_DASHBOARD_ORIGIN": ORIGIN,
    "ROTISSERIE_ADMIN_SESSION_URL": "https://identity.example/api/session",
    "ROTISSERIE_DISPATCH_REPO": "acme/widgets",
    "ROTISSERIE_DISPATCH_TOKEN": "dispatch-fixture",
}
READ = {"operation": "read", "request_id": "request-1", "reads": [{"name": "why", "query": {}}]}


def authorized() -> tuple[int, bytes]:
    profile = {
        "authenticated": True,
        "github_id": "123",
        "login": "operator",
        "expires_at": int(time.time()) + 300,
    }
    return 200, json.dumps(profile).encode()


def request(
    upstream: Mock,
    command: object = READ,
    *,
    config: dict[str, str] | None = None,
    **overrides: object,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    raw = json.dumps(command).encode()
    env: dict[str, Any] = {}
    setup_testing_defaults(env)
    env.update(
        {
            "PATH_INFO": "/dispatch",
            "REQUEST_METHOD": "POST",
            "wsgi.url_scheme": "https",
            "HTTP_ORIGIN": ORIGIN,
            "HTTP_AUTHORIZATION": "Bearer dashboard-fixture",
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": io.BytesIO(raw),
        }
    )
    env.update(overrides)
    start = Mock()
    with (
        patch.dict(hosted_dispatch.os.environ, config if config is not None else BASE, clear=True),
        patch.object(hosted_dispatch, "_https", upstream),
    ):
        body = b"".join(hosted_dispatch.application(env, start))
    status, headers = start.call_args.args
    return int(status[:3]), dict(headers), json.loads(body) if body else {}


def test_read_routes_only_to_the_configured_repository_and_workflow() -> None:
    upstream = Mock(side_effect=[authorized(), (200, b'{"workflow_run_id":42}')])
    code, headers, answer = request(upstream)
    assert code == 202 and headers["Cache-Control"] == "no-store"
    assert headers["Access-Control-Allow-Origin"] == ORIGIN
    session, github = [c.args for c in upstream.call_args_list]
    assert session[:3] == ("identity.example", "GET", "/api/session")
    assert session[3] == {
        "Authorization": "Bearer dashboard-fixture",
        "Origin": ORIGIN,
        "Accept": "application/json",
    }
    assert github[:3] == (
        "api.github.com",
        "POST",
        "/repos/acme/widgets/actions/workflows/rotisserie-operator-read.yml/dispatches",
    )
    assert github[3]["Authorization"] == "Bearer dispatch-fixture"
    sent = json.loads(github[4])
    assert sent["ref"] == "main" and json.loads(sent["inputs"]["request"]) == READ
    assert answer == {
        "result": "accepted",
        "request_id": "request-1",
        "run_id": 42,
        "exit_code": 0,
        "run_url": "https://github.com/acme/widgets/actions/runs/42",
        "scheduler_url": "https://github.com/acme/widgets/actions/runs/42",
    }


def test_preflight_and_wrong_origin_do_not_contact_either_authority() -> None:
    upstream = Mock()
    assert request(upstream, REQUEST_METHOD="OPTIONS")[0] == 204
    code, headers, _ = request(upstream, HTTP_ORIGIN="https://elsewhere.example")
    assert code == 403 and "Access-Control-Allow-Origin" not in headers
    assert request(upstream, HTTP_AUTHORIZATION="")[0] == 401
    assert request(upstream, PATH_INFO="/runs/42")[0] == 404
    upstream.assert_not_called()


@pytest.mark.parametrize(
    ("verification", "code"),
    [(401, 401), (403, 403), (302, 503), (500, 503), (200, 503)],
)
def test_no_dispatch_on_failed_or_incomplete_auth(verification: int, code: int) -> None:
    upstream = Mock(return_value=(verification, b'{"authenticated":true,"login":"admin"}'))
    assert request(upstream)[0] == code
    assert upstream.call_count == 1


def test_verifier_rejects_an_expired_profile() -> None:
    profile = json.loads(authorized()[1])
    profile["expires_at"] = int(time.time()) - 1
    upstream = Mock(return_value=(200, json.dumps(profile).encode()))
    assert request(upstream)[0] == 503
    assert upstream.call_count == 1


def test_write_requires_explicit_policy_and_valid_command() -> None:
    write = {"operation": "cancel", "target": "pr:7", "request_id": "request-2"}
    disabled = Mock(return_value=authorized())
    assert request(disabled, write)[0] == 400
    assert disabled.call_count == 1

    enabled = {**BASE, "ROTISSERIE_DISPATCH_WRITES": "cancel"}
    invalid = Mock(return_value=authorized())
    assert request(invalid, {**write, "target": "unknown"}, config=enabled)[0] == 400
    assert invalid.call_count == 1
    upstream = Mock(side_effect=[authorized(), (204, b"")])
    code, _, answer = request(upstream, write, config=enabled)
    assert code == 202 and answer["run_id"] is None and answer["request_id"] == "request-2"
    workflow = "https://github.com/acme/widgets/actions/workflows/rotisserie-operator.yml"
    assert answer["scheduler_url"] == workflow
    assert upstream.call_args.args[2].endswith("/rotisserie-operator.yml/dispatches")


@pytest.mark.parametrize("status", [302, 401, 403, 429, 503])
def test_dispatch_refusal_is_never_retried_or_returned_as_a_bad_session(status: int) -> None:
    upstream = Mock(side_effect=[authorized(), (status, b"private upstream details")])
    code, _, answer = request(upstream)
    assert code == 503 and answer == {"detail": "GitHub dispatch unavailable"}
    assert upstream.call_count == 2


def test_invalid_body_or_configuration_cannot_dispatch() -> None:
    upstream = Mock(return_value=authorized())
    assert request(upstream, CONTENT_LENGTH="4097")[0] == 400
    assert request(upstream, {**READ, "reads": [{"name": "arbitrary"}]})[0] == 400
    assert request(upstream, {**READ, "ref": "other"})[0] == 400
    assert upstream.call_count == 3
    upstream.reset_mock()
    assert request(upstream, config={**BASE, "ROTISSERIE_DISPATCH_WRITES": "unknown"})[0] == 503
    assert request(upstream, config={**BASE, "ROTISSERIE_DISPATCH_REPO": "other/../repo"})[0] == 503
    upstream.assert_not_called()


def test_accepted_response_without_valid_run_id_does_not_trigger_another_dispatch() -> None:
    upstream = Mock(side_effect=[authorized(), (200, b"not a GitHub run receipt")])
    code, _, answer = request(upstream)
    assert code == 202 and answer["run_id"] is None
    assert answer["scheduler_url"].endswith("/rotisserie-operator-read.yml")
    assert upstream.call_count == 2


def test_https_transport_never_follows_a_session_or_dispatch_redirect() -> None:
    with patch.object(hosted_dispatch.http.client, "HTTPSConnection") as connect:
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 302
        assert hosted_dispatch._https("authority.example", "GET", "/session", {}, None) == (
            302,
            b"",
        )
        connect.assert_called_once_with("authority.example", timeout=10)
        conn.request.assert_called_once_with("GET", "/session", None, {})
        response.read.assert_not_called()
        conn.close.assert_called_once()
