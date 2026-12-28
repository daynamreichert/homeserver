#!/usr/bin/env bash

# Template for a cron loop script.
# Copy this file, rename it, and replace the body.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_PREFIX="[$(date -Is)] [$(basename "$0")]"

log() {
    echo "$LOG_PREFIX $*"
}

log "Starting"
# TODO: your task here
log "Done"
