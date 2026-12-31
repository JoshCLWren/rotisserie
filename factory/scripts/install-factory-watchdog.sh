#!/usr/bin/env bash
# Install the out-of-band factory watchdog as a systemd user timer.
#
# Usage:
#   install-factory-watchdog.sh [--enable-local-lane] [--disable] [ADOPTER_DIR]
#
# ADOPTER_DIR defaults to the current directory and must be the factory
# adopter checkout (the repository whose owner/repo the watcher monitors).
#
# The timer runs scripts/factory_watchdog.py every ten minutes. It only acts
# when the factory heartbeat is stale, so it stays idle in normal operation.
# Local-lane mode additionally starts one bounded OpenCode factory session when
# GitHub's dispatch API stays unavailable.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
watchdog="$script_dir/factory_watchdog.py"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
service_name="rotisserie-factory-watchdog.service"
timer_name="rotisserie-factory-watchdog.timer"
local_lane=""
mode="install"
workdir=""

while (($# > 0)); do
  case "$1" in
    --enable-local-lane) local_lane=" --local-lane" ;;
    --disable) mode="disable" ;;
    -h | --help)
      sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    -*)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
    *)
      workdir="$1"
      ;;
  esac
  shift
done

if [[ "$mode" == "disable" ]]; then
  systemctl --user disable --now "$timer_name" 2>/dev/null || true
  rm -f "$unit_dir/$service_name" "$unit_dir/$timer_name"
  systemctl --user daemon-reload
  echo "removed $timer_name"
  exit 0
fi

if [[ -z "$workdir" ]]; then
  workdir="$PWD"
fi
workdir="$(cd "$workdir" && pwd)"

if [[ ! -f "$watchdog" ]]; then
  echo "watchdog script not found: $watchdog" >&2
  exit 2
fi

python_bin="${ROTISSERIE_PYTHON:-}"
if [[ -z "$python_bin" ]]; then
  for candidate in \
    "$HOME/.local/share/uv/tools/rotisserie/bin/python" \
    "$(uv tool dir 2>/dev/null)/rotisserie/bin/python" \
    "$(command -v python3 2>/dev/null)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then python_bin="$candidate"; break; fi
  done
fi
[[ -n "$python_bin" && -x "$python_bin" ]] || { echo "python interpreter not found" >&2; exit 2; }
wrapper="$script_dir/run-factory-watchdog.sh"
opencode_dir="$(dirname "$(command -v opencode 2>/dev/null || echo /usr/bin/opencode)")"
service_path="$opencode_dir:/usr/local/bin:/usr/bin:/bin"
mkdir -p "$unit_dir"

# The store says whether the factory is paused. Only the token file's path is
# written, never the token.
store_environment=""
for name in FACTORY_TURSO_URL FACTORY_TURSO_TOKEN_FILE FACTORY_STATE_SQLITE; do
  value="${!name:-}"
  [[ -n "$value" ]] && store_environment+="Environment=\"$name=${value//%/%%}\""$'\n'
done
[[ -n "$store_environment" ]] || echo "warning: no factory store is set, so the watchdog cannot see a pause" >&2

cat > "$unit_dir/$service_name" <<EOF
[Unit]
Description=Rotisserie factory out-of-band watchdog
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$workdir
Environment=PATH=$service_path
${store_environment}Environment="ROTISSERIE_PYTHON=$python_bin"
ExecStart=$wrapper --workdir $workdir$local_lane
TimeoutStartSec=3900
Nice=10
EOF

cat > "$unit_dir/$timer_name" <<EOF
[Unit]
Description=Run the Rotisserie factory watchdog every ten minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min
AccuracySec=1min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now "$timer_name"
systemctl --user list-timers "$timer_name" --no-pager
