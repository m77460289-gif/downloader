#!/usr/bin/env bash
# Reinstall + restart the bridge service. Safe to run repeatedly.
set -u
DIR="$HOME/workspace/matin/02-messengers/bale-bridge"
if ! systemctl is-active --quiet matin-bale-bridge 2>/dev/null; then
  sudo cp "$DIR/matin-bale-bridge.service" /etc/systemd/system/matin-bale-bridge.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now matin-bale-bridge
fi
systemctl is-active matin-bale-bridge
