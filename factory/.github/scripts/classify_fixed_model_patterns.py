"""Log evidence patterns for the fixed-model run classifier."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

CANONICAL_OUTCOME_CLASSES = frozenset(
    {
        "success",
        "no_work",
        "work_failure",
        "agent_timeout",
        "provider_failure",
        "provider_throttle",
        "provider_quota",
        "model_unavailable",
        "model_retired_410",
        "model_policy_violation",
        "environment_failure",
        "control_plane_failure",
        "no_capacity",
        "unknown_failure",
    }
)

LOCK_RE = re.compile(
    r"Factory (?P<worker>\d+) locked: source=(?P<source>\S+) model=(?P<model>\S+) "
    r"runtime=(?P<runtime>\S+) minute=:(?P<minute>\d+) scheduler=(?P<scheduler>\S+) "
    r"configured=(?P<configured>true|false)",
    re.IGNORECASE,
)
TARGET_RE = re.compile(r"checked out (?P<kind>issue|pr) #(?P<number>\d+) on ")
# Account-level quota/budget exhaustion. Unlike a transient throttle this does
# not clear within minutes, so it gets its own class (and a quota pause).
QUOTA_RE = re.compile(
    r"budget[ _]exhausted|payment required|(?:http(?: status)?|status(?: code)?)[ :=]+402\b|"
    r"(?:monthly|daily|weekly|free) usage limit(?: reached)?|"
    r"reached your [a-z ]*usage limit|"
    r"insufficient[ _](?:credits|balance|quota)|exceeded your current quota|out of credits|"
    r"quota[ _](?:exceeded|exhausted)|api key budget limit exceeded|"
    r"more than your (?:free )?balance|used today(?:'s|\u2019s)? [^.\n]*usage|add credit\b|"
    r"free-models-per-day-high-balance|"
    r"rate limit exceeded: free-models-per-day[^\\s]*",
    re.I,
)
RATE_LIMIT_RE = re.compile(
    r"(?:http(?: status)?|status(?: code)?|error(?: code)?)[\s:=]+429\b|"
    r"\b429 too many requests\b|too many requests|rate.?limit|\bquota\b|throttl|"
    r"(?:at|out of|no|insufficient|exceeded)\s+capacity|"
    r"capacity\s+(?:exceeded|exhausted|unavailable)|"
    r"(?:http(?: status)?|status(?: code)?|error(?: code)?)[\s:=]+413\b|"
    r"\b413 request (?:too )?large\b|"
    r"request too large|tokens per minute|\btpm\b",
    re.I,
)
# A rejected credential is account-scoped: every model at the source shares
# it, so a sibling model cannot succeed until the credential is fixed.
AUTH_RE = re.compile(
    r"authentication (?:failed|error)|auth(?:entication)? (?:failed|error|rejected)|"
    r"invalid api[ _-]?key|api[ _-]?key (?:is )?(?:invalid|rejected|expired|revoked|paused|disabled)|"
    r"access disabled|"
    r"(?:http(?: status)?|status(?: code)?|error(?: code)?)[\s:=]+(?:401|403)\b|"
    r"\b(?:401 unauthorized|403 forbidden)\b|unauthorized|forbidden",
    re.I,
)
MODEL_MISSING_RE = re.compile(
    r"pinned .*model is not currently (?:exposed|invokable)|unknown model|model .*not found|"
    r"model .*not available|"
    r"model .*does not exist|(?:http(?: status)?|status(?: code)?)[ :=]+(?:404|410)\b|"
    r"\b(?:404 not found|410 gone)\b",
    re.I,
)
NATIVE_INTENT_RE = re.compile(r"^auto/", re.I)
BACKING_UNAVAILABLE_RE = re.compile(
    r"model\s+'([^']+)'\s+is not available|"
    r"([\w./:-]+):\s*model\s+[—\-]\s*.*not available",
    re.I,
)
TIMEOUT_RE = re.compile(
    r"timed? out|timeout|exit status 124|process completed with exit code 124", re.I
)
SESSION_TIMEOUT_RE = re.compile(
    r"exit status 124|process completed with exit code 124",
    re.I,
)
# Trust the actual work-session exit as the model proof. No separate prompt.
WORK_SESSION_EXIT_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\S+Z[ \t]+)?\[factory:(?P<worker>\d+)\](?P<scope>(?:\[[^\]\n]+\])*)[ \t]+"
    r"agent exit status (?P<status>\d+) for (?P<kind>issue|pr) #(?P<number>\d+)\b",
    re.I | re.M,
)
NO_ASSIGNMENT_RE = re.compile(
    r"\[factory:\d+\].*no control-plane assignment is leased to this worker",
    re.I,
)
AGENT_TIMEOUT_RE = re.compile(
    r"\[factory:\d+\](?:\[[^\]\n]+\])*\s+agent exit status 124 for (?:issue|pr) #\d+\b",
    re.I,
)
NVIDIA_PROBE_FAILED_RE = re.compile(r"pinned nvidia model probe failed", re.I)
CANCEL_RE = re.compile(
    r"operation was canceled|operation was cancelled|cancellation requested|job was canceled|job was cancelled",
    re.I,
)
PROCESS_FAILURE_RE = re.compile(
    r"process completed with exit code [1-9][0-9]*|command failed with exit code [1-9][0-9]*",
    re.I,
)
PROVIDER_RE = re.compile(
    r"provider error|service unavailable|bad gateway|gateway timeout|"
    r"(?:http(?: status)?|status(?: code)?)[\s:=]+(?:502|503|504)\b|"
    r"\b(?:502 bad gateway|503 service unavailable|504 gateway timeout)\b|"
    r"econnreset|connection reset|model probe failed|failed the opencode compatibility probe",
    re.I,
)
MODEL_INTERRUPTION_RE = re.compile(
    r"stream (?:interrupted|aborted|closed)|inference abort(?:ed)?|"
    r"unexpected end of (?:stream|input)|incomplete (?:chunked read|response)",
    re.I,
)
MODEL_POLICY_RE = re.compile(
    r"content policy|model policy|safety policy|policy[_ -]?violation|"
    r"(?:model|provider) .* rejected .* policy|not allowed .* policy",
    re.I,
)
TRUSTED_GUARD_RE = re.compile(
    r"(?:trusted )?(?:policy|guard) (?:blocked|rejected|denied)|"
    r"(?:blocked|rejected|denied) by (?:trusted )?(?:policy|guard)",
    re.I,
)
# Only the trusted worker's own [factory:W] lines count. Agent output, diffs
# and file listings name controller scripts without any controller failing.
CONTROL_PLANE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\S+Z )?(?:##\[error\])?\[factory:\d+\][^\n]*?(?:"
    r"factory[-_ ](?:work|review|completion)[-_ ]controller|"
    r"controller-assignment-read-failed|control_plane_failure:|"
    r"(?:lease|state[- ]machine|lifecycle|dispatch(?:er)?) (?:error|failed|failure|exception))",
    re.I | re.M,
)
WORK_FAILURE_RE = re.compile(
    r"(?:tests?|checks?|lint|coverage|mechanical (?:merge )?gate) (?:failed|failing|failure)|"
    r"actionable (?:review )?findings|semantic blockers remain|"
    r'^\d{4}-\d{2}-\d{2}T\S+Z \{"head": "[a-f0-9]{40}", '
    r'"producer": "\d+", "status": "implementation-evidence-required"\}',
    re.I | re.M,
)
ENVIRONMENT_RE = re.compile(
    r"checkout failed|failed to (?:checkout|install)|no space left on device|"
    r"docker: error response|(?:git|runner|tool installation) (?:failed|failure)",
    re.I,
)
NO_CHANGE_RE = re.compile(
    r"no (?:useful |persisted )?(?:changes?|diff)|nothing to commit|"
    r"no-change repair|repair attempt produced no",
    re.I,
)

PRODUCTIVE_SIGNALS = (
    "opened/updated PR #",
    "pushed repairs to PR #",
    "all exact-head gates passed for PR #",
)

# OpenCode prints its own provider retries as "! retrying (attempt N): ...".
# The agent's tool output and prose never start a log line this way.
PROVIDER_RETRY_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\S+Z\s+)?! retrying \(attempt \d+\): (?P<message>[^\n]*)$", re.M
)
PROVIDER_429_RE = re.compile(r"\b429\b|too many requests", re.I)
_STAMP_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+Z\s+")
_RETRY_TAIL = re.compile(
    r"(?i)^(?:\S*error\b|error:|provider request failed|.*\b429\b|"
    r".*process completed with exit code)"
)


# OpenCode prints a provider failure through its own error printer: a red
# "Error: " prefix (ANSI 91 + bold) or, in colour-stripped logs, a plain
# "Error: ". Only a few provider error class names are trusted by name.
# Arbitrary "FooError:" lines are code, test and traceback output (for example
# "ComicVineRateLimitError: ..." or "AssertionError: expected 429") and are
# never provider evidence. Tool errors printed through the same printer (a
# webfetch 429, say) cannot be separated from provider errors by regex.
_RED_ERROR = "\x1b[91m\x1b[1mError: "
# Markers only OpenCode's own colour printer emits. Command echo in an Actions
# log also carries ANSI, so "any escape" is not evidence that errors are red.
_OPENCODE_MARKERS = (_RED_ERROR, "\x1b[0m$ \x1b[0m", "\x1b[0m\u2192 \x1b[0m", "\x1b[93m\x1b[1m! ")
_ERROR_PREFIX = re.compile(
    r"^(?:(?-i:Error: )|(?-i:(?:AI_APICallError|APIError)\b)|provider request failed\b|"
    r"(?:http(?: status)?|status(?: code)?)[ :]+[45]\d\d\b|"
    r"(?:402 payment required|429 too many requests|413 request too large)\b|"
    r"(?:401 unauthorized|403 forbidden|authentication (?:failed|error)|"
    r"invalid api[ _-]?key)\b|"
    r"rate limit exceeded: free-models-per-day\b|"
    r"the model is at capacity\s*$|"
    r"the account behind this API key (?:doesn't|doesn\u2019t|does not) have enough credits\b|"
    r"(?:you['\u2019]re|you are|account is) out of credits\b|"
    r"insufficient balance or no resource package\b|"
    r"request too large.*\bHTTP 413\b)",
    re.I,
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _retry_metadata(node: object, depth: int = 0) -> str:
    """Relayed retry headers from an error payload, as text the quota parser reads."""
    if depth > 4:
        return ""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            name = str(key).lower().replace("_", "-")
            if name in {"retry-after", "retryafter"} and isinstance(value, str | int | float):
                found.append(f"retry-after={value}")
            elif name in {"retry-after-ms", "retryafterms"} and isinstance(
                value, str | int | float
            ):
                found.append(f"retry_after_ms={value}")
            elif name in {"x-ratelimit-reset", "xratelimitreset"} and isinstance(
                value, str | int | float
            ):
                found.append(f"x-ratelimit-reset={value}")
            elif isinstance(value, dict | list):
                found.append(_retry_metadata(value, depth + 1))
    elif isinstance(node, list):
        found.extend(_retry_metadata(item, depth + 1) for item in node[:20])
    return " ".join(part for part in found if part)


def json_error_detail(event: object) -> str:
    """Return the provider message of a JSON error body, or an empty string.

    Accepts a typed ``{"type": "error", ...}`` event or an untyped provider
    body such as ``{"error": {"message": ..., "code": 429}}``. OpenCode nests
    the message and status under ``error.data``. Other typed events (tool
    output, text, timing) are not provider responses.
    """
    if not isinstance(event, dict):
        return ""
    kind = event.get("type")
    if kind is not None and kind != "error":
        return ""
    detail = event.get("error") if "error" in event else event.get("message")
    code: object = event.get("statusCode") or event.get("status")
    if isinstance(detail, dict):
        data = detail.get("data")
        source = data if isinstance(data, dict) else detail
        code = source.get("statusCode") or detail.get("statusCode") or detail.get("code") or code
        detail = source.get("message") or detail.get("message")
    if not isinstance(detail, str) or not detail.strip():
        return ""
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        detail = f"{detail} (HTTP {code})"
    metadata = _retry_metadata(event)
    return f"{detail} {metadata}".strip() if metadata else detail


def provider_error_evidence(log: str) -> str:
    """Extract provider error diagnostics before matching capacity phrases."""
    # When OpenCode coloured its output, its own errors carry the red prefix,
    # so any plain error-looking line is tool or script output.
    coloured = any(marker in log for marker in _OPENCODE_MARKERS)
    kept: list[str] = []
    for raw in log.splitlines():
        if "\x1b[36;1m" in raw:
            continue
        stamped = _STAMP_PREFIX.sub("", raw)
        # Indentation marks dumps, source and tool output, so it is kept.
        line = _ANSI.sub("", stamped).rstrip()
        if line.lstrip().startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if detail := json_error_detail(event):
                kept.append(detail)
        elif stamped.startswith(_RED_ERROR) or line.startswith("[opencode-quota-guard]"):
            kept.append(line)
        elif not coloured and _ERROR_PREFIX.match(line):
            kept.append(line)
    return "\n".join(kept)


def terminal_provider_retry_message(text: str) -> str | None:
    """Return the provider message when the session ended on a rate-limit retry.

    OpenCode retries a 429 or rate-limit response and often recovers. Any model output after the
    last retry, before the worker's next own line, proves the retry succeeded.
    """
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    retries = list(PROVIDER_RETRY_RE.finditer(text))
    if not retries or not (
        PROVIDER_429_RE.search(retries[-1]["message"])
        or RATE_LIMIT_RE.search(retries[-1]["message"])
        or QUOTA_RE.search(retries[-1]["message"])
    ):
        return None
    for raw in text[retries[-1].end():].splitlines():
        line = _STAMP_PREFIX.sub("", raw).strip()
        if line.startswith("[factory:"):
            break
        if line and not _RETRY_TAIL.match(line):
            return None
    return retries[-1]["message"]


def provider_retry_outcome(text: str) -> str | None:
    """Classify an attested terminal provider retry, if any."""
    message = terminal_provider_retry_message(text)
    if message is None:
        return None
    return "provider_quota" if QUOTA_RE.search(message) else "provider_throttle"


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    # Invoked from the staged trusted worker scripts, not the editable worktree.
    log = Path(sys.argv[1]).read_text(errors="replace")
    print(provider_error_evidence(log))
    if message := terminal_provider_retry_message(log):
        print(message)
