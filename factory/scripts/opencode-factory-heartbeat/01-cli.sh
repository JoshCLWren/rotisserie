#!/usr/bin/env bash
# Usage, fatal errors, and numeric validation — split from opencode-factory-heartbeat.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


usage() {
  cat <<'USAGE'
Usage: opencode-factory.sh [options]

Options:
  --watch             Stay alive and poll while idle or waiting on CI.
  --once              Run exactly one factory heartbeat.
  --repo PATH         Source adopter repository.
  --worktree PATH     Dedicated factory worktree.
  --state-dir PATH    Factory state directory (manifest, heartbeats, scout).
  --model ID          OpenCode model id (default: rotate confirmed models).
  --agent NAME        Optional OpenCode agent name.
  --idle-seconds N    Watch-mode idle poll interval.
  --worker-id ID      Durable GitHub lease identity.
  -h, --help          Show this help.
USAGE
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

is_nonnegative_integer() {
  [[ "$1" =~ ^[0-9]+$ ]]
}
