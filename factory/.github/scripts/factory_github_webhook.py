#!/usr/bin/env python3
"""Receive GitHub webhooks and record them in the factory store (record only).

Runs on the computer that hosts the store. Each delivery must carry a valid
``X-Hub-Signature-256`` for the secret in ``FACTORY_WEBHOOK_SECRET_FILE``.
The required trusted ``--repo OWNER/REPO`` argument limits writes to that
repository, even if another repository uses the same webhook secret.
Handout retry history reads issue_comment rows.
factory_github_catchup.py compares these rows and recovers gaps.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypeGuard

import factory_libsql as libsql

RETENTION_SECONDS = 7 * 86400
MAX_BYTES = 25 * 1024 * 1024  # GitHub's own payload cap
# Repeated in every payload and never needed to rebuild item state.
DROPPED = ("repository", "organization", "enterprise", "installation")


def signed(secret: bytes, body: bytes, signature: str) -> bool:
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


def valid_repo(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", value) is not None
        and value.split("/", 1)[1] not in (".", "..")
    )


def row(delivery: str, event: str, payload: Mapping[str, Any], repo: str) -> dict[str, Any]:
    subject = payload.get("pull_request") or payload.get("issue") or {}
    check = payload.get("check_run") or payload.get("check_suite") or {}
    head = (subject.get("head") or {}).get("sha") or check.get("head_sha") or payload.get("sha")
    linked = check.get("pull_requests") or [{}]
    return {
        "id": delivery,
        "repo": repo,
        "event": event,
        "action": str(payload.get("action") or ""),
        "number": subject.get("number") or linked[0].get("number"),
        "head": str(head or ""),
        "payload": json.dumps(
            {k: v for k, v in payload.items() if k not in DROPPED}, separators=(",", ":")
        ),
    }


def record(
    store: libsql.Store, delivery: str, event: str, payload: Mapping[str, Any], repo: str
) -> None:
    now = int(time.time())
    store.batch(
        [
            (
                "INSERT INTO factory_github_delivery"
                " (delivery_id, repo, event, action, number, head_sha, received_at, payload)"
                " VALUES (:id, :repo, :event, :action, :number, :head, :now, :payload)"
                " ON CONFLICT (delivery_id) DO NOTHING",
                row(delivery, event, payload, repo) | {"now": now},
            ),
            # Pruning is global. Track actual comment loss per repository in
            # the same transaction, even when another repo triggered cleanup.
            (
                """
                INSERT INTO factory_cursor (repo, name, cursor_at, updated_at)
                SELECT lower(repo), 'issue-comment-pruned', max(received_at), :now
                FROM factory_github_delivery INDEXED BY idx_factory_github_delivery_received
                WHERE received_at < :old AND event = 'issue_comment'
                GROUP BY lower(repo)
                ON CONFLICT (repo, name) DO UPDATE SET
                    cursor_at = excluded.cursor_at, updated_at = excluded.updated_at
                WHERE excluded.cursor_at > factory_cursor.cursor_at
                """,
                {"old": now - RETENTION_SECONDS, "now": now},
            ),
            (
                "DELETE FROM factory_github_delivery WHERE received_at < :old",
                {"old": now - RETENTION_SECONDS},
            ),
        ]
    )


class Server(ThreadingHTTPServer):
    def __init__(
        self, address: tuple[str, int], secret: bytes, store: libsql.Store, repo: str
    ) -> None:
        if not valid_repo(repo):
            raise ValueError("the allowed repository must be OWNER/REPO")
        self.repo = repo
        super().__init__(address, Handler)
        self.secret = secret
        self.store = store


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 30

    def do_POST(self) -> None:
        self.send_response(self._accept())
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _accept(self) -> int:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > MAX_BYTES:
            return 413
        body = self.rfile.read(int(length))
        if not signed(self.server.secret, body, self.headers.get("X-Hub-Signature-256", "")):
            return 401
        delivery = self.headers.get("X-GitHub-Delivery", "")
        event = self.headers.get("X-GitHub-Event", "")
        try:
            payload = json.loads(body)
        except ValueError:
            return 400
        if not (delivery and event and isinstance(payload, dict)):
            return 400
        repository = payload.get("repository")
        repo = repository.get("full_name") if isinstance(repository, dict) else None
        if not valid_repo(repo):
            return 400
        if repo.casefold() != self.server.repo.casefold():
            return 403
        try:
            record(self.server.store, delivery, event, payload, self.server.repo)
        except libsql.StoreError as error:
            print(f"delivery {delivery} not stored: {error}", file=sys.stderr)
            return 503
        return 204


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--repo", required=True, help="allowed GitHub OWNER/REPO")
    args = parser.parse_args()
    if not valid_repo(args.repo):
        parser.error("--repo must be OWNER/REPO")
    secret = Path(os.environ["FACTORY_WEBHOOK_SECRET_FILE"]).read_bytes().strip()
    if not secret:
        raise SystemExit("the webhook secret is empty")
    store = libsql.connect()
    libsql.ensure_schema(store, source="github-webhook")
    Server(("127.0.0.1", args.port), secret, store, args.repo).serve_forever()
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
