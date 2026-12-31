#!/usr/bin/env bash
# Install the systemd user services that run the local factory and keep it current.
#
# Usage: services.sh ADOPTER_DIR
#
# Run again after moving a checkout, changing data paths or rotating local store
# configuration. PATH and store settings come from this shell; token values are
# never copied, only paths to their files. All scripts executed by the units
# live in the committed Rotisserie checkout and use one uv-tool Python.
set -Eeuo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
adopter="$(cd "$1" && pwd)"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$units"

tool_bin="$(uv tool dir --bin 2>/dev/null || true)"
python="${ROTISSERIE_PYTHON:-}"
if [[ -z "$python" && -x "$tool_bin/python" ]]; then
  python="$tool_bin/python"
fi
if [[ -z "$python" && -e "$tool_bin/baste" ]]; then
  candidate="$(dirname "$(readlink -f "$tool_bin/baste")")/python"
  [[ -x "$candidate" ]] && python="$candidate"
fi
if [[ -z "$python" ]]; then
  for candidate in "$HOME/.local/share/uv/tools/rotisserie/bin/python"; do
    if [[ -x "$candidate" ]]; then python="$candidate"; break; fi
  done
fi
if [[ -z "$python" ]]; then
  python="$(command -v python3 || true)"
fi
[[ -n "$python" && -x "$python" ]] || { echo "services: no Python interpreter found" >&2; exit 2; }
baste="${ROTISSERIE_BASTE:-}"
if [[ -z "$baste" ]]; then
  for candidate in "$tool_bin/baste" "$HOME/.local/share/uv/tools/rotisserie/bin/baste"; do
    if [[ -x "$candidate" ]]; then baste="$candidate"; break; fi
  done
fi
[[ -n "$baste" && -x "$baste" ]] || baste="$(command -v baste || echo "$adopter/.venv/bin/baste")"

state_dir="${FACTORY_LOCAL_STATE_DIR:-$HOME/.local/share/rotisserie-local/coordinator}"
mkdir -p "$state_dir"
store_live="${STORE_LIVE:-/mnt/bigdata/factory-store/sqld/data.sqld/dbs/default/data}"
store_sqld_dir="${STORE_SQLD_DIR:-/mnt/bigdata/factory-store/sqld/data.sqld}"
store_sqld_bin="${STORE_SQLD_BIN:-$HOME/.turso/sqld}"
store_backup_dir="${STORE_BACKUP_DIR:-/mnt/extra/josh/local-factory/store-backups}"
store_mirror="${STORE_MIRROR:-$store_backup_dir/turso-mirror.sqlite}"
store_local_url="${STORE_LOCAL_URL:-http://127.0.0.1:18090}"
store_proxy_port="${STORE_PROXY_PORT:-18443}"
store_proxy_token="${STORE_PROXY_TOKEN_FILE:-/mnt/bigdata/factory-store/http-token}"
store_turso_url="${STORE_TURSO_URL:-https://rotisserie-factory-joshclwren.aws-us-east-1.turso.io/v2/pipeline}"
store_turso_token="${STORE_TURSO_TOKEN_FILE:-$HOME/.config/factory-store-turso.token}"
webhook_port="${FACTORY_WEBHOOK_PORT:-18500}"
webhook_secret="${FACTORY_WEBHOOK_SECRET_FILE:-$HOME/.config/factory-webhook.secret}"
github_repo="${FACTORY_GITHUB_REPO:-}"
if [[ -z "$github_repo" ]]; then
  remote="$(git -C "$adopter" remote get-url origin 2>/dev/null || true)"
  github_repo="$(printf '%s' "$remote" | sed -nE 's#.*[:/]([^/:]+/[^/]+?)(\.git)?$#\1#p')"
fi
github_repo="${github_repo:-JoshCLWren/comic-pile}"
catchup_hook="${FACTORY_GITHUB_HOOK:-729825236}"

environment=""
for name in PATH CARGO_TARGET_DIR FACTORY_TURSO_URL FACTORY_TURSO_TOKEN_FILE FACTORY_STATE_SQLITE; do
  value="${!name:-}"
  [[ -z "$value" ]] || environment+="Environment=\"$name=${value//%/%%}\""$'\n'
done
store_url="${FACTORY_TURSO_URL:-$store_local_url}"

cat >"$units/factory-store-sqld.service" <<UNIT
[Unit]
Description=Local factory libSQL store (sqld)
After=network-online.target

[Service]
Type=simple
ExecStart="$store_sqld_bin" --db-path "$store_sqld_dir" --http-listen-addr "${store_local_url#http://}" --no-welcome
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
cat >"$units/factory-store-proxy.service" <<UNIT
[Unit]
Description=Bearer-auth proxy for local factory store
After=network-online.target factory-store-sqld.service

[Service]
Type=simple
Environment="STORE_PROXY_TOKEN_FILE=$store_proxy_token"
Environment="STORE_LOCAL_URL=$store_local_url"
Environment="STORE_PROXY_PORT=$store_proxy_port"
ExecStart="$python" "$repo/factory/local/store/auth_proxy.py"
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
cat >"$units/factory-store-backup.service" <<UNIT
[Unit]
Description=Snapshot the local factory store

[Service]
Type=oneshot
Environment="STORE_LIVE=$store_live"
Environment="STORE_BACKUP_DIR=$store_backup_dir"
Environment="STORE_BACKUP_KEEP=${STORE_BACKUP_KEEP:-24}"
ExecStart="$python" -I "$repo/factory/local/store/backup.py"
UNIT
cat >"$units/factory-store-backup.timer" <<'UNIT'
[Unit]
Description=Snapshot the local factory store every hour

[Timer]
OnCalendar=hourly
OnStartupSec=5min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
cat >"$units/factory-store-turso.service" <<UNIT
[Unit]
Description=Copy the factory store to Turso
After=factory-store-sqld.service

[Service]
Type=oneshot
Environment="STORE_LIVE=$store_live"
Environment="STORE_MIRROR=$store_mirror"
Environment="STORE_LOCAL_URL=$store_local_url/v2/pipeline"
Environment="STORE_TURSO_URL=$store_turso_url"
Environment="STORE_TURSO_TOKEN_FILE=$store_turso_token"
ExecStart="$python" -I "$repo/factory/local/store/turso_sync.py"
UNIT
cat >"$units/factory-store-turso.timer" <<'UNIT'
[Unit]
Description=Hourly factory store copy to Turso

[Timer]
OnStartupSec=10min
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
UNIT
cat >"$units/factory-github-webhook.service" <<UNIT
[Unit]
Description=Record GitHub webhooks into the local factory store
After=factory-store-sqld.service

[Service]
Type=simple
Environment="FACTORY_TURSO_URL=$store_url"
Environment="FACTORY_WEBHOOK_SECRET_FILE=$webhook_secret"
ExecStart="$python" "$repo/factory/.github/scripts/factory_github_webhook.py" --port "$webhook_port" --repo "$github_repo"
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
cat >"$units/factory-github-catchup.service" <<UNIT
[Unit]
Description=Re-request GitHub webhooks this computer missed
After=factory-github-webhook.service network-online.target

[Service]
Type=oneshot
Environment="FACTORY_TURSO_URL=$store_url"
ExecStart="$python" "$repo/factory/.github/scripts/factory_github_catchup.py" catch-up --repo "$github_repo" --hook "$catchup_hook"
UNIT
cat >"$units/factory-github-catchup.timer" <<'UNIT'
[Unit]
Description=Catch up missed GitHub webhooks after boot and every 6 hours

[Timer]
OnStartupSec=3min
OnUnitActiveSec=6h

[Install]
WantedBy=timers.target
UNIT
coordinator_unit() {
  local name=$1 script=$2 description=$3
  cat >"$units/$name.service" <<UNIT
[Unit]
Description=$description

[Service]
Type=oneshot
Environment="PATH=$HOME/.opencode/bin:/home/josh/.local/bin:/usr/local/bin:/usr/bin:/bin"
Environment=NO_UPDATE_NOTIFIER=1
Environment="FACTORY_LOCAL_STATE_DIR=$state_dir"
Environment="FACTORY_ADOPTER_DIR=$adopter"
Environment="FACTORY_REPO=$github_repo"
Environment="FACTORY_TURSO_URL=$store_url"
ExecStart="$python" -I "$repo/factory/local/coordinator/$script" --apply
TimeoutStartSec=900
Nice=10
UNIT
}
coordinator_unit coordinator-ask ask.py "Coordinator: Free model comments on stuck changes"
coordinator_unit coordinator-handout handout.py "Coordinator: keep the cloud factory going and hand out work, no AI"
coordinator_unit coordinator-tick tick.py "Coordinator: Merge approved green changes, no AI"
cat >"$units/coordinator-handout.timer" <<'UNIT'
[Unit]
Description=Coordinator: hand out work every 5 minutes

[Timer]
OnActiveSec=1min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT
cat >"$units/coordinator-tick.timer" <<'UNIT'
[Unit]
Description=Coordinator: merge ready changes every 15 minutes

[Timer]
OnActiveSec=15min
OnUnitActiveSec=15min
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT
cat >"$units/coordinator-ask.timer" <<'UNIT'
[Unit]
Description=Coordinator: hourly judgement step

[Timer]
OnActiveSec=1h
OnUnitActiveSec=1h
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT
cat >"$units/rotisserie-factory-watchdog.service" <<UNIT
[Unit]
Description=Rotisserie factory out-of-band watchdog
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$adopter
Environment="PATH=$HOME/.opencode/bin:/usr/local/bin:/usr/bin:/bin"
Environment="ROTISSERIE_PYTHON=$python"
Environment="FACTORY_TURSO_URL=$store_url"
ExecStart="$repo/factory/scripts/run-factory-watchdog.sh" --workdir "$adopter" --local-lane
TimeoutStartSec=3900
Nice=10
UNIT
cat >"$units/rotisserie-factory-watchdog.timer" <<'UNIT'
[Unit]
Description=Run the Rotisserie factory watchdog every ten minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min
AccuracySec=1min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
cat >"$units/rotisserie-update.service" <<UNIT
[Unit]
Description=Install the latest baste when Rotisserie's main branch moves

[Service]
Type=oneshot
$environment
ExecStart="$here/update-baste.sh" "$adopter"
TimeoutStartSec=900
Nice=10
UNIT
cat >"$units/rotisserie-update.timer" <<'UNIT'
[Unit]
Description=Check for a new baste every two minutes

[Timer]
OnBootSec=1min
OnUnitInactiveSec=2min
AccuracySec=10s

[Install]
WantedBy=timers.target
UNIT
re_age_unit() {
  local name=$1 directory=$2 delay=$3
  cat >"$units/$name.service" <<UNIT
[Unit]
Description=Make old pull requests current in $(basename "$directory")

[Service]
Type=oneshot
$environment
WorkingDirectory=$directory
ExecStart="$baste" re-age --stale
TimeoutStartSec=900
Nice=10
UNIT
  cat >"$units/$name.timer" <<UNIT
[Unit]
Description=Look for old pull requests every hour in $(basename "$directory")

[Timer]
OnBootSec=$delay
OnUnitInactiveSec=1h

[Install]
WantedBy=timers.target
UNIT
}
re_age_unit rotisserie-re-age "$adopter" 5min
re_age_unit rotisserie-re-age-self "$repo" 10min
cat >"$units/rotisserie-labels.service" <<UNIT
[Unit]
Description=Repair factory labels from the factory database

[Service]
Type=oneshot
$environment
WorkingDirectory=$adopter
ExecStart=flock -w 300 %t/rotisserie-baste.lock "$baste" labels --repair
TimeoutStartSec=300
Nice=10
UNIT
cat >"$units/rotisserie-labels.timer" <<'UNIT'
[Unit]
Description=Repair factory labels every ten minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
UNIT

[[ "$(loginctl show-user "$(id -un)" -p Linger --value)" == yes ]] || loginctl enable-linger
systemctl --user disable --now rotisserie-board-live.service 2>/dev/null || true
rm -rf "$units/rotisserie-board-live.service" "$units/rotisserie-board-live.service.d"
systemctl --user daemon-reload
systemctl --user enable --now \
  factory-store-sqld.service factory-store-proxy.service \
  factory-github-webhook.service \
  factory-store-backup.timer factory-store-turso.timer \
  factory-github-catchup.timer \
  coordinator-ask.timer coordinator-handout.timer coordinator-tick.timer \
  rotisserie-factory-watchdog.timer \
  rotisserie-labels.timer rotisserie-update.timer \
  rotisserie-re-age.timer rotisserie-re-age-self.timer
