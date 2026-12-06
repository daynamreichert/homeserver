#!/usr/bin/env bash

# Run docker compose up for all service folders that contain a docker-compose.yml
# Usage: ./scripts/run_all.sh [up|down|restart|logs]
# Default action is "up".

set -euo pipefail

ACTION="${1:-up}"  # up, down, restart, logs

# Find all docker-compose.yml files under the repository root (depth 1 directories)
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

find "$ROOT_DIR" -maxdepth 2 -type f -name 'docker-compose.yml' | while read -r COMPOSE_FILE; do
    DIR=$(dirname "$COMPOSE_FILE")
    echo "=== $ACTION in $DIR ==="
    case "$ACTION" in
        up)
            docker compose -f "$COMPOSE_FILE" up -d
            ;;
        down)
            docker compose -f "$COMPOSE_FILE" down
            ;;
        restart)
            docker compose -f "$COMPOSE_FILE" restart
            ;;
        logs)
            docker compose -f "$COMPOSE_FILE" logs -f
            ;;
        *)
            echo "Unknown action: $ACTION"
            exit 1
            ;;
    esac
    echo ""
done
