"""Read-only hosted control-room route, mounted only by an explicit deployment."""

from __future__ import annotations

import http.client
import json
import re
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import Enum
from http import HTTPStatus
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit
from wsgiref.types import StartResponse, WSGIEnvironment

GITHUB = "api.github.com"
OPERATOR_PATHS = (
    ".github/workflows/rotisserie-operator-read.yml",
    ".github/workflows/rotisserie-operator.yml",
)
_API_LIMIT = 256 * 1024
_RESULT_LIMIT = 1024 * 1024
_U64_MAX = (1 << 64) - 1
_STORAGE = (".blob.core.windows.net", ".actions.githubusercontent.com")
_BEARER = re.compile(r"Bearer [A-Za-z0-9._~-]{1,4096}")


# Callers supply a trusted, repository-aware session verifier, never a client claim.
class SessionDecision(Enum):
    ADMIN = "admin"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"


VerifySession = Callable[[str, str], SessionDecision]
Get = Callable[[str, str, dict[str, str], int], tuple[int, str | None, bytes]]


@dataclass(frozen=True)
class RunSettings:
    repository: str
    origin: str
    actions_read_token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._-]*", self.repository
        ):
            raise ValueError("Expected one configured GitHub repository")
        if not re.fullmatch(r"https://[A-Za-z0-9][A-Za-z0-9.-]*", self.origin):
            raise ValueError("Expected one HTTPS dashboard origin")
        token = self.actions_read_token
        if not token or not all(33 <= ord(char) <= 126 for char in token):
            raise ValueError("Actions read credential unavailable")


@dataclass(frozen=True)
class RunResponse:
    run_id: int
    run_url: str
    status: str | None
    conclusion: str | None
    result: Any


class RunNotFound(Exception):
    pass


class RunUnavailable(Exception):
    pass


def _https_get(
    host: str, target: str, headers: dict[str, str], limit: int
) -> tuple[int, str | None, bytes]:
    connection = http.client.HTTPSConnection(host, timeout=10)
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        body = response.read(limit + 1) if 200 <= response.status < 300 else b""
        return response.status, response.getheader("Location"), body
    finally:
        connection.close()


def _constant(_: str) -> None:
    raise ValueError("Invalid JSON number")


def _json(raw: bytes) -> Any:
    # Also reject 1e400 and similar values that decode as infinities.
    value = json.loads(raw, parse_constant=_constant)
    json.dumps(value, allow_nan=False)
    return value


def _download_target(location: str | None) -> tuple[str, str]:
    # Pin signed artifact downloads to GitHub's storage hosts; no second redirect.
    if not location or not location.isascii() or any(ord(char) < 33 for char in location):
        raise RunUnavailable
    try:
        parsed = urlsplit(location)
        host = parsed.hostname or ""
    except ValueError as error:
        raise RunUnavailable from error
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != host
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
        or not any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _STORAGE)
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or parsed.fragment
    ):
        raise RunUnavailable
    return host, parsed.path + ("?" + parsed.query if parsed.query else "")


def _artifact_result(raw: bytes) -> Any:
    if not raw.startswith(b"PK"):
        return _json(raw)
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        entries = [item for item in archive.infolist() if not item.is_dir()]
        if not entries:
            return None
        if len(entries) != 1:
            raise RunUnavailable
        item = entries[0]
        if (
            max(item.file_size, item.compress_size) > _RESULT_LIMIT
            or item.flag_bits & 1
            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            raise RunUnavailable
        with archive.open(item) as handle:
            data = handle.read(_RESULT_LIMIT + 1)
        if len(data) > _RESULT_LIMIT or len(data) != item.file_size:
            raise RunUnavailable
    return _json(data)


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value <= _U64_MAX


class _RunLookup:
    """Read from a fixed repository, never using the operator's bearer at GitHub."""

    def __init__(self, settings: RunSettings, get: Get) -> None:
        self.settings = settings
        self.get = get
        self.base = f"/repos/{settings.repository}/actions"
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {settings.actions_read_token}",
            "User-Agent": "Rotisserie",
            "X-GitHub-Api-Version": "2026-03-10",
        }

    def _request(
        self, host: str, target: str, headers: dict[str, str], limit: int
    ) -> tuple[int, str | None, bytes]:
        status, location, raw = self.get(host, target, dict(headers), limit)
        if len(raw) > limit:
            raise RunUnavailable
        return status, location, raw

    def _api_object(self, path: str) -> dict[str, Any] | None:
        status, _, data = self._request(GITHUB, self.base + path, self.headers, _API_LIMIT)
        if status == 404:
            return None
        if status != 200:
            raise RunUnavailable
        value = _json(data)
        if not isinstance(value, dict):
            raise RunUnavailable
        return value

    def _result(self, run_id: int) -> Any:
        name = f"rotisserie-operator-{run_id}"
        listing = self._api_object(f"/runs/{run_id}/artifacts?name={name}&per_page=10")
        if listing is None:
            return None
        items = listing.get("artifacts")
        if not isinstance(items, list) or len(items) > 10:
            raise RunUnavailable
        matches = [
            item
            for item in items
            if isinstance(item, dict) and item.get("name") == name and item.get("expired") is False
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise RunUnavailable
        artifact = matches[0]
        identifier = artifact.get("id")
        size = artifact.get("size_in_bytes")
        if not _positive_id(identifier) or type(size) is not int or not 0 <= size <= _RESULT_LIMIT:
            raise RunUnavailable
        status, location, _ = self._request(
            GITHUB, f"{self.base}/artifacts/{identifier}/zip", self.headers, _API_LIMIT
        )
        if status in (404, 410):
            return None
        if status != 302:
            raise RunUnavailable
        host, target = _download_target(location)
        status, _, raw = self._request(host, target, {"User-Agent": "Rotisserie"}, _RESULT_LIMIT)
        if status != 200:
            raise RunUnavailable
        return _artifact_result(raw)

    def read(self, run_id: int) -> RunResponse:
        if not _positive_id(run_id):
            raise RunNotFound
        run = self._api_object(f"/runs/{run_id}")
        if run is None:
            raise RunNotFound
        repository = run.get("repository")
        name = repository.get("full_name") if isinstance(repository, dict) else None
        if (
            not _positive_id(run.get("id"))
            or run["id"] != run_id
            or run.get("path") not in OPERATOR_PATHS
            or not isinstance(name, str)
            or name.lower() != self.settings.repository.lower()
        ):
            raise RunNotFound
        status = run.get("status")
        conclusion = run.get("conclusion")
        if (status is not None and not isinstance(status, str)) or (
            conclusion is not None and not isinstance(conclusion, str)
        ):
            raise RunUnavailable
        return RunResponse(
            run_id,
            f"https://github.com/{self.settings.repository}/actions/runs/{run_id}",
            status,
            conclusion,
            self._result(run_id) if status == "completed" else None,
        )


def create_run_app(
    settings: RunSettings, verify_session: VerifySession, *, get: Get = _https_get
) -> Callable[[WSGIEnvironment, StartResponse], list[bytes]]:
    """Build the opt-in /runs/{run_id} mounted handler; no default auth or deployment."""
    lookup = _RunLookup(settings, get)

    def handle(env: WSGIEnvironment) -> tuple[HTTPStatus, dict[str, Any]]:
        match = re.fullmatch(r"/runs/([^/]+)", env.get("PATH_INFO", ""))
        if match is None:
            return HTTPStatus.NOT_FOUND, {"detail": "Factory run not found"}
        origin = env.get("HTTP_ORIGIN")
        if origin != settings.origin:
            return HTTPStatus.FORBIDDEN, {"detail": "Invalid dashboard origin"}
        method = env.get("REQUEST_METHOD")
        if method == "OPTIONS":
            return HTTPStatus.NO_CONTENT, {}
        if method != "GET":
            return HTTPStatus.METHOD_NOT_ALLOWED, {"detail": "Method not allowed"}
        auth = env.get("HTTP_AUTHORIZATION", "")
        if not _BEARER.fullmatch(auth):
            return HTTPStatus.UNAUTHORIZED, {"detail": "Administrator session required"}
        try:
            decision = verify_session(settings.repository, auth)
            if decision is SessionDecision.UNAUTHENTICATED:
                return HTTPStatus.UNAUTHORIZED, {"detail": "Administrator session required"}
            if decision is SessionDecision.FORBIDDEN:
                return HTTPStatus.FORBIDDEN, {"detail": "Administrator session required"}
            if decision is not SessionDecision.ADMIN:
                raise RunUnavailable
            if not re.fullmatch(r"[0-9]{1,20}", match[1]):
                raise RunNotFound
            return HTTPStatus.OK, asdict(lookup.read(int(match[1])))
        except RunNotFound:
            return HTTPStatus.NOT_FOUND, {"detail": "Factory run not found"}
        except (
            OSError,
            ValueError,
            RecursionError,
            RuntimeError,
            http.client.HTTPException,
            zipfile.BadZipFile,
            zlib.error,
            RunUnavailable,
        ):
            # GitHub auth/rate failures must not sign the dashboard user out.
            return HTTPStatus.SERVICE_UNAVAILABLE, {"detail": "GitHub run lookup unavailable"}

    def app(env: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        status, data = handle(env)
        body = b"" if status is HTTPStatus.NO_CONTENT else json.dumps(data).encode()
        headers = [
            ("Cache-Control", "no-store"),
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Vary", "Origin"),
        ]
        if status is HTTPStatus.METHOD_NOT_ALLOWED:
            headers.append(("Allow", "GET, OPTIONS"))
        if env.get("HTTP_ORIGIN") == settings.origin:
            headers.extend(
                [
                    ("Access-Control-Allow-Origin", settings.origin),
                    ("Access-Control-Allow-Methods", "GET, OPTIONS"),
                    ("Access-Control-Allow-Headers", "Authorization"),
                ]
            )
        start_response(f"{status.value} {status.phrase}", headers)
        return [body]

    return app
