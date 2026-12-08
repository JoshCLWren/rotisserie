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
    r"budget[ _]exhausted|payment required|(?:http(?: status)?|status(?: code)?)[ :]+402\b|"
    r"(?:monthly|daily|weekly|free) usage limit(?: reached)?|"
    r"reached your [a-z ]*usage limit|"
    r"insufficient[ _](?:credits|balance|quota)|exceeded your current quota|out of credits|"
    r"quota[ _](?:exceeded|exhausted)|api key budget limit exceeded|"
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
MODEL_MISSING_RE = re.compile(
    r"pinned .*model is not currently (?:exposed|invokable)|unknown model|model .*not found|"
    r"model .*not available|"
    r"model .*does not exist|(?:http(?: status)?|status(?: code)?)[ :]+(?:404|410)\b|"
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
WORK_SESSION_OK_RE = re.compile(
    r"\[factory:(?P<worker>\d+)\](?:\[[^\]\n]+\])*\s+"
    r"agent exit status 0 for (?P<kind>issue|pr) #(?P<number>\d+)\b",
    re.I,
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
_RETRY_TAIL = re.compile(r"(?i)^(?:\S*error\b|error:|provider request failed|.*\b429\b)")


# OpenCode can print an error event or a plain provider diagnostic. Keep
# complete error messages, never JSON tool output, quoted examples or diffs.
_ERROR_PREFIX = re.compile(
    r"^(?:error\b|\w+Error:|provider request failed\b|"
    r"(?:http(?: status)?|status(?: code)?)[ :]+[45]\d\d\b|"
    r"(?:402 payment required|429 too many requests|413 request too large)\b|"
    r"rate limit exceeded: free-models-per-day\b|"
    r"the model is at capacity\s*$|"
    r"the account behind this API key (?:doesn't|doesn’t|does not) have enough credits\b|"
    r"(?:you['’]re|you are|account is) out of credits\b|"
    r"insufficient balance or no resource package\b|"
    r"request too large.*\bHTTP 413\b)",
    re.I,
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def provider_error_evidence(log: str) -> str:
    """Extract provider error diagnostics before matching capacity phrases."""
    kept: list[str] = []
    for raw in log.splitlines():
        if "\x1b[36;1m" in raw:
            continue
        line = _STAMP_PREFIX.sub("", _ANSI.sub("", raw)).strip()
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "error":
                continue
            detail = event.get("error") or event.get("message")
            if isinstance(detail, dict):
                detail = detail.get("message")
            if isinstance(detail, str) and detail.strip():
                kept.append(detail)
        elif _ERROR_PREFIX.match(line):
            kept.append(line)
    return "\n".join(kept)


def terminal_provider_retry_message(text: str) -> str | None:
    """Return the provider message when the session ended on an HTTP 429 retry.

    OpenCode retries a 429 and often recovers. Any model output after the
    last retry, before the worker's next own line, proves the retry succeeded.
    """
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    retries = list(PROVIDER_RETRY_RE.finditer(text))
    if not retries or not PROVIDER_429_RE.search(retries[-1]["message"]):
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
