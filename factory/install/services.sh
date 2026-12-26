#!/usr/bin/env bash
# Install the systemd user services that keep baste current.
#
# Usage: services.sh ADOPTER_DIR
#
# Run again after moving a checkout or the claim database. PATH and the settings
# named below are taken from this shell; the database token itself is never
# copied, only the path of the file that holds it. Remove with:
#   systemctl --user disable --now rotisserie-labels.timer rotisserie-update.timer rotisserie-re-age.timer rotisserie-re-age-self.timer
set -Eeuo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
adopter="$(cd "$1" && pwd)"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$units"

environment=""
for name in PATH CARGO_TARGET_DIR FACTORY_TURSO_URL FACTORY_TURSO_TOKEN_FILE FACTORY_STATE_SQLITE; do
  value="${!name:-}"
  # systemd reads % as a specifier.
  [[ -z "$value" ]] || environment+="Environment=\"$name=${value//%/%%}\""$'\n'
done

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
cat >"$units/rotisserie-update.timer" <<UNIT
[Unit]
Description=Check for a new baste every two minutes

[Timer]
OnBootSec=1min
OnUnitInactiveSec=2min
AccuracySec=10s

[Install]
WantedBy=timers.target
UNIT
# Both repositories get old pull requests made current: the adopter and Rotisserie.
re_age_unit() {
  local name=$1 directory=$2 delay=$3
  cat >"$units/$name.service" <<UNIT
[Unit]
Description=Make old pull requests current in $(basename "$directory")

[Service]
Type=oneshot
$environment
WorkingDirectory=$directory
ExecStart="$adopter/.venv/bin/baste" re-age --stale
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
re_age_unit rotisserie-re-age-self "$(cd "$here/../.." && pwd)" 10min
# The cloud factory still reads state labels, so repair them from the database.
cat >"$units/rotisserie-labels.service" <<UNIT
[Unit]
Description=Repair factory labels from the factory database

[Service]
Type=oneshot
$environment
WorkingDirectory=$adopter
# Never while update-baste.sh reinstalls baste.
ExecStart=flock -w 300 %t/rotisserie-baste.lock "$adopter/.venv/bin/baste" labels --repair
TimeoutStartSec=300
Nice=10
UNIT
cat >"$units/rotisserie-labels.timer" <<UNIT
[Unit]
Description=Repair factory labels every ten minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
UNIT
# Without lingering, systemd stops these when the last login session closes.
[[ "$(loginctl show-user "$(id -un)" -p Linger --value)" == yes ]] || loginctl enable-linger
# Earlier versions answered claim comments and published a GitHub board from here.
systemctl --user disable --now rotisserie-board-live.service 2>/dev/null || true
rm -rf "$units/rotisserie-board-live.service" "$units/rotisserie-board-live.service.d"
systemctl --user daemon-reload
systemctl --user enable --now rotisserie-labels.timer rotisserie-update.timer rotisserie-re-age.timer rotisserie-re-age-self.timer
