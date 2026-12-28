#!/usr/bin/env bash

# Check Wi-Fi connectivity and restart the wireless connection if it is down.
#
# Intended to run periodically from cron (for example every 5 minutes).
#
# Optional configuration (environment or loops/.env):
#   WIFI_IFACE       Wireless interface (default: auto-detected via nmcli)
#   PING_TARGET      Host to ping to verify connectivity (default: default
#                    gateway for the interface, falling back to 1.1.1.1)
#   PING_COUNT       Number of ping attempts (default: 3)
#   RECONNECT_DELAY  Seconds to wait between disconnect and connect (default: 2)
#   VERIFY_DELAY     Seconds to wait before verifying reconnect (default: 5)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Load optional local config (gitignored)
if [[ -f "$SCRIPT_DIR/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/.env"
    set +a
fi

STATE_DIR="$ROOT_DIR/loops/.state"
LOCK_FILE="$STATE_DIR/wifi_check.lock"
mkdir -p "$STATE_DIR"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

log() {
    echo "[$(date -Is)] [wifi_check] $*"
}

wifi_interface() {
    local iface="${WIFI_IFACE:-}"
    if [[ -n "$iface" ]]; then
        echo "$iface"
        return
    fi
    nmcli -t -f DEVICE,TYPE device status | awk -F: '$2 == "wifi" { print $1; exit }'
}

run_nmcli() {
    if [[ "$EUID" -eq 0 ]]; then
        nmcli "$@"
    else
        sudo -n nmcli "$@"
    fi
}

IFACE="$(wifi_interface)"
if [[ -z "$IFACE" ]]; then
    log "No Wi-Fi interface found"
    exit 1
fi

PING_COUNT="${PING_COUNT:-3}"
RECONNECT_DELAY="${RECONNECT_DELAY:-2}"
VERIFY_DELAY="${VERIFY_DELAY:-5}"

is_connected() {
    local state
    state="$(nmcli -t -f GENERAL.STATE device show "$IFACE" 2>/dev/null || true)"
    [[ "$state" == *"(connected)"* ]] || return 1

    local target="${PING_TARGET:-}"
    if [[ -z "$target" ]]; then
        target="$(ip -4 route show default dev "$IFACE" 2>/dev/null | awk '{ print $3; exit }' || true)"
    fi
    target="${target:-1.1.1.1}"

    ping -c "$PING_COUNT" -W 2 -I "$IFACE" "$target" >/dev/null 2>&1
}

if is_connected; then
    exit 0
fi

log "Wi-Fi $IFACE is down; restarting connection"

# Toggle the connection off and on again.
run_nmcli device disconnect "$IFACE" >/dev/null 2>&1 || true
sleep "$RECONNECT_DELAY"

if ! run_nmcli device connect "$IFACE" >/dev/null 2>&1; then
    log "Connect failed; toggling Wi-Fi radio"
    run_nmcli radio wifi off >/dev/null 2>&1 || true
    sleep "$RECONNECT_DELAY"
    run_nmcli radio wifi on >/dev/null 2>&1 || true
    sleep "$RECONNECT_DELAY"
    run_nmcli device connect "$IFACE" >/dev/null 2>&1 || true
fi

sleep "$VERIFY_DELAY"

if is_connected; then
    log "Wi-Fi $IFACE restored"
else
    log "Wi-Fi $IFACE still down after restart"
    exit 1
fi
