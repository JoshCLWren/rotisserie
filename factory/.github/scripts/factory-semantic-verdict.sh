#!/usr/bin/env bash
set -Eeuo pipefail

FACTORY_SEMANTIC_STATUS_APPROVED='semantic_review_approved'
FACTORY_SEMANTIC_STATUS_BLOCKED='semantic_review_blocked'
FACTORY_SEMANTIC_STATUS_RECOVERED='semantic_review_verdict_recovered'
FACTORY_SEMANTIC_STATUS_MISSING='semantic_review_missing_verdict'
FACTORY_SEMANTIC_STATUS_CONFLICTING='semantic_review_conflicting_verdict'
FACTORY_SEMANTIC_STATUS_RECOVERY_FAILED='semantic_review_recovery_failed'
FACTORY_SEMANTIC_STATUS_TIMEOUT='semantic_review_timeout'
FACTORY_SEMANTIC_STATUS_MODEL_ERROR='semantic_review_model_error'
FACTORY_SEMANTIC_STATUS_HEAD_CHANGED='semantic_review_head_changed'

factory_strip_ansi() {
  sed -E $'s/\x1B\[[0-9;?]*[ -\/]*[@-~]//g'
}

factory_normalize_terminal_line() {
  local line="$1"
  line="$(printf '%s' "$line" | factory_strip_ansi)"
  line="$(sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//' <<< "$line")"
  line="$(sed -E 's/^(\*\*|__|`)//; s/(\*\*|__|`)$//' <<< "$line")"
  printf '%s\n' "$line"
}

factory_terminal_markers() {
  local log_file="$1"
  [[ -f "$log_file" ]] || return 1
  python3 - "$log_file" <<'PY'
import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
FENCE = re.compile(r"^\s*(```+|~~~+)")
MARKER = re.compile(
    r"^(?:\*\*|__|`)?FACTORY_GATE_(READY|BLOCKED|NOT_READY|REJECT)(?:\*\*|__|`)?$"
)
lines = [
    ANSI.sub("", line).strip()
    for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()
]
# Pair fences first. An unpaired fence is literal text, not a block opener, so
# it must not hide a later terminal marker.
paired = [False] * len(lines)
stack: list[tuple[str, int]] = []
for index, line in enumerate(lines):
    match = FENCE.match(line)
    if match is None:
        continue
    mark = match.group(1)[0]
    if stack and stack[-1][0] == mark:
        start = stack.pop()[1]
        for position in range(start, index + 1):
            paired[position] = True
    elif not any(mark == item[0] for item in stack):
        stack.append((mark, index))
for index, line in enumerate(lines):
    if paired[index]:
        continue
    stripped = line.strip("*_`").strip()
    stripped = re.sub(r"^#{1,6}[ \t]+", "", stripped).strip("*_`").strip()
    if MARKER.fullmatch(stripped):
        print(stripped)
PY
}

factory_terminal_marker() {
  local log_file="$1" markers
  markers="$(factory_terminal_markers "$log_file" || true)"
  [[ -n "$markers" ]] || return 1
  tail -n 1 <<< "$markers"
}

factory_review_has_conflicting_terminal_markers() {
  local log_file="$1" markers
  markers="$(factory_terminal_markers "$log_file" | sort -u || true)"
  [[ "$(wc -l <<< "$markers" | tr -d ' ')" -gt 1 ]]
}

factory_verdict_from_marker() {
  local marker="$1"
  case "$marker" in
    FACTORY_GATE_READY) printf '%s\n' approve ;;
    FACTORY_GATE_BLOCKED|FACTORY_GATE_NOT_READY) printf '%s\n' repair ;;
    FACTORY_GATE_REJECT) printf '%s\n' reject ;;
    *) return 1 ;;
  esac
}

factory_extract_semantic_verdict() {
  local log_file="$1" marker
  marker="$(factory_terminal_marker "$log_file" || true)"
  [[ -n "$marker" ]] || return 1
  factory_verdict_from_marker "$marker"
}

factory_review_is_substantive() {
  local log_file="$1" bytes
  [[ -f "$log_file" ]] || return 1
  bytes="$(tr -d '[:space:]' < "$log_file" | wc -c | tr -d ' ')"
  (( bytes >= 80 ))
}

factory_primary_review_denies_ready_recovery() {
  local log_file="$1" marker
  [[ -f "$log_file" ]] || return 0
  marker="$(factory_terminal_marker "$log_file" || true)"
  case "$marker" in
    FACTORY_GATE_BLOCKED|FACTORY_GATE_NOT_READY|FACTORY_GATE_REJECT) return 0 ;;
    *) return 1 ;;
  esac
}

factory_sanitize_review_log() {
  local input="$1" output="$2"
  factory_strip_ansi < "$input" \
    | sed -E 's#https://x-access-token:[^@[:space:]]+@github\.com/#https://x-access-token:[REDACTED]@github.com/#g' \
    | sed -E 's/(github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9_]+)/[REDACTED_GITHUB_TOKEN]/g' \
    | sed -E 's/(Authorization:[[:space:]]*Bearer[[:space:]]+)[^[:space:]]+/\1[REDACTED]/Ig' \
    > "$output"
}

factory_has_acceptance_report() {
  local review_log="$1" acceptance_script="$2" mission_text="${3:-}"
  python3 - "$review_log" "$acceptance_script" "$mission_text" <<'PY'
import importlib.util
import os
import sys
import tempfile
from pathlib import Path


def atomic_write(path: Path, content: str) -> None:
    """Same-directory temp file, fsync, then rename, keeping the mode."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".write.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, path.stat().st_mode & 0o7777)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise

spec = importlib.util.spec_from_file_location("factory_issue_acceptance", sys.argv[2])
if spec is None or spec.loader is None:
    raise SystemExit(1)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
log_path = Path(sys.argv[1])
if sys.argv[3].strip() == policy.OWNER_EXEMPT_MISSION.strip():
    raise SystemExit(0)
text = log_path.read_text(encoding="utf-8")
report = policy.report_from_text(text)
if report is None:
    raise SystemExit(1)
if sys.argv[3]:
    report = policy.normalize_report(report, sys.argv[3])
    if not policy.report_matches_mission(report, sys.argv[3]):
        raise SystemExit(1)
    atomic_write(log_path, policy.replace_report_line(text, report))
PY
}

factory_append_recovered_acceptance_report() {
  local primary_log="$1" recovery_log="$2" acceptance_script="$3" expected_head="$4"
  local mission_text="${5:-}"
  python3 - "$primary_log" "$recovery_log" "$acceptance_script" "$expected_head" "$mission_text" <<'PY'
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path


def atomic_write(path: Path, content: str) -> None:
    """Same-directory temp file, fsync, then rename, keeping the mode."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".write.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, path.stat().st_mode & 0o7777)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise

primary_path, recovery_path = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("factory_issue_acceptance", sys.argv[3])
if spec is None or spec.loader is None:
    raise SystemExit(1)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)

primary = primary_path.read_text(encoding="utf-8")
existing = policy.report_from_text(primary)
if existing is not None:
    # A report already in the primary output must not be overwritten or
    # hidden by recovery, even if incomplete; fail closed instead.
    if sys.argv[5]:
        existing = policy.normalize_report(existing, sys.argv[5])
        if not policy.report_matches_mission(existing, sys.argv[5]):
            raise SystemExit(1)
        atomic_write(primary_path, policy.replace_report_line(primary, existing))
    raise SystemExit(0)
if any(line.startswith(policy.PREFIX) for line in primary.splitlines()):
    # Malformed/multiple primary reports are not a blank slot for replacement.
    raise SystemExit(1)
recovered = policy.report_from_text(recovery_path.read_text(encoding="utf-8"))
if sys.argv[5]:
    recovered = policy.normalize_report(recovered, sys.argv[5])
if recovered is None or recovered.get("head") != sys.argv[4]:
    raise SystemExit(1)
if sys.argv[5] and not policy.report_matches_mission(recovered, sys.argv[5]):
    # A bare JSON object or an A1-only/foreign-revision report cannot count.
    raise SystemExit(1)
# This is only independent model evidence. The trusted controller still
# validates issue revision, criteria, changed files, checks, and provenance.
atomic_write(
    primary_path,
    primary + "\n" + policy.PREFIX + json.dumps(recovered, separators=(",", ":")) + "\n",
)
PY
}

factory_append_recovered_review_record() {
  local primary_log="$1" recovery_log="$2" expected_head="$3" policy="$4"
  python3 - "$policy" "$primary_log" "$recovery_log" "$expected_head" <<'PY'
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

policy_path, primary_path, recovery_path, head = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("factory_review_findings", policy_path)
if spec is None or spec.loader is None:
    raise SystemExit(1)
policy = importlib.util.module_from_spec(spec)
sys.modules["factory_review_findings"] = policy
spec.loader.exec_module(policy)
primary = Path(primary_path).read_text(encoding="utf-8")
recovery = Path(recovery_path).read_text(encoding="utf-8")
record, _error = policy.parse_record(recovery, head=head)
if record is None:
    raise SystemExit(1)
# Only fill a blank slot. An existing record is authoritative; a malformed
# record is not a blank slot and must fail closed instead of being overwritten.
existing, _ = policy.parse_record(primary, head=head)
if existing is not None:
    raise SystemExit(1)
if any(line.startswith(policy.PREFIX) for line in primary.splitlines()):
    raise SystemExit(1)
payload = {
    "head": record.head,
    "findings": list(record.items),
    "blockers": list(record.blockers),
}
line = policy.PREFIX + json.dumps(payload, separators=(",", ":"))
# Atomic: write a sibling temp file and rename it over the log, so a partial
# write can never be read as a complete record.
target_path = Path(primary_path)
fd, tmp_name = tempfile.mkstemp(dir=target_path.parent, prefix=target_path.name + ".append.")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as tmp:
        tmp.write(primary + "\n" + line + "\n")
        tmp.flush()
        os.fsync(tmp.fileno())
    os.chmod(tmp_name, target_path.stat().st_mode & 0o7777)
    os.replace(tmp_name, target_path)
except BaseException:
    Path(tmp_name).unlink(missing_ok=True)
    raise
PY
}

factory_recovery_verdict() {
  local primary_log="$1" recovery_log="$2" pr="$3" head="$4" controller="$5"
  local acceptance_policy="$6" acceptance_mission="$7" verdict primary_verdict findings_policy
  findings_policy="$(dirname "$controller")/factory_review_findings.py"
  verdict="$(factory_line_review_verdict "$recovery_log" "$pr" "$head" || true)"
  primary_verdict="$(factory_line_review_verdict "$primary_log" "$pr" "$head" || true)"
  case "$verdict" in
    repair|reject)
      factory_append_recovered_review_record "$primary_log" "$recovery_log" "$head" \
        "$findings_policy" || return 1
      ;;
    approve|'')
      # Recovery can only certify what the first pass itself concluded: its own
      # terminal marker must be exactly READY, and the recovery must agree. The
      # trusted controller reads the FIRST-PASS log, so the findings record and
      # the acceptance report must both end up there (run 48059443399 reached
      # exit 3 when only the acceptance report was copied over).
      [[ "$(factory_terminal_marker "$primary_log" || true)" == FACTORY_GATE_READY ]] || return 1
      [[ "$(factory_terminal_marker "$recovery_log" || true)" == FACTORY_GATE_READY ]] || return 1
      # Stage both appends on a copy and move it into place only when the whole
      # approve path succeeds, so a failed acceptance append leaves the
      # first-pass log byte-identical instead of holding a clean findings record.
      local staged
      staged="$(mktemp "${primary_log}.recovery.XXXXXX")" || return 1
      cp -p "$primary_log" "$staged" || { rm -f "$staged"; return 1; }
      if [[ "$primary_verdict" != approve ]]; then
        # Blank findings slot: the recovery's own record must decide approve.
        [[ "$verdict" == approve ]] || { rm -f "$staged"; return 1; }
        factory_append_recovered_review_record "$staged" "$recovery_log" "$head" \
          "$findings_policy" || { rm -f "$staged"; return 1; }
      fi
      factory_append_recovered_acceptance_report "$staged" "$recovery_log" \
        "$acceptance_policy" "$head" "$acceptance_mission" || { rm -f "$staged"; return 1; }
      verdict="$(factory_line_review_verdict "$staged" "$pr" "$head" || true)"
      [[ "$verdict" == approve ]] || { rm -f "$staged"; return 1; }
      python3 -c 'import os,sys; fd=os.open(sys.argv[1], os.O_RDONLY); os.fsync(fd); os.close(fd)' "$staged" \
        || { rm -f "$staged"; return 1; }
      mv -f "$staged" "$primary_log" || { rm -f "$staged"; return 1; }
      ;;
    *)
      return 1
      ;;
  esac
  printf '%s\n' "$verdict"
}

# Prompt for the records-only recovery pass. It reuses the first pass's own
# output as the evidence and forbids a second review: re-running the whole
# review under the recovery cap timed out (exit 124) on reviews that had already
# reached READY and only lacked machine records.
factory_semantic_recovery_prompt() {
  local pr="$1" head="$2" acceptance_mission="$3" primary_log="${4:-}" prior=''
  if [[ -n "$primary_log" && -f "$primary_log" ]]; then
    prior="$(tail -c 16000 "$primary_log" 2>/dev/null || true)"
  fi
  printf '%s' "Records-only recovery for pull request #${pr} at exact head ${head}. A first review pass already finished; its output is below between the BEGIN/END lines. Do NOT redo the review: do not explore the repository, do not run tests, do not re-derive findings. Use at most a few quick gh/git reads only to confirm a file path or line number named in that output (gh pr view ${pr} --json ..., never gh pr status <number>); do not edit code or push. Convert the first pass's own conclusions into machine records. If the first pass reached FACTORY_GATE_READY, print the line FACTORY_REVIEW_FINDINGS_V1={\"head\":\"${head}\",\"findings\":[],\"blockers\":[]} (ALWAYS print it, even with an empty findings list; never only write it to a file) (READY means no findings), then the single-line FACTORY_ACCEPTANCE_V1= JSON record at column zero (a bare JSON object or a template with unverified placeholders is NOT a report; count every A1..An of the mission) then the final bare line FACTORY_GATE_READY. If it found blockers, was not READY, or an acceptance criterion cannot be substantiated from that output, do not invent evidence: print exactly one line beginning with FACTORY_REVIEW_FINDINGS_V1= followed by the compact JSON record (a blocker with no line on the changed diff goes in the optional blockers list with reason, body, fix, optional path; reason is exactly one of scope-mismatch, missing-artifact, test-only-diff, wrong-branch, acceptance-unmet, evidence-missing, other) and finish with FACTORY_GATE_BLOCKED. The findings record has ONLY the keys head, findings and blockers, for example FACTORY_REVIEW_FINDINGS_V1={\"head\":\"${head}\",\"findings\":[],\"blockers\":[{\"reason\":\"acceptance-unmet\",\"body\":\"what is missing or wrong\",\"fix\":\"what the author must change\"}]}. Never put issue, issue_digest or items (the acceptance fields) in it. Greptile (greptile-apps[bot]) findings must be fixed or rebutted in the first pass output for READY; PR-Agent advice is not independent approval. ${acceptance_mission} The final line must be exactly one bare verdict marker.
BEGIN FIRST PASS OUTPUT
${prior}
END FIRST PASS OUTPUT"
}

factory_recover_semantic_verdict() {
  local runtime_model="$1" workspace="$2" timeout_seconds="$3" recovery_log="$4"
  local pr="$5" head="$6" acceptance_mission="$7" primary_log="${8:-}" status=0 prompt
  [[ "$pr" =~ ^[1-9][0-9]*$ && "$head" =~ ^[0-9a-f]{40}$ ]] || return 2
  prompt="$(factory_semantic_recovery_prompt "$pr" "$head" "$acceptance_mission" "$primary_log")"
  # Never toggle errexit here: a trailing `set -e` re-enabled it inside the
  # caller's `set +e` window, so a timed-out recovery (124) killed the whole
  # worker before it could release the PR or record its outcome (run 44071823893).
  if declare -F factory_verify_redline >/dev/null; then factory_verify_redline; fi
  ( cd "$workspace" && exec timeout --signal=TERM --kill-after=15s "${timeout_seconds}s" \
    opencode run -m "$runtime_model" --agent build --auto \
    --title "PR ${pr} semantic verdict recovery" "$prompt"
  ) 2>&1 | tee "$recovery_log" || status=${PIPESTATUS[0]}
  # The trusted wrapper, not the model, ends the recovery session in the job log:
  # factory_review_infra accepts a release line only after the last such line.
  if declare -F log >/dev/null; then
    log "recovery exit status ${status} for pr #${pr}"
  fi
  return "$status"
}

# Whether a review that produced no usable verdict still deserves the bounded
# same-session evidence recovery.
#
# Recovering only when the line-anchored findings record parsed was inverted: a
# missing record is exactly the failure recovery exists to repair, so the guard
# `[[ -n "$line_review_verdict" ]]` skipped every recovery for the one case that
# needed it and released the PR as `missing-semantic-verdict` forever (the
# #6028/#6139/#6143/#6152 stall, Nov 30). A review that reached a terminal gate
# marker reviewed something; a review with neither a record nor a marker
# produced nothing worth spending recovery budget on.
factory_review_deserves_verdict_recovery() {
  local line_review_verdict="$1" log_file="$2" pr="${3:-}" head="${4:-}" marker
  # A parsed record that decided "failed" (blocking content dropped) can never
  # be repaired by records-only recovery: recovery only fills a blank slot.
  if [[ -n "$pr" && -n "$head" && "$(factory_line_review_decision "$log_file" "$pr" "$head" || true)" == failed ]]; then
    return 1
  fi
  [[ -n "$line_review_verdict" ]] && return 0
  marker="$(factory_terminal_marker "$log_file" || true)"
  [[ -n "$marker" ]]
}

# The semantic review lane is read-only: a reviewer must never move the head it
# reviews. A model that edits during a review used to have those edits pushed by
# the ordinary repair persistence path, which changed the head out from under
# its own verdict, invalidated the review snapshot, and burned the run. Discard
# the edits and restore the assigned head before the verdict is decided.
# Returns 0 when it discarded work, 1 when the lane left the tree untouched.
factory_discard_review_lane_edits() {
  local expected_head="$1" dirty count
  dirty="$(git status --porcelain 2>/dev/null || true)"
  if [[ -z "$dirty" ]] && [[ "$(git rev-parse HEAD 2>/dev/null || true)" == "$expected_head" ]]; then
    return 1
  fi
  count="$(printf '%s\n' "$dirty" | grep -c . || true)"
  git -c advice.detachedHead=false reset --hard "$expected_head" >/dev/null 2>&1 || true
  # -d only: ignored build caches (node_modules, .venv, target) stay usable.
  git clean -fd >/dev/null 2>&1 || true
  if declare -F log >/dev/null; then
    log "review-lane-read-only: discarded ${count} changed path(s) and restored ${expected_head}"
  fi
  return 0
}

# The review's verdict, decided by its line-anchored findings record against the
# exact head diff (factory_review_findings.py). Prints approve, repair or reject.
# Fails (prints nothing) when the record is missing or malformed, or the diff
# cannot be read: a failed review run, never an approval.
factory_line_review_decision() {
  local log_file="$1" pr="$2" head="$3" files result rejects=()
  local policy
  policy="$(dirname "${TRUSTED_REVIEW_CONTROLLER:?}")/factory_review_findings.py"
  [[ -f "$policy" && -f "$log_file" ]] || return 1
  local worker record
  if [[ "$log_file" =~ /opencode-factory-([0-9]+)(\.sanitized)?\.log$ ]]; then
    worker="${BASH_REMATCH[1]}"
    record="/tmp/factory-review-findings-${worker}-pr${pr}-review.json"
    if ! grep -Eq '^(#{1,6}[[:space:]]+)?FACTORY_REVIEW_FINDINGS_V1=' "$log_file" \
      && [[ -s "$record" ]] && jq -e 'type == "object"' "$record" >/dev/null 2>&1; then
      # A reviewer may write the record to its review file instead of printing
      # it. Make it visible to the controller, which still validates the exact
      # head, diff anchors and blockers.
      printf 'FACTORY_REVIEW_FINDINGS_V1=%s\n' "$(jq -c . "$record")" >> "$log_file"
    fi
  fi
  [[ "$(factory_terminal_marker "$log_file" || true)" == FACTORY_GATE_REJECT ]] && rejects=(--rejects)
  files="$(mktemp)"
  if ! gh api --paginate --slurp "repos/${GITHUB_REPOSITORY:?}/pulls/${pr}/files?per_page=100" > "$files" 2>/dev/null; then
    rm -f "$files"
    return 1
  fi
  result="$(python3 "$policy" check --log "$log_file" --head "$head" --files "$files" "${rejects[@]}")" || {
    rm -f "$files"
    return 1
  }
  rm -f "$files"
  jq -er '.verdict' <<< "$result"
}

factory_line_review_verdict() {
  local decision
  decision="$(factory_line_review_decision "$@")" || return 1
  [[ "$decision" == approve || "$decision" == repair || "$decision" == reject ]] || return 1
  printf '%s\n' "$decision"
}
