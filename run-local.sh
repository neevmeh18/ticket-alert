#!/bin/bash
# Laptop check: reads the District match page in detail (District blocks GitHub's servers).
# Secrets (NTFY_TOPIC, optional BREVO_API_KEY, ALERT_EMAILS) live in ~/.config/ticket-alert.env.
set -a; source "$HOME/.config/ticket-alert.env"; set +a
export CHECKS=event HEARTBEAT=0 ACTIVE_HOURS=6-20
export STATE_FILE="$HOME/Library/Application Support/ticket-alert/state.json"
exec /usr/bin/env python3 -I "$(dirname "$0")/check.py"
