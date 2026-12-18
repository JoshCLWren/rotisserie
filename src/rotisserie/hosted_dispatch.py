"""HTTPS dispatch boundary for a single configured hosted Rotisserie control room.

Mount `application` at the dashboard API prefix in a production WSGI server.
No listening socket, operator credentials, or workflow is activated on import.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit
from wsgiref.types import StartResponse, WSGIEnvironment

from rotisserie.control_contract import (
    MAX_BODY,
    WRITE_OPERATIONS,
    InvalidRequest,
    read_batch,
    request_id,
    write_command,
)

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
_LIMIT = 20_000
Transport = Callable[[str, str, str, dict[str, str], bytes | None], tuple[int, bytes]]


@dataclass(frozen=True)
class Settings:
    repository: str
    origin: str
    session_url: str
    writes: frozenset[str]
    token: str = field(repr=False)

    @classmethod
    def load(cls, env: Mapping[str, str]) -> Settings:
        repo = env.get("ROTISSERIE_DISPATCH_REPO", "")
        origin = env.get("ROTISSERIE_DASHBOARD_ORIGIN", "")
        session = env.get("ROTISSERIE_ADMIN_SESSION_URL", "")
        enabled = env.get("ROTISSERIE_DISPATCH_WRITES", "")
        writes = frozenset(enabled.split(",")) if enabled else frozenset()
        token = env.get("ROTISSERIE_DISPATCH_TOKEN", "")
        if not (_REPO.fullmatch(repo) and token and writes <= WRITE_OPERATIONS):
            raise ValueError("Dispatch configuration unavailable")
        for url in (origin, session):
            parts = urlsplit(url)
            if parts.scheme != "https" or not _HOST.fullmatch(parts.netloc):
                raise ValueError("Invalid dispatch origin")
        if origin != f"https://{urlsplit(origin).netloc}":
            raise ValueError("Expected dashboard origin without path")
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9_-]+)*/session", session):
            raise ValueError("Expected fixed HTTPS session endpoint")
        return cls(repo, origin, session, writes, token)


def _https(
    host: str, method: str, path: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    # Direct TLS only. Never follow redirects, retry dispatches, or relay credentials between hosts.
    conn = http.client.HTTPSConnection(host, timeout=10)
    try:
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        if response.status != 200:
            return response.status, b""
        try:
            data = response.read(_LIMIT + 1)
        except (OSError, http.client.HTTPException):
            # A 200 already accepted the dispatch. Missing body means no known run ID;
            # the same missing body from the session verifier can never authorize.
            data = b""
        return response.status, data if len(data) <= _LIMIT else b""
    finally:
        conn.close()


class Refused(Exception):
    def __init__(self, code: HTTPStatus, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def _invalid_constant(_: str) -> None:
    raise ValueError("Invalid JSON number")


def _object(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw, parse_constant=_invalid_constant)
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    return data


def _verify(settings: Settings, bearer: str, transport: Transport) -> None:
    if not re.fullmatch(r"Bearer [A-Za-z0-9._~-]{1,4096}", bearer):
        raise Refused(HTTPStatus.UNAUTHORIZED, "Sign in with GitHub first")
    authority = urlsplit(settings.session_url)
    status, raw = transport(
        authority.netloc,
        "GET",
        authority.path,
        {"Authorization": bearer, "Origin": settings.origin, "Accept": "application/json"},
        None,
    )
    if status in (401, 403):
        raise Refused(HTTPStatus(status), "Administrator session refused")
    if status == 200:
        try:
            profile = _object(raw)
            expires = profile.get("expires_at")
            now = time.time()
            if (
                profile.get("authenticated") is True
                and isinstance(profile.get("github_id"), str)
                and re.fullmatch(r"[1-9][0-9]{0,19}", profile["github_id"])
                and type(expires) is int
                and now < expires <= now + 20 * 60
            ):
                return
        except (ValueError, RecursionError):
            pass
    raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, "Administrator verification unavailable")


def _dispatch(
    env: WSGIEnvironment, settings: Settings, transport: Transport
) -> tuple[HTTPStatus, dict[str, Any]]:
    if env.get("PATH_INFO") != "/dispatch":
        raise Refused(HTTPStatus.NOT_FOUND, "Not found")
    if env.get("wsgi.url_scheme") != "https" or env.get("HTTP_ORIGIN") != settings.origin:
        raise Refused(HTTPStatus.FORBIDDEN, "Invalid dashboard origin")
    if env.get("REQUEST_METHOD") == "OPTIONS":
        return HTTPStatus.NO_CONTENT, {}
    if env.get("REQUEST_METHOD") != "POST":
        raise Refused(HTTPStatus.METHOD_NOT_ALLOWED, "Expected POST")
    _verify(settings, str(env.get("HTTP_AUTHORIZATION", "")), transport)
    if str(env.get("CONTENT_TYPE", "")).partition(";")[0].strip().lower() != "application/json":
        raise Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Expected application/json")
    length = str(env.get("CONTENT_LENGTH", ""))
    if not re.fullmatch(r"[0-9]{1,9}", length) or not 0 < int(length) <= MAX_BODY:
        raise Refused(HTTPStatus.BAD_REQUEST, "Missing or excessive command length")
    raw = env["wsgi.input"].read(int(length))
    try:
        if len(raw) != int(length):
            raise InvalidRequest("Incomplete request")
        serialized = raw.decode("utf-8")
        command = _object(raw)
        if command.keys() & {"repository", "repo", "ref", "workflow", "workflow_id", "url"}:
            raise InvalidRequest("Dispatch target is not a request parameter")
        correlation = request_id(command)
        operation = command.get("operation")
        if operation == "read":
            read_batch(command, trusted=True)
            workflow = "rotisserie-operator-read.yml"
        elif isinstance(operation, str) and operation in settings.writes:
            write_command(command)
            workflow = "rotisserie-operator.yml"
        else:
            raise InvalidRequest("Operation not enabled")
    except (ValueError, RecursionError) as error:
        raise Refused(HTTPStatus.BAD_REQUEST, "Invalid or disabled operator command") from error
    endpoint = f"/repos/{settings.repository}/actions/workflows/{workflow}/dispatches"
    status, reply = transport(
        "api.github.com",
        "POST",
        endpoint,
        {
            "Authorization": f"Bearer {settings.token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "Rotisserie-operator",
            "X-GitHub-Api-Version": "2026-03-10",
        },
        json.dumps({"ref": "main", "inputs": {"request": serialized}}).encode(),
    )
    if status not in (200, 204):
        raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, "GitHub dispatch unavailable")
    run_id = None
    if status == 200:
        try:
            value = _object(reply).get("workflow_run_id")
            if type(value) is int and 0 < value < 2**64:
                run_id = value
        except (ValueError, RecursionError):
            pass
    actions = f"https://github.com/{settings.repository}/actions"
    url = f"{actions}/runs/{run_id}" if run_id is not None else None
    return HTTPStatus.ACCEPTED, {
        "result": "accepted",
        "request_id": correlation or None,
        "run_id": run_id,
        "run_url": url,
        "exit_code": 0,
        "scheduler_url": url or f"{actions}/workflows/{workflow}",
    }


def _serve(
    env: WSGIEnvironment, start: StartResponse, config: Mapping[str, str], transport: Transport
) -> list[bytes]:
    headers = [
        ("Content-Type", "application/json"),
        ("Cache-Control", "no-store"),
        ("Referrer-Policy", "no-referrer"),
        ("Vary", "Origin"),
    ]
    try:
        settings = Settings.load(config)
        if env.get("HTTP_ORIGIN") == settings.origin:
            headers.extend(
                [
                    ("Access-Control-Allow-Origin", settings.origin),
                    ("Access-Control-Allow-Methods", "POST, OPTIONS"),
                    ("Access-Control-Allow-Headers", "Authorization, Content-Type"),
                ]
            )
        code, payload = _dispatch(env, settings, transport)
    except Refused as exc:
        code, payload = exc.code, {"detail": str(exc)}
    except (OSError, ValueError, http.client.HTTPException):
        code, payload = HTTPStatus.SERVICE_UNAVAILABLE, {"detail": "Dispatch service unavailable"}
    start(f"{code.value} {code.phrase}", headers)
    return [b"" if code == HTTPStatus.NO_CONTENT else json.dumps(payload).encode()]


def application(env: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
    """The deployable endpoint. Configuration is server-owned, never taken from the request."""
    return _serve(env, start_response, os.environ, _https)
