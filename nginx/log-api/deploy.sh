#!/usr/bin/env bash
# Deploy a homeserver branch into an isolated git worktree (.deploy/live) and
# recreate the nginx stack from that worktree. The development working tree is
# never checked out / reset, so in-progress code is not lost or overwritten.
#
# Usage: deploy.sh <branch>       (run on the host)
# Safety: set -euo pipefail so any failure aborts before touching the live stack.
set -euo pipefail

BRANCH="${1:?usage: deploy.sh <branch>}"

# Resolve repo root from this script's own location: <repo>/nginx/log-api/deploy.sh
SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
WT="$REPO/.deploy/live"
STATE_DIR="$REPO/.deploy"
PROJECT="${DEPLOY_COMPOSE_PROJECT:-nginx}"

# Refresh remote refs (read-only; does not touch the working tree).
git -C "$REPO" fetch origin --prune --quiet

# (Re)create the live worktree. It is detached so we never fight branch state.
git -C "$REPO" worktree prune
if [ -e "$WT" ] && [ ! -f "$WT/.git" ]; then
  # Stale/unregistered leftover dir — clear it before adding the worktree.
  rm -rf "$WT"
fi
if [ ! -f "$WT/.git" ]; then
  git -C "$REPO" worktree add --detach "$WT" "origin/$BRANCH"
else
  git -C "$WT" fetch origin --prune --quiet
  git -C "$WT" reset --hard --quiet "origin/$BRANCH"
  git -C "$WT" clean -fd --quiet
fi

# Preserve live runtime/state dirs (gitignored, not part of any branch) by
# sharing them from the main repo instead of using worktree-local copies.
mkdir -p "$REPO/nginx/log-api/uploads"
ln -sfn "$REPO/nginx/data"               "$WT/nginx/data"
ln -sfn "$REPO/nginx/letsencrypt"        "$WT/nginx/letsencrypt"
ln -sfn "$REPO/nginx/log-api/uploads"    "$WT/nginx/log-api/uploads"

# Record what is now live so the API can report it without detached-HEAD guesswork.
mkdir -p "$STATE_DIR"
printf '%s\n' "$BRANCH" > "$STATE_DIR/branch"
printf '%s\n' "$(git -C "$WT" rev-parse --short HEAD)" > "$STATE_DIR/sha"

# Recreate the stack from the branch's compose file under a FIXED project name
# so the same container set (nginx-app-1, nginx-log-api-1) is reused. App first,
# then log-api (which runs this very command) last, so we're killed after the
# proxy manager has fully recreated.
COMPOSE_PROJECT_NAME="$PROJECT" docker compose -f "$WT/nginx/docker-compose.yml" up -d app
COMPOSE_PROJECT_NAME="$PROJECT" docker compose -f "$WT/nginx/docker-compose.yml" up -d log-api

echo "deployed origin/$BRANCH ($(cat "$STATE_DIR/sha")) into $WT (project=$PROJECT)"