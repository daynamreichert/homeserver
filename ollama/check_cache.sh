#!/usr/bin/env bash
# Verify the optional Ollama cache proxy: health, hit-rate, Redis memory,
# ollama ps (resident model), and host available RAM.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE_URL="${OLLAMA_CACHE_URL:-http://localhost:11434}"
MIN_AVAILABLE_MB="${OLLAMA_CACHE_MIN_AVAILABLE_MB:-1024}"

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "missing required command: $1" >&2
    exit 1
  fi
}

pretty_json() {
  if command -v jq >/dev/null 2>&1; then
    jq .
  else
    python3 -m json.tool
  fi
}

require_cmd curl
require_cmd python3

echo "== Cache health =="
if ! curl -fsS "${CACHE_URL}/healthz"; then
  echo "cache health check failed: ${CACHE_URL}/healthz" >&2
  exit 1
fi
echo

echo "== Cache stats / hit rate =="
STATS_RAW="$(curl -fsS "${CACHE_URL}/cache/stats")"
printf '%s\n' "$STATS_RAW" | pretty_json

echo "== Resident Ollama models (ollama ps) =="
if command -v docker >/dev/null 2>&1; then
  if docker ps --format '{{.Names}}' | grep -qx 'ollama'; then
    docker exec ollama ollama ps || echo "warning: could not run 'ollama ps'" >&2
  else
    echo "container 'ollama' is not running"
  fi
else
  echo "docker not available; skipping ollama ps"
fi

echo "== Redis memory =="
if command -v docker >/dev/null 2>&1; then
  if docker ps --format '{{.Names}}' | grep -qx 'ollama-redis'; then
    docker exec ollama-redis redis-cli INFO memory \
      | grep -E '^(used_memory_human|used_memory_peak_human|maxmemory_human|maxmemory_policy):' \
      || true
  else
    echo "container 'ollama-redis' is not running"
  fi
fi

echo "== Host memory (MB) =="
AVAILABLE_MB="$(awk '/MemAvailable:/ {print int($2/1024)}' /proc/meminfo)"
awk '/MemTotal:|MemAvailable:|SwapTotal:|SwapFree:/ {printf "%-14s %s\n", $1, $2/1024 " MB"}' /proc/meminfo
echo "MemAvailable:  ${AVAILABLE_MB} MB (minimum required: ${MIN_AVAILABLE_MB} MB)"

if [ "${AVAILABLE_MB}" -lt "${MIN_AVAILABLE_MB}" ]; then
  echo "host available memory is below threshold; Ollama model may be under pressure" >&2
  exit 1
fi

echo
echo "OK: cache proxy healthy and host memory above threshold"
