#!/usr/bin/env bash
# Install the systemd user services that keep the board live and baste current.
#
# Usage: services.sh ADOPTER_DIR DISCUSSION_NUMBER
#
# Run again after moving a checkout. PATH and CARGO_TARGET_DIR are taken from
# this shell. Remove with:
#   systemctl --user disable --now rotisserie-board-live.service rotisserie-update.timer
set -Eeuo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
adopter="$(cd "$1" && pwd)"
discussion="$2"
[[ "$discussion" =~ ^[0-9]+$ ]] || { echo "services: discussion must be a number" >&2; exit 1; }
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$units"

environment="Environment=\"PATH=$PATH\""
[[ -z "${CARGO_TARGET_DIR:-}" ]] ||
  environment+=$'\n'"Environment=\"CARGO_TARGET_DIR=$CARGO_TARGET_DIR\""

cat >"$units/rotisserie-board-live.service" <<UNIT
[Unit]
Description=Keep the Rotisserie factory board and claim answers live

[Service]
$environment
ExecStart="$here/board-live.sh" "$adopter" $discussion
Restart=always
RestartSec=10
Nice=10

[Install]
WantedBy=default.target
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
systemctl --user daemon-reload
systemctl --user enable --now rotisserie-board-live.service rotisserie-update.timer
