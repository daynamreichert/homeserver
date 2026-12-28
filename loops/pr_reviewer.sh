#!/usr/bin/env bash

# Autonomous GitHub pull-request reviewer loop.
#
# Looks for open PRs that have not been reviewed yet and runs a headless
# OpenCode session to review each one exactly once. The session posts review
# comments ONLY for concrete problems that would cause bugs or issues (logic
# bugs, security holes, crashes, race conditions, data loss, resource leaks,
# broken error handling, regressions). It does NOT critique style, formatting,
# naming, or performance nits, and does NOT give compliments.
#
# Intended to run every 5 minutes from cron. Requires `gh` authenticated, `jq`,
# and `git`. Does all git context work in a dedicated worktree under .state/ so
# it never disturbs your checked-out branch or uncommitted changes.
#
# Optional configuration (environment or loops/.env):
#   GITHUB_REPO      "owner/repo" to operate on (default: auto-detected via
#                    `gh repo view`, falling back to daynamreichert/homeserver)
#   INCLUDE_DRAFTS   also review draft PRs (default: 1 = include drafts;
#                    set 0 to skip)
#   REVIEW_SELF      also review PRs authored by the authenticated gh user
#                    (default: 1 = include your own PRs; set 0 to skip)
#   OPENCODE_BIN     Path to the opencode binary (default: from PATH)
#   OPENCODE_MODEL   Model ref for headless sessions
#                    (default: openrouter/~deepseek/deepseek-flash-latest)
#   OPENCODE_TIMEOUT Maximum seconds per headless review session (default: 900)
#   NTFY_URL         ntfy base URL for failure notifications (default: empty)
#   NOTIFY_TOPIC     ntfy topic for notifications (default: homeserver-notifications)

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

GITHUB_REPO="${GITHUB_REPO:-}"
if [[ -z "$GITHUB_REPO" ]]; then
    GITHUB_REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null || true)"
fi
GITHUB_REPO="${GITHUB_REPO:-daynamreichert/homeserver}"
INCLUDE_DRAFTS="${INCLUDE_DRAFTS:-1}"
REVIEW_SELF="${REVIEW_SELF:-1}"
OPENCODE_BIN="${OPENCODE_BIN:-$(command -v opencode || true)}"
OPENCODE_BIN="${OPENCODE_BIN:-$HOME/.opencode/bin/opencode}"
OPENCODE_MODEL="${OPENCODE_MODEL:-openrouter/~deepseek/deepseek-flash-latest}"
OPENCODE_TIMEOUT="${OPENCODE_TIMEOUT:-900}"
NTFY_URL="${NTFY_URL:-}"
NTFY_URL="${NTFY_URL%/}"
NOTIFY_TOPIC="${NOTIFY_TOPIC:-homeserver-notifications}"

STATE_DIR="$ROOT_DIR/loops/.state"
STATE_FILE="$STATE_DIR/pr_reviewer.state.json"
LOCK_FILE="$STATE_DIR/pr_reviewer.lock"
WORKTREE="$STATE_DIR/pr_reviewer_wt"

mkdir -p "$STATE_DIR"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

log() {
    echo "[$(date -Is)] [pr_reviewer] $*"
}

notify() {
    [[ -n "$NTFY_URL" ]] || return 0
    curl -fsS -m 30 -d "[pr_reviewer] $1" \
        "$NTFY_URL/$NOTIFY_TOPIC" >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------- state ----
init_state() {
    if [[ ! -s "$STATE_FILE" ]]; then
        local tmp
        tmp="$(mktemp "$STATE_DIR/pr_reviewer.state.json.XXXXXX")"
        jq -n '{reviewed: []}' > "$tmp"
        mv "$tmp" "$STATE_FILE"
    fi
}

set_state() {
    local tmp
    tmp="$(mktemp "$STATE_DIR/pr_reviewer.state.json.XXXXXX")"
    jq "$@" "$STATE_FILE" > "$tmp"
    mv "$tmp" "$STATE_FILE"
}

is_reviewed() {
    local n="$1" f=0
    while IFS= read -r r; do
        [[ -n "$r" && "$r" == "$n" ]] && { f=1; break; }
    done < <(jq -r '.reviewed[]?' "$STATE_FILE")
    [[ "$f" -eq 1 ]]
}

mark_reviewed() {
    set_state --arg n "$1" '.reviewed = ((.reviewed // []) + [$n | tonumber] | unique)'
}

# ------------------------------------------------------------- worktree ----
# Point the shared review worktree at a given PR branch head (detached), so the
# review session can inspect surrounding code for context. Creates it if needed.
point_worktree() {
    local head_ref="$1"
    (cd "$ROOT_DIR" && git fetch -q origin)

    if git -C "$ROOT_DIR" worktree list --porcelain | grep -q "path $WORKTREE"; then
        git -C "$ROOT_DIR" worktree remove --force "$WORKTREE" >/dev/null 2>&1 || true
    fi
    git -C "$ROOT_DIR" worktree add --detach "$WORKTREE" "origin/$head_ref" >/dev/null \
        || { log "Could not create worktree at origin/$head_ref"; return 1; }
}

remove_worktree() {
    if git -C "$ROOT_DIR" worktree list --porcelain | grep -q "path $WORKTREE"; then
        git -C "$ROOT_DIR" worktree remove --force "$WORKTREE" >/dev/null 2>&1 || true
    fi
}

# ---------------------------------------------------------------- gh -------
current_user() { gh api user --jq .login 2>/dev/null || true; }

# List candidate PRs as JSON lines: number, title, isDraft, author, headRefName.
candidate_prs() {
    gh pr list --repo "$GITHUB_REPO" --state open --limit 100 \
        --json number,title,isDraft,author,headRefName
}

run_opencode() { # run_opencode <title> <prompt>
    local title="$1" prompt="$2"
    [[ -x "$OPENCODE_BIN" ]] || {
        log "OpenCode binary not found: $OPENCODE_BIN"
        notify "OpenCode binary not found: $OPENCODE_BIN"
        return 1
    }
    if ! (cd "$WORKTREE" && timeout "$OPENCODE_TIMEOUT" \
        "$OPENCODE_BIN" run --auto --model "$OPENCODE_MODEL" \
        --title "$title" "$prompt"); then
        log "OpenCode run failed/timeout for: $title"
        notify "OpenCode run failed/timeout for: $title"
        return 1
    fi
}

# ---------------------------------------------------------- prompt --------
build_review_prompt() {
    local pr="$1" author="$2" title="$3" head_ref="$4"
    cat <<EOF
You are an autonomous code-review session. Review GitHub pull request #$pr in
$GITHUB_REPO for CONCRETE problems that would cause bugs or issues.

A checkout of the PR branch ($head_ref) is at $WORKTREE. The PR was authored by
$author, titled:

$title

Work:
1. Start from $WORKTREE and review the changes in the PR head branch.
   Fetch the exact diff with: gh pr diff $pr --repo $GITHUB_REPO
2. Inspect the changed hunks and the surrounding code in the worktree for
   context (git log, git grep, reading files).
3. Identify only issues that will cause bugs or operational problems:
   - Logic errors, off-by-one, wrong comparisons, unhandled edge cases
   - Security vulnerabilities (injection, auth bypass, secret leakage,
     unsafe deserialization, path traversal, missing validation)
   - Crashes, null/undefined dereferences, concurrency/race conditions
   - Data loss, corruption, broken error handling that swallows failures
   - Regressions, breaking changes to existing behavior
   Do NOT comment on style, formatting, naming, or performance unless it would
   cause a correctness bug. Do NOT give compliments, no "LGTM", no "nice work".

For each genuine issue, post an inline review comment for its exact file and
line, or if inline placement is uncertain, list it in a single review comment
body. Always post findings via:

  gh pr review $pr --repo $GITHUB_REPO --comment --body "<concise markdown
  list of each concrete bug with file:line and why it causes a problem>"

If the diff has NO genuine bug-causing issues, post NO comment at all.

Do not modify any files, do not commit, do not create branches. Review only.
Do not ask for confirmation. Do not create a PR.
EOF
}

# --------------------------------------------------------- actions --------
review_pr() {
    local number="$1" author="$2" title="$3" head_ref="$4"
    log "Reviewing PR #$number ($title) by $author"

    if ! point_worktree "$head_ref"; then
        notify "review_pr: could not set up worktree for PR #$number"
        return 1
    fi

    if run_opencode "review PR #$number" \
        "$(build_review_prompt "$number" "$author" "$title" "$head_ref")"; then
        mark_reviewed "$number"
        log "Reviewed PR #$number"
    else
        log "Review session failed for PR #$number; leaving unreviewed for a later run"
    fi

    remove_worktree
}

# --------------------------------------------------------------- main -------
init_state
log "Running (repo=$GITHUB_REPO)"

self_login="$(current_user)"

prs="$(candidate_prs)"
if [[ -z "$prs" || "$prs" == "[]" ]]; then
    log "No open PRs"
    exit 0
fi

reviewed_any=0
while IFS= read -r num; do
    [[ -n "$num" ]] || continue

    # Pull the JSON for this PR number for filtering fields.
    item="$(jq -c --argjson n "$num" '.[] | select(.number == $n)' <<< "$prs")"
    [[ -n "$item" ]] || continue

    is_draft="$(jq -r '.isDraft' <<< "$item")"
    pr_author="$(jq -r '.author.login // .author // "unknown"' <<< "$item")"
    pr_title="$(jq -r '.title' <<< "$item")"
    head_ref="$(jq -r '.headRefName' <<< "$item")"

    # Skip drafts unless requested.
    if [[ "$INCLUDE_DRAFTS" != "1" && "$is_draft" == "true" ]]; then
        log "Skipping draft PR #$num"
        continue
    fi
    # Skip own PRs unless requested.
    if [[ "$REVIEW_SELF" != "1" && -n "$self_login" && "$pr_author" == "$self_login" ]]; then
        log "Skipping own PR #$num"
        continue
    fi
    # Only review each PR once.
    if is_reviewed "$num"; then
        log "PR #$num already reviewed"
        continue
    fi

    review_pr "$num" "$pr_author" "$pr_title" "$head_ref"
    reviewed_any=1
done < <(jq -r '.[].number' <<< "$prs")

if [[ "$reviewed_any" -eq 0 ]]; then
    log "No new PRs to review"
fi
exit 0