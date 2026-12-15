"""Small typed wrapper over the authenticated GitHub CLI (``gh``).

Using ``gh`` keeps the operator's existing login, SSO and token handling. Every
failure is translated into one of three plain errors so commands can explain
what went wrong instead of printing raw ``gh`` output.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import cast

from rotisserie.factory_console import rest_listing
from rotisserie.factory_console.conditional import (
    Fetched,
    NotModified,
    cache_control,
    conditional_candidate,
    hosts_secret,
    parse_included,
)
from rotisserie.factory_console.read_cache import ReadCache, classify

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None
type Obj = dict[str, JSON]

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class GitHubError(RuntimeError):
    """GitHub could not complete a request."""

    exit_code = 5
    # Which call failed, as method and route only (never field values).
    request: str = ""


class GitHubTimeoutError(GitHubError):
    """GitHub did not answer within the time a bounded operation allowed."""


class GitHubAuthError(GitHubError):
    """The GitHub CLI is missing or not logged in with enough access."""


class GitHubRateLimitError(GitHubError):
    """GitHub throttled the request. A retry time may or may not be known."""

    def __init__(
        self,
        message: str,
        *,
        secondary: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.secondary = secondary
        self.retry_after_seconds = retry_after_seconds


class GitHubNotFoundError(GitHubError):
    """The requested GitHub object does not exist or is not visible."""


class GitHubGraphQLUnavailableError(GitHubError):
    """This login or network allows the REST API but refuses GitHub GraphQL.

    ``definitive`` is true only when GitHub says GraphQL is not available at all,
    not for a refusal that could be transient.
    """

    def __init__(self, message: str, *, definitive: bool = False) -> None:
        super().__init__(message)
        self.definitive = definitive


def _classify(message: str) -> GitHubError:
    lower = message.lower()
    if "rate limit" in lower or "abuse detection" in lower:
        secondary = "secondary rate limit" in lower or "abuse detection" in lower
        # `gh` may include the server's Retry-After response in the error text.
        match = re.search(r"retry[- ]after\s*[:=]?\s*(\d+)\s*(?:seconds?|s)?", lower)
        retry = int(match.group(1)) if match else None
        if retry is None:
            match = re.search(r"retry (?:the request )?after (\d+) seconds?", lower)
            retry = int(match.group(1)) if match else None
        return GitHubRateLimitError(
            "GitHub is applying a secondary rate limit."
            if secondary
            else "GitHub's API rate limit is exhausted.",
            secondary=secondary,
            retry_after_seconds=retry,
        )
    if (
        "gh auth login" in lower
        or "authentication" in lower
        or "http 401" in lower
        or "bad credentials" in lower
        or "must authenticate" in lower
    ):
        return GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")
    if "http 403" in lower and ("permission" in lower or "resource not accessible" in lower):
        return GitHubAuthError(
            "Your GitHub login lacks permission for this repository "
            "(it needs repo and workflow access). Run: gh auth refresh -s repo,workflow"
        )
    if "graphql" in lower and ("http 403" in lower or "not available" in lower):
        return GitHubGraphQLUnavailableError(
            "GitHub GraphQL is not available to this login; only the REST API answers.",
            definitive="not available" in lower,
        )
    if "http 404" in lower or "not found" in lower or "could not resolve to" in lower:
        return GitHubNotFoundError("GitHub says that does not exist or you cannot see it.")
    detail = message.strip().splitlines()[-1] if message.strip() else "no details"
    return GitHubError(f"GitHub request failed: {detail}")


VALUE_FLAGS = frozenset(
    {"-f", "-F", "--field", "--raw-field", "--input", "--body", "-b", "--jq", "-q"}
)


def describe_request(args: Sequence[str]) -> str:
    """``gh`` subcommand, method and routes of a call, without any field value."""
    words: list[str] = []
    method = "GET"
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in VALUE_FLAGS:
            skip = True
            continue
        if arg in ("--method", "-X") and index + 1 < len(args):
            method = args[index + 1]
            skip = True
            continue
        if arg.startswith("-"):
            continue
        words.append(arg)
    if words[:1] == ["api"]:
        return f"{method} {' '.join(words[1:])}".strip()
    return " ".join(words)


class _MemoEntry:
    """One finished or in-flight memoized read; ``value`` is set before ``done``."""

    __slots__ = ("done", "generation", "value")

    def __init__(self, generation: str) -> None:
        self.done = threading.Event()
        self.generation = generation
        self.value: str | None = None


class GitHub:
    """Repository-scoped GitHub access through ``gh``."""

    def __init__(
        self,
        repo: str,
        *,
        executable: str = "gh",
        timeout: float = 60,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError(f"Repository must look like owner/name, not {repo!r}")
        self.repo = repo
        self.executable = executable
        self.timeout = timeout
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._fingerprint: str | None = None
        self._fingerprint_ready = False
        # Wall-clock limit (monotonic) for the calls in one bounded block, or
        # None. baste doctor bounds each check so one slow read cannot hold the
        # whole report.
        self.deadline: float | None = None
        self.calls = 0
        self.cache: ReadCache | None = None
        self.cached_reads = False
        # True while list reads are being answered from REST instead of GraphQL.
        self.rest_only = False
        # Set only when GitHub says GraphQL is not available at all, so later
        # list reads skip it. A single transient refusal never sets this.
        self._graphql_unavailable = False
        # Per-invocation memo of read answers, keyed by the exact ``gh`` argv
        # (plus ``final``). One doctor run used to fetch the variable list
        # four times and the open-issue/PR lists three times each; the memo
        # makes the second identical read free. It is only consulted while
        # ``cached_reads`` allows serving cached data, a write clears it, and
        # a changed on-disk generation (a write by another process) orphans
        # it. Clones made with ``copy.copy`` share the dict and lock, so
        # concurrent checks coalesce onto one in-flight fetch per key.
        self._memo: dict[tuple[str, tuple[str, ...]], _MemoEntry] = {}
        self._memo_lock = threading.Lock()

    def _auth_fingerprint(self) -> str | None:
        """Truncated hash of the credential ``gh`` will use, or None.

        Computed once, locally: from an env token when one is set, else from
        the ``gh`` hosts file (which changes when the account or host does).
        The raw secret is hashed in memory and never stored or logged; the
        fingerprint only ever separates cache entries by credential.
        """
        if self._fingerprint_ready:
            return self._fingerprint
        self._fingerprint_ready = True
        env = self._env
        secret = (
            env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or env.get("GH_ENTERPRISE_TOKEN") or ""
        ).strip()
        if not secret:
            secret = hosts_secret(env)
        self._fingerprint = (
            hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16] if secret else None
        )
        return self._fingerprint

    def _fetch_conditional(self, args: Sequence[str], etag: str | None) -> Fetched:
        """Fetch one REST GET with headers, replaying ``etag`` when held."""
        wire = list(args)
        if etag is not None:
            wire += ["-H", f"If-None-Match: {etag}"]
        wire.append("--include")
        status, headers, body = parse_included(self._run(wire))
        no_store, max_age = cache_control(headers.get("cache-control", ""))
        if status == 304:
            if etag is None:
                raise GitHubError("GitHub answered 304 to an unconditional request.")
            raise NotModified(max_age=max_age)
        if status is not None and not 200 <= status < 300:
            raise GitHubError(f"GitHub request failed: HTTP {status}")
        return Fetched(
            body=body,
            etag=headers.get("etag") or None,
            max_age=max_age,
            no_store=no_store,
        )

    def use_cache(self, cache: ReadCache, *, reads: bool) -> None:
        """Writes always invalidate ``cache``; only a pure read may be served from it."""
        self.cache = cache
        self.cached_reads = reads

    @contextlib.contextmanager
    def bounded(self, seconds: float) -> Iterator[None]:
        """Give the GitHub calls in this block at most ``seconds`` in total.

        Nested blocks keep the tighter limit. A call that would start after the
        limit raises :class:`GitHubTimeoutError` instead, and a running
        subprocess is killed when its remaining share runs out.
        """
        limit = time.monotonic() + max(0.0, seconds)
        previous = self.deadline
        self.deadline = limit if previous is None else min(previous, limit)
        try:
            yield
        finally:
            self.deadline = previous

    def clone(self) -> GitHub:
        """A copy with its own deadline and call count, sharing the caches and memo.

        Concurrent callers (baste doctor's parallel checks) each get one, so
        a bounded block on one cannot move another's deadline.
        """
        other = copy.copy(self)
        other.deadline = None
        other.calls = 0
        return other

    def _remaining(self) -> float | None:
        """Seconds left in the enclosing bounded block, or None when unbounded."""
        return None if self.deadline is None else self.deadline - time.monotonic()

    def _check_deadline(self) -> None:
        remaining = self._remaining()
        if remaining is not None and remaining <= 0:
            raise GitHubTimeoutError("GitHub did not answer in time. Check your connection.")

    def clear_memo(self) -> None:
        """Forget every memoized read. Writes do this; pollers may too."""
        with self._memo_lock:
            self._memo.clear()

    def _memoized(self, args: Sequence[str], *, final: str = "") -> str:
        """Answer a cacheable read from this invocation, fetching once per key.

        Concurrent callers for the same key wait for the one in-flight fetch
        (bounded by their own deadline) instead of each asking GitHub. A
        failed fetch is never memoized: its waiters retry as the next
        fetcher, so each caller still sees the error itself.
        """
        key = (final, tuple(args))
        while True:
            generation = "" if final or self.cache is None else self.cache.generation()
            fetcher = True
            with self._memo_lock:
                entry = self._memo.get(key)
                if entry is not None and entry.value is not None:
                    if final or entry.generation == generation:
                        return entry.value
                elif entry is not None and not entry.done.is_set():
                    fetcher = False
                if fetcher:
                    entry = _MemoEntry(generation)
                    self._memo[key] = entry
            assert entry is not None  # the in-flight entry, or the one just made
            if fetcher:
                try:
                    self._check_deadline()
                    value = self._fetch(args, final=final)
                except BaseException:
                    with self._memo_lock:
                        if self._memo.get(key) is entry:
                            del self._memo[key]
                    entry.done.set()
                    raise
                entry.value = value
                entry.done.set()
                return value
            if not entry.done.wait(timeout=self._remaining()):
                raise GitHubTimeoutError("GitHub did not answer in time. Check your connection.")

    def _fetch(self, args: Sequence[str], *, final: str = "") -> str:
        """The unmemoized read: through the shared disk cache when one serves."""
        cache = self.cache
        if cache is None:
            return self._run(args)
        key = json.dumps([self.repo, final, *args])
        return cache.read_through(
            key, lambda: self._run(args), final=bool(final), wait=self._remaining()
        )

    def _call(
        self,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        allow_exit_one: bool = False,
        final: str = "",
    ) -> str:
        kind = classify(args)
        if kind == "write":
            self.clear_memo()
        if kind == "cache" and self.cached_reads and stdin is None and not allow_exit_one:
            return self._memoized(args, final=final)
        self._check_deadline()
        cache = self.cache
        if cache is None:
            return self._raw(args, stdin, allow_exit_one)
        if kind == "write":
            self.cached_reads = False
            cache.invalidate()
            try:
                return self._raw(args, stdin, allow_exit_one)
            finally:
                cache.invalidate()
                self.clear_memo()
        if kind != "cache" or not self.cached_reads or stdin is not None or allow_exit_one:
            return self._raw(args, stdin, allow_exit_one)
        key = json.dumps([self.repo, final, *args])
        if conditional_candidate(args, kind):
            return cache.conditional(
                key,
                lambda etag: self._fetch_conditional(args, etag),
                final=bool(final),
                wait=self._remaining(),
                auth=self._auth_fingerprint(),
            )
        return cache.read_through(
            key, lambda: self._run(args), final=bool(final), wait=self._remaining()
        )

    def _raw(self, args: Sequence[str], stdin: str | None, allow_exit_one: bool) -> str:
        if allow_exit_one:
            return self._run(args, stdin=stdin, allow_exit_one=True)
        return self._run(args) if stdin is None else self._run(args, stdin=stdin)

    def _run(
        self, args: Sequence[str], *, stdin: str | None = None, allow_exit_one: bool = False
    ) -> str:
        if shutil.which(self.executable) is None:
            raise GitHubAuthError(
                "The GitHub CLI (gh) is not installed. See https://cli.github.com"
            )
        self._check_deadline()
        self.calls += 1
        remaining = self._remaining()
        timeout = self.timeout if remaining is None else min(self.timeout, remaining)
        try:
            completed = subprocess.run(
                [self.executable, *args],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise GitHubTimeoutError(
                "GitHub did not answer in time. Check your connection."
            ) from None
        except OSError as exc:
            raise GitHubError(f"Could not run the GitHub CLI: {exc}") from None
        if completed.returncode != 0 and not (allow_exit_one and completed.returncode == 1):
            # gh exits 1 on a 304 for a conditional request; the caller that
            # asked for headers owns that answer, so hand back its output.
            if "--include" in args and parse_included(completed.stdout)[0] == 304:
                return completed.stdout
            error = _classify(completed.stderr or completed.stdout)
            error.request = describe_request(args)
            raise error
        return completed.stdout

    def api(
        self,
        path: str,
        *,
        method: str = "GET",
        fields: dict[str, str] | None = None,
        final: str = "",
    ) -> JSON:
        """``final`` names a version of ``path`` whose response can never change."""
        args = ["api", path]
        if method != "GET":
            args[1:1] = ["--method", method]
        for key, value in (fields or {}).items():
            args += ["-f", f"{key}={value}"]
        output = self._call(args, final=final)
        if not output.strip():
            return None
        try:
            return cast(JSON, json.loads(output))
        except ValueError:
            raise GitHubError("GitHub returned something that is not JSON.") from None

    def repo_api(self, path: str, **kwargs: object) -> JSON:
        method = kwargs.get("method", "GET")
        fields = kwargs.get("fields")
        final = kwargs.get("final", "")
        return self.api(
            f"repos/{self.repo}/{path}",
            method=str(method),
            fields=cast(dict[str, str] | None, fields),
            final=str(final),
        )

    def replace_labels(self, number: int, labels: Sequence[str]) -> None:
        """Set exactly ``labels`` in one request: PUT replaces the whole set atomically."""
        args = ["api", "--method", "PUT", f"repos/{self.repo}/issues/{number}/labels"]
        for label in labels:
            args += ["-f", f"labels[]={label}"]
        self._call(args)

    def text(self, path: str, *, final: str = "") -> str:
        """Fetch a text endpoint such as job logs, with terminal escapes removed."""
        args = ["api", "--allow-escape-sequences", f"repos/{self.repo}/{path}"]
        return ANSI.sub("", self._call(args, final=final))

    def diff(self, number: int) -> str:
        """The pull request's own diff against its current base, byte for byte."""
        args = [
            "api",
            "-H",
            "Accept: application/vnd.github.diff",
            f"repos/{self.repo}/pulls/{number}",
        ]
        return self._call(args)

    def gh(self, *args: str, stdin: str | None = None, allow_exit_one: bool = False) -> str:
        rest = stdin is None and rest_listing.supported(args)
        if rest and self._graphql_unavailable:
            return rest_listing.run(args, self.api)
        try:
            if allow_exit_one:
                found = self._call(list(args), stdin=stdin, allow_exit_one=True)
            else:
                found = self._call(list(args), stdin=stdin)
        except GitHubGraphQLUnavailableError as error:
            if not rest:
                raise
            self.rest_only = True
            self._graphql_unavailable = self._graphql_unavailable or error.definitive
            return rest_listing.run(args, self.api)
        if rest:
            self.rest_only = False
        return found

    def workflow_run(self, workflow: str, inputs: dict[str, str], *, ref: str = "main") -> str:
        args = ["workflow", "run", workflow, "--repo", self.repo, "--ref", ref]
        for key, value in inputs.items():
            args += ["-f", f"{key}={value}"]
        return self._call(args)

    def whoami(self) -> str:
        user = self.api("user")
        login = obj(user).get("login")
        if not isinstance(login, str):
            raise GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")
        return login


# Typed accessors for untyped GitHub JSON -----------------------------------


def obj(value: JSON) -> Obj:
    return value if isinstance(value, dict) else {}


def items(value: JSON, key: str | None = None) -> list[Obj]:
    if key is not None:
        value = obj(value).get(key)
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def string(value: Obj, key: str) -> str:
    found = value.get(key)
    return found if isinstance(found, str) else ""


CALLER_JOB_PREFIX = "rotisserie / "


def job_name(job: Obj) -> str:
    """A job's name without the prefix an adopter's thin caller workflow adds."""
    return string(job, "name").removeprefix(CALLER_JOB_PREFIX)


def integer(value: Obj, key: str) -> int | None:
    found = value.get(key)
    return found if isinstance(found, int) and not isinstance(found, bool) else None


def timestamp(value: Obj, key: str) -> datetime | None:
    raw = string(value, key)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def label_names(value: Obj) -> set[str]:
    names: set[str] = set()
    for label in items(value, "labels"):
        name = string(label, "name")
        if name:
            names.add(name)
    return names
