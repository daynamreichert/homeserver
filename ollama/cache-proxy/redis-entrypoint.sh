#!/bin/sh
set -eu

set -- redis-server \
  --save "" \
  --appendonly no \
  --maxmemory "${REDIS_MAXMEMORY:-64mb}" \
  --maxmemory-policy volatile-lru

if [ -n "${REDIS_REQUIREPASS:-}" ]; then
  set -- "$@" --requirepass "${REDIS_REQUIREPASS}"
fi

exec "$@"
