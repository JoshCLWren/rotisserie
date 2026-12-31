#!/usr/bin/env bash
# Launch the factory watchdog independently of its Python interpreter health.
# If the interpreter cannot start, this shell process still reports the failure
# through the systemd service state and journal instead of disappearing.
set -u
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
python="${ROTISSERIE_PYTHON:-}"
if [[ -z "$python" ]]; then
  for candidate in \
    "$HOME/.local/share/uv/tools/rotisserie/bin/python" \
    "$(uv tool dir 2>/dev/null)/rotisserie/bin/python" \
    "$(command -v python3 2>/dev/null)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then python="$candidate"; break; fi
  done
fi
if [[ -z "$python" || ! -x "$python" ]]; then
  echo "LOCAL_UNHEALTHY: no executable Rotisserie Python interpreter found" >&2
  exit 1
fi
if ! "$python" -c 'import sys' >/dev/null 2>&1; then
  echo "LOCAL_UNHEALTHY: Rotisserie Python $python cannot start" >&2
  exit 1
fi
failed="$(systemctl --user list-units --failed --type=service --no-legend --plain 2>/dev/null \
  | awk '{print $1}' | grep -E '^(factory|coordinator|rotisserie)-' || true)"
if [[ -n "$failed" ]]; then
  echo "LOCAL_UNHEALTHY: failed local factory units: $failed" >&2
fi
exec "$python" -u "$repo/factory/scripts/factory_watchdog.py" --local-health "$@"
