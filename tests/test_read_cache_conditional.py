"""ETag revalidation: a 304 serves the cached body and costs no quota."""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rotisserie.factory_console.conditional import (
    BUCKET_HOURS,
    COUNTERS_FILE,
    conditional_candidate,
    hourly_figures,
    parse_included,
    read_hourly_buckets,
    record_counters,
)
from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.read_cache import ReadCache, classify

REPO = "acme/widgets"
PATH = f"repos/{REPO}/issues/1"


def endpoint(wire: list[str]) -> str:
    skip = False
    for token in wire[1:]:
        if skip:
            skip = False
            continue
        if token in ("-H", "-f", "-F", "-X", "--method", "--input"):
            skip = True
            continue
        if not token.startswith("-"):
            return token
    raise AssertionError(f"no endpoint in {wire}")


class Server:
    """Fake ``gh`` transport answering ``--include`` GETs with real headers."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[str, str, str]] = {}
        self.calls: list[list[str]] = []
        self.conditionals: list[str | None] = []
        self.error: Exception | None = None

    def __call__(
        self,
        github: GitHub,
        args: Sequence[str],
        stdin: str | None = None,
        allow_exit_one: bool = False,
    ) -> str:
        wire = list(args)
        self.calls.append(wire)
        if self.error is not None:
            raise self.error
        if endpoint(wire) not in self.routes:
            return "{}"
        etag, body, control = self.routes[endpoint(wire)]
        sent = next(
            (
                wire[index + 1].removeprefix("If-None-Match:").strip()
                for index, token in enumerate(wire[:-1])
                if token == "-H" and wire[index + 1].startswith("If-None-Match:")
            ),
            None,
        )
        self.conditionals.append(sent)
        if sent is not None and sent == etag:
            return f"HTTP/2.0 304 Not Modified\r\nEtag: {etag}\r\nCache-Control: {control}\r\n\r\n"
        headers = f"Etag: {etag}\r\n" if etag else ""
        return f"HTTP/2.0 200 OK\r\n{headers}Cache-Control: {control}\r\n\r\n{body}"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    found = Server()
    found.routes[PATH] = ('W/"v1"', json.dumps({"state": "open"}), "private, max-age=60")
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: found(self, args),
    )
    return found


def client(
    tmp_path: Path, *, token: str = "alice-secret", max_age: float = 0, clock: Clock | None = None
) -> GitHub:
    store = ReadCache(
        tmp_path / "gh-reads" / "acme__widgets",
        max_age=max_age,
        clock=clock or Clock(),
    )
    github = GitHub(REPO, env={"GH_TOKEN": token, "HOME": str(tmp_path)})
    github.use_cache(store, reads=True)
    return github


def test_a_304_serves_the_cached_body_without_a_second_download(
    tmp_path: Path, server: Server
) -> None:
    first = client(tmp_path)
    assert first.repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None]

    second = client(tmp_path)
    assert second.repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None, 'W/"v1"']
    assert len(server.calls) == 2
    cache = second.cache
    assert cache is not None
    assert cache.conditional_requests == 1
    assert cache.conditional_hits == 1


def test_a_changed_etag_refetches_and_then_revalidates_the_new_body(
    tmp_path: Path, server: Server
) -> None:
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    server.routes[PATH] = ('W/"v2"', json.dumps({"state": "closed"}), "private, max-age=60")

    assert client(tmp_path).repo_api("issues/1") == {"state": "closed"}
    assert client(tmp_path).repo_api("issues/1") == {"state": "closed"}
    assert server.conditionals == [None, 'W/"v1"', 'W/"v2"']


def test_another_credential_is_never_sent_the_first_credentials_etag(
    tmp_path: Path, server: Server
) -> None:
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    server.routes[PATH] = ('W/"v2"', json.dumps({"state": "closed"}), "private, max-age=60")

    # Even inside a generous --max-age window, bob must not be served
    # alice's body, and must not replay alice's ETag.
    bob = client(tmp_path, token="bob-secret", max_age=3600)
    assert bob.repo_api("issues/1") == {"state": "closed"}
    assert server.conditionals == [None, None]

    entries = list((tmp_path / "gh-reads" / "acme__widgets").glob("*.gz"))
    assert entries
    for entry in entries:
        raw = entry.read_bytes()
        assert b"alice-secret" not in raw
        assert b"bob-secret" not in raw


def test_errors_are_never_cached_and_do_not_replace_a_good_entry(
    tmp_path: Path, server: Server
) -> None:
    server.error = GitHubError("GitHub is down")
    with pytest.raises(GitHubError):
        client(tmp_path).repo_api("issues/1")
    server.error = None
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}

    server.error = GitHubError("GitHub is down again")
    with pytest.raises(GitHubError):
        client(tmp_path).repo_api("issues/1")
    server.error = None
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None, 'W/"v1"']


def test_freshness_uses_the_operator_window_capped_by_the_server(
    tmp_path: Path, server: Server
) -> None:
    clock = Clock()
    assert client(tmp_path, max_age=3600, clock=clock).repo_api("issues/1") == {"state": "open"}

    clock.now += 30  # inside both windows: served without any request
    assert client(tmp_path, max_age=3600, clock=clock).repo_api("issues/1") == {"state": "open"}
    assert len(server.calls) == 1

    clock.now += 31  # past the server's max-age=60: revalidate, get a 304
    assert client(tmp_path, max_age=3600, clock=clock).repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None, 'W/"v1"']


def test_no_store_responses_are_returned_but_never_kept(tmp_path: Path, server: Server) -> None:
    server.routes[PATH] = ('W/"v1"', json.dumps({"state": "open"}), "no-store")
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None, None]
    assert not list((tmp_path / "gh-reads" / "acme__widgets").glob("*.gz"))


def test_a_write_orphans_the_etag_so_the_next_read_is_unconditional(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    writer = client(tmp_path)
    cache = writer.cache
    assert cache is not None
    writer.use_cache(ReadCache(cache.directory), reads=False)
    writer.repo_api("issues/1/labels", method="POST", fields={"labels[]": "x"})

    server.routes[PATH] = ('W/"v1"', json.dumps({"state": "open"}), "private, max-age=60")
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    assert server.conditionals[-1] is None


def test_a_response_without_an_etag_keeps_the_plain_cache_behaviour(
    tmp_path: Path, server: Server
) -> None:
    server.routes[PATH] = ("", json.dumps({"state": "open"}), "private, max-age=60")
    clock = Clock()
    assert client(tmp_path, max_age=60, clock=clock).repo_api("issues/1") == {"state": "open"}
    assert client(tmp_path, max_age=60, clock=clock).repo_api("issues/1") == {"state": "open"}
    assert len(server.calls) == 1
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    assert server.conditionals == [None, None]


def test_the_plain_body_fakes_used_elsewhere_still_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: json.dumps({"ok": True}),
    )
    assert client(tmp_path).repo_api("issues/1") == {"ok": True}
    assert client(tmp_path).repo_api("issues/1") == {"ok": True}


def test_final_entries_still_survive_a_generation_change(tmp_path: Path, server: Server) -> None:
    assert client(tmp_path).repo_api("issues/1", final="v1") == {"state": "open"}
    store = ReadCache(tmp_path / "gh-reads" / "acme__widgets")
    store.invalidate()
    assert client(tmp_path).repo_api("issues/1", final="v1") == {"state": "open"}
    assert len(server.calls) == 1


def test_parse_included_splits_headers_and_preserves_the_body() -> None:
    wire = 'HTTP/2.0 200 OK\r\nEtag: W/"x"\r\nCache-Control: private, max-age=60\r\n\r\n'
    status, headers, body = parse_included(wire + '{"a":1}\n\nrest')
    assert status == 200
    assert headers["etag"] == 'W/"x"'
    assert body == '{"a":1}\n\nrest'
    assert parse_included('{"a": 1}') == (None, {}, '{"a": 1}')


@pytest.mark.parametrize(
    ("args", "candidate"),
    [
        (["api", "repos/acme/widgets/issues/1"], True),
        (["api", "-X", "GET", "search/issues", "-f", "q=x"], True),
        (["api", "graphql", "-f", "query=query { viewer { login } }"], False),
        (["api", "--paginate", "--slurp", "repos/acme/widgets/pulls"], False),
        (["api", "--allow-escape-sequences", "repos/acme/widgets/actions/jobs/1/logs"], False),
        (["api", "--method", "POST", "repos/acme/widgets/issues"], False),
        (["pr", "list", "--repo", REPO], False),
    ],
)
def test_only_plain_rest_gets_are_conditional_candidates(args: list[str], candidate: bool) -> None:
    assert conditional_candidate(args, classify(args)) is candidate


def test_the_fingerprint_separates_credentials_and_is_none_without_one(tmp_path: Path) -> None:
    alice = GitHub(REPO, env={"GH_TOKEN": "alice-secret", "HOME": str(tmp_path)})
    again = GitHub(REPO, env={"GH_TOKEN": "alice-secret", "HOME": str(tmp_path)})
    bob = GitHub(REPO, env={"GH_TOKEN": "bob-secret", "HOME": str(tmp_path)})
    anonymous = GitHub(REPO, env={"HOME": str(tmp_path)})
    assert alice._auth_fingerprint() == again._auth_fingerprint()
    assert alice._auth_fingerprint() != bob._auth_fingerprint()
    fingerprint = alice._auth_fingerprint()
    assert fingerprint is not None and len(fingerprint) == 16
    assert anonymous._auth_fingerprint() is None


def test_conditional_counters_persist_across_instances(tmp_path: Path, server: Server) -> None:
    first = client(tmp_path)
    assert first.repo_api("issues/1") == {"state": "open"}
    # The unconditional 200 that stores the ETag sends no conditional request.
    first_cache = first.cache
    assert first_cache is not None
    assert first_cache.conditional_counts() == {"requests": 0, "hits": 0}

    second = client(tmp_path)
    assert second.repo_api("issues/1") == {"state": "open"}  # 304
    cache = second.cache
    assert cache is not None
    assert cache.conditional_counts() == {"requests": 1, "hits": 1}

    third = client(tmp_path)
    assert third.repo_api("issues/1") == {"state": "open"}  # 304 again
    cache = third.cache
    assert cache is not None
    assert cache.conditional_counts() == {"requests": 2, "hits": 2}
    # In-memory counters stay per-instance, as before.
    assert cache.conditional_requests == 1
    assert cache.conditional_hits == 1


def test_a_200_revalidation_records_a_request_but_no_hit(tmp_path: Path, server: Server) -> None:
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    server.routes[PATH] = ('W/"v2"', json.dumps({"state": "closed"}), "private, max-age=60")

    second = client(tmp_path)
    assert second.repo_api("issues/1") == {"state": "closed"}  # 200 revalidation
    cache = second.cache
    assert cache is not None
    assert cache.conditional_counts() == {"requests": 1, "hits": 0}

    third = client(tmp_path)
    assert third.repo_api("issues/1") == {"state": "closed"}  # 304 on the new ETag
    cache = third.cache
    assert cache is not None
    assert cache.conditional_counts() == {"requests": 2, "hits": 1}


def test_absent_conditional_counters_read_as_zero(tmp_path: Path) -> None:
    assert ReadCache(tmp_path / "missing").conditional_counts() == {"requests": 0, "hits": 0}


@pytest.mark.parametrize(
    "payload",
    ["not json", "[1, 2]", '{"requests": -1, "hits": "x"}', '{"requests": true, "hits": 1.5}'],
)
def test_corrupt_conditional_counters_read_as_zero(tmp_path: Path, payload: str) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True)
    (folder / COUNTERS_FILE).write_text(payload, encoding="utf-8")
    assert ReadCache(folder).conditional_counts() == {"requests": 0, "hits": 0}


def test_a_corrupt_counter_file_never_fails_a_conditional_read(
    tmp_path: Path, server: Server
) -> None:
    assert client(tmp_path).repo_api("issues/1") == {"state": "open"}
    folder = tmp_path / "gh-reads" / "acme__widgets"
    (folder / COUNTERS_FILE).write_text("garbage", encoding="utf-8")

    second = client(tmp_path)
    assert second.repo_api("issues/1") == {"state": "open"}  # 304 still served
    cache = second.cache
    assert cache is not None
    # Corrupt counts as zero, so the increment restarts them at one.
    assert cache.conditional_counts() == {"requests": 1, "hits": 1}


def test_concurrent_revalidations_do_not_lose_counter_updates(
    tmp_path: Path, server: Server
) -> None:
    total = 6
    for index in range(total):
        route = f"repos/{REPO}/issues/{index + 10}"
        server.routes[route] = (f'W/"v{index}"', json.dumps({"n": index}), "private, max-age=60")
        assert client(tmp_path).repo_api(f"issues/{index + 10}") == {"n": index}

    errors: list[BaseException] = []

    def revalidate(number: int) -> None:
        try:
            assert client(tmp_path).repo_api(f"issues/{number}") == {"n": number - 10}
        except BaseException as exc:  # thread failures do not propagate on their own
            errors.append(exc)

    threads = [threading.Thread(target=revalidate, args=(index + 10,)) for index in range(total)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    probe = client(tmp_path).cache
    assert probe is not None
    assert probe.conditional_counts() == {"requests": total, "hits": total}


def _record(directory: Path, moment: datetime, *, requests: int = 0, hits: int = 0) -> None:
    def atomic(path: Path, data: bytes) -> None:
        path.write_bytes(data)

    record_counters(
        directory,
        requests=requests,
        hits=hits,
        lock=contextlib.nullcontext,
        atomic=atomic,
        now=moment,
    )


def test_hourly_buckets_increment_across_hour_boundary(tmp_path: Path) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True)
    _record(folder, datetime(2026, 12, 15, 7, 59, tzinfo=UTC), requests=1)
    _record(folder, datetime(2026, 12, 15, 8, 1, tzinfo=UTC), hits=1)
    _record(folder, datetime(2026, 12, 15, 8, 30, tzinfo=UTC), requests=1, hits=1)
    assert ReadCache(folder).conditional_counts() == {"requests": 2, "hits": 2}
    buckets = read_hourly_buckets(folder, datetime(2026, 12, 15, 8, 45, tzinfo=UTC))
    assert [(b.hour, b.requests, b.hits) for b in buckets] == [
        ("2026-12-15T07:00:00Z", 1, 0),
        ("2026-12-15T08:00:00Z", 1, 2),
    ]
    assert hourly_figures(buckets, datetime(2026, 12, 15, 8, 45, tzinfo=UTC)) == {
        "current_hour": {"requests": 1, "hits": 2},
        "trailing_24h": {"requests": 2, "hits": 2},
        "hourly_since": "2026-12-15T07:00:00Z",
    }


def test_read_cache_clock_drives_hourly_buckets(tmp_path: Path) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True, mode=0o700)
    now = [datetime(2026, 12, 15, 7, 59, tzinfo=UTC).timestamp()]
    cache = ReadCache(folder, clock=lambda: now[0])
    cache._record_conditional(requests=1)
    now[0] = datetime(2026, 12, 15, 8, 1, tzinfo=UTC).timestamp()
    cache._record_conditional(hits=1)
    buckets = read_hourly_buckets(folder, datetime(2026, 12, 15, 8, 2, tzinfo=UTC))
    assert [(b.hour, b.requests, b.hits) for b in buckets] == [
        ("2026-12-15T07:00:00Z", 1, 0),
        ("2026-12-15T08:00:00Z", 0, 1),
    ]


def test_old_format_counters_have_no_fabricated_hourly_history(tmp_path: Path) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True)
    (folder / COUNTERS_FILE).write_text('{"requests": 7, "hits": 5}', encoding="utf-8")
    moment = datetime(2026, 12, 15, 8, 45, tzinfo=UTC)
    assert ReadCache(folder).conditional_counts() == {"requests": 7, "hits": 5}
    assert read_hourly_buckets(folder, moment) == []
    assert hourly_figures([], moment) == {
        "current_hour": None,
        "trailing_24h": None,
        "hourly_since": None,
    }
    # The next increment keeps the cumulative totals and starts buckets now.
    _record(folder, moment, requests=1)
    assert ReadCache(folder).conditional_counts() == {"requests": 8, "hits": 5}
    assert [(b.hour, b.requests, b.hits) for b in read_hourly_buckets(folder, moment)] == [
        ("2026-12-15T08:00:00Z", 1, 0)
    ]


def test_hourly_buckets_prune_to_retained_window(tmp_path: Path) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True)
    moment = datetime(2026, 12, 15, 8, 45, tzinfo=UTC)
    seeded = [
        {
            "hour": (moment - timedelta(hours=offset)).strftime("%Y-%m-%dT%H:00:00Z"),
            "requests": 1,
            "hits": 0,
        }
        for offset in range(30)
    ]
    (folder / COUNTERS_FILE).write_text(
        json.dumps({"requests": 30, "hits": 0, "buckets": seeded}), encoding="utf-8"
    )
    _record(folder, moment, requests=1)
    payload = json.loads((folder / COUNTERS_FILE).read_text(encoding="utf-8"))
    assert payload["requests"] == 31
    assert len(payload["buckets"]) == BUCKET_HOURS
    assert payload["buckets"][0]["hour"] == "2026-12-14T09:00:00Z"
    assert payload["buckets"][-1] == {"hour": "2026-12-15T08:00:00Z", "requests": 2, "hits": 0}


def test_malformed_bucket_entries_are_skipped_never_fatal(tmp_path: Path) -> None:
    folder = tmp_path / "reads"
    folder.mkdir(parents=True)
    (folder / COUNTERS_FILE).write_text(
        json.dumps(
            {
                "requests": 3,
                "hits": 1,
                "buckets": [
                    {"hour": "not-a-time", "requests": 9, "hits": 9},
                    {"hour": "2026-12-15T07:00:00Z", "requests": -2, "hits": "x"},
                    {"hour": "2026-12-15T08:00:00Z", "requests": 3, "hits": 1},
                    "junk",
                ],
            }
        ),
        encoding="utf-8",
    )
    moment = datetime(2026, 12, 15, 8, 45, tzinfo=UTC)
    buckets = read_hourly_buckets(folder, moment)
    assert [(b.hour, b.requests, b.hits) for b in buckets] == [
        ("2026-12-15T07:00:00Z", 0, 0),
        ("2026-12-15T08:00:00Z", 3, 1),
    ]
