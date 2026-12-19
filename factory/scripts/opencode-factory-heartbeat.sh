#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_REPO="${FACTORY_SOURCE_REPO:-$(cd -- "$SCRIPT_DIR/.." && pwd)}"
WORKTREE="${FACTORY_WORKTREE:-}"
STATE_DIR="${FACTORY_STATE_DIR:-${SOURCE_REPO%/}-factory-state}"
MANIFEST_HELPER="$SCRIPT_DIR/opencode-model-manifest.sh"
DEFAULT_MODEL="${FACTORY_DEFAULT_MODEL:-deepseek/deepseek-v4-flash}"
MODEL=""
AGENT="${OPENCODE_AGENT:-}"
USE_AUTO="${OPENCODE_AUTO:-1}"
HEARTBEAT_TIMEOUT="${FACTORY_HEARTBEAT_TIMEOUT:-60}"
IDLE_SECONDS="${FACTORY_IDLE_SECONDS:-10}"
FAILURE_BACKOFF_SECONDS="${FACTORY_FAILURE_BACKOFF_SECONDS:-0}"
MAX_FAILURES="${FACTORY_MAX_FAILURES:-2}"
MAX_SAME_ISSUE_ATTEMPTS="${FACTORY_MAX_SAME_ISSUE_ATTEMPTS:-2}"
WAIT_FOR_SCOUT="${FACTORY_WAIT_FOR_SCOUT:-0}"
SCOUT_READY_FILE="${FACTORY_SCOUT_READY_FILE:-$STATE_DIR/scout-initial-pass.done}"
SCOUT_PID_FILE="${FACTORY_SCOUT_PID_FILE:-}"
WORKER_ID="${OPENCODE_FACTORY_WORKER_ID:-local-opencode-${HOSTNAME:-host}}"
WORKER_ID="${WORKER_ID//[^a-zA-Z0-9._-]/-}"
MODE="drain"
RUN_ONCE=0

# Function areas are collected in sorted order from the sibling directory; the
# prompt text module (05-prompt.sh) only assigns FACTORY_PROMPT, whose placeholders
# are substituted in the main module. The argument parser and ledger migration
# stay in this entry, ahead of the sourced main flow.
# shellcheck source=/dev/null
for _factory_module in "$SCRIPT_DIR/opencode-factory-heartbeat"/[0-9]*.sh; do
  [[ -e "$_factory_module" ]] || continue
  source "$_factory_module"
done
unset _factory_module


while (($#)); do
  case "$1" in
    --watch) MODE="watch"; shift ;;
    --once) RUN_ONCE=1; shift ;;
    --repo) (($# >= 2)) || die "--repo requires a path"; SOURCE_REPO="$2"; shift 2 ;;
    --worktree) (($# >= 2)) || die "--worktree requires a path"; WORKTREE="$2"; shift 2 ;;
    --state-dir) (($# >= 2)) || die "--state-dir requires a path"; STATE_DIR="$2"; shift 2 ;;
    --model) (($# >= 2)) || die "--model requires an id"; MODEL="$2"; shift 2 ;;
    --agent) (($# >= 2)) || die "--agent requires a name"; AGENT="$2"; shift 2 ;;
    --idle-seconds) (($# >= 2)) || die "--idle-seconds requires a number"; IDLE_SECONDS="$2"; shift 2 ;;
    --worker-id)
      (($# >= 2)) || die "--worker-id requires a value"
      WORKER_ID="$2"
      WORKER_ID="${WORKER_ID//[^a-zA-Z0-9._-]/-}"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[[ -n "$WORKTREE" ]] || WORKTREE="${SOURCE_REPO%/}-factory"
adopter() { (cd "$SOURCE_REPO" && python3 "$SCRIPT_DIR/../.github/scripts/factory_adopter.py" "$1"); }
REPOSITORY="${GITHUB_REPOSITORY:-$(adopter repository)}"
FACTORY_MARKER_PREFIX="${FACTORY_MARKER_PREFIX:-$(adopter marker-prefix)}"
is_nonnegative_integer "$IDLE_SECONDS" || die "FACTORY_IDLE_SECONDS must be an integer"
is_nonnegative_integer "$FAILURE_BACKOFF_SECONDS" || die "FACTORY_FAILURE_BACKOFF_SECONDS must be an integer"
is_nonnegative_integer "$MAX_FAILURES" || die "FACTORY_MAX_FAILURES must be an integer"
((MAX_FAILURES >= 1)) || die "FACTORY_MAX_FAILURES must be at least 1"
[[ "$HEARTBEAT_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || die "FACTORY_HEARTBEAT_TIMEOUT must be a positive integer"

for command in git gh opencode flock tee grep date sleep stat tail touch setsid; do
  command -v "$command" >/dev/null 2>&1 || die "required command not found: $command"
done

# ===========================================================================
# DELIVERY LEDGER
# ===========================================================================
# The ledger is the single source of truth for what the factory owns.
# Recovery operates on ledger records, not heuristic branch scanning.
#
# Format: TSV with header
# issue	branch	head	attempts	progress_heads	last_progress_at	pr_number	state
#
# States: claiming -> implementing -> pushed -> pr_open -> merged -> released
#
# The outer flock($STATE_DIR/factory.lock) serializes all local factory
# processes.  No finer-grained locking is needed today; if parallel local
# workers are ever introduced, this TSV must gain per-ledger atomic CAS.
# ===========================================================================
LEDGER="$STATE_DIR/delivery-ledger.tsv"
mkdir -p "$STATE_DIR"

if ! ledger_has_header; then
  # Migrate old claimed-issues.txt if it exists
  if [[ -f "$STATE_DIR/claimed-issues.txt" ]]; then
    printf 'issue\tbranch\thead\tattempts\tprogress_heads\tlast_progress_at\tpr_number\tstate\n' > "$LEDGER"
    while IFS= read -r issue; do
      [[ -z "$issue" ]] && continue
      printf '%s\t\t\t0\t\t\t\tclaiming\n' "$issue" >> "$LEDGER"
    done < "$STATE_DIR/claimed-issues.txt"
    mv "$STATE_DIR/claimed-issues.txt" "$STATE_DIR/claimed-issues.txt.bak"
    printf '[ledger] Migrated claimed-issues.txt to delivery-ledger.tsv\n' >&2
  fi
fi
ledger_init

# shellcheck source=/dev/null
source "$SCRIPT_DIR/opencode-factory-heartbeat/main.sh"
