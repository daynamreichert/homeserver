#!/usr/bin/env bash

# Autonomous GitHub issue fixer loop.
#
# Takes the oldest open issue in the repo, opens a draft PR to fix it, then
# polls the PR every run looking for new comments; when there are new comments
# it runs a headless OpenCode session to address them and push the updates.
# It does NOT move on to the next issue until the current issue is closed.
#
# Intended to run every 5 minutes from cron.
#
# Flow per run (state machine in .state/issue_fixer.state.json):
#   - no current issue  -> pick oldest open issue, create a branch + worktree,
#     run OpenCode to implement the fix, push, fill the PR description from the
#     .github/pull_request_template.md, open a DRAFT PR.
#   - current issue is CLOSED -> note it, close the (still-open) draft PR,
#     clean up the branch/worktree, record it as done, then start the next
#     open issue. Does not skip ahead while the current one is open.
#   - current issue still OPEN -> if the PR has drifted from the base branch and
#     now has merge conflicts, resolve them (merge main cleanly, or hand the
#     conflicted tree to OpenCode) before anything else. Then fetch the draft PR's
#     comments (top-level + inline review). Comments that carry the
#     `<!-- issue fixer comment -->` marker are the loop's own (summaries it
#     posts after addressing feedback) and are ignored. Any other new comments
#     run OpenCode to address them and push. If nothing new, do nothing. Once no
#     open review threads remain (all comments resolved/outdated), mark the
#     draft PR ready for review.
#
# All git work happens in a dedicated worktree under .state/ so this loop never
# disturbs the user's working tree or checked-out branch.
#
# Optional configuration (environment or loops/.env):
#   GITHUB_REPO       "owner/repo" to operate on (default: auto-detected via
#                     `gh repo view`, falling back to daynamreichert/homeserver)
#   BRANCH_PREFIX     Branch prefix for fix branches (default: fix/issue-)
#   OPENCODE_BIN      Path to the opencode binary (default: from PATH)
#   OPENCODE_MODEL    Model ref for headless sessions
#                     (default: openrouter/~deepseek/deepseek-flash-latest)
#   OPENCODE_TIMEOUT  Maximum seconds per headless session (default: 1800)
#   READY_GRACE_SECONDS  How long the PR must have no open review threads
#                     before it is marked ready (default: 1800 = 30m)
#   NTFY_URL          ntfy base URL for failure notifications (default: empty)
#   NOTIFY_TOPIC      ntfy topic for notifications (default: homeserver-notifications)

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
# Every comment this loop posts carries this exact marker (summaries after
# addressing feedback, conflict-resolution notes, close notes). A comment
# containing the marker is recognized as the loop's own and is never treated as
# new review feedback, so no per-comment bookkeeping is needed for them.
ISSUE_FIXER_TAG='<!-- issue fixer comment -->'
BRANCH_PREFIX="${BRANCH_PREFIX:-fix/issue-}"
OPENCODE_BIN="${OPENCODE_BIN:-$(command -v opencode || true)}"
OPENCODE_BIN="${OPENCODE_BIN:-$HOME/.opencode/bin/opencode}"
OPENCODE_MODEL="${OPENCODE_MODEL:-openrouter/~deepseek/deepseek-flash-latest}"
OPENCODE_TIMEOUT="${OPENCODE_TIMEOUT:-1800}"
# How long the PR must have no open review threads before it is marked ready.
READY_GRACE_SECONDS="${READY_GRACE_SECONDS:-1800}"
NTFY_URL="${NTFY_URL:-}"
NTFY_URL="${NTFY_URL%/}"
NOTIFY_TOPIC="${NOTIFY_TOPIC:-homeserver-notifications}"

STATE_DIR="$ROOT_DIR/loops/.state"
STATE_FILE="$STATE_DIR/issue_fixer.state.json"
LOCK_FILE="$STATE_DIR/issue_fixer.lock"
WORKTREE="$STATE_DIR/issue_fixer_wt"
# The fix session writes a completed PR body (per .github/pull_request_template.md)
# to this file, which the script then passes to `gh pr create`. It lives in the
# gitignored state dir so it never pollutes the branch/worktree.
PR_BODY_FILE="$STATE_DIR/issue_fixer_pr_body.md"
PR_TEMPLATE="$ROOT_DIR/.github/pull_request_template.md"

mkdir -p "$STATE_DIR"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

log() {
    echo "[$(date -Is)] [issue_fixer] $*"
}

notify() {
    [[ -n "$NTFY_URL" ]] || return 0
    curl -fsS -m 30 -d "[issue_fixer] $1" \
        "$NTFY_URL/$NOTIFY_TOPIC" >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------- state ----
init_state() {
    if [[ ! -s "$STATE_FILE" ]]; then
        local tmp
        tmp="$(mktemp "$STATE_DIR/issue_fixer.state.json.XXXXXX")"
        jq -n '{current_issue: null, branch: null, pr: null, known_comments: [], ready_clean_since: null, done: []}' > "$tmp"
        mv "$tmp" "$STATE_FILE"
    fi
}

# Write a new state by applying a jq program (and any --arg / --argjson)
# to the current STATE_FILE. All arguments are forwarded so callers can pass
# variables: set_state --arg i 1 --arg b foo '.current_issue = ...'
set_state() {
    local tmp
    tmp="$(mktemp "$STATE_DIR/issue_fixer.state.json.XXXXXX")"
    jq "$@" "$STATE_FILE" > "$tmp"
    mv "$tmp" "$STATE_FILE"
}

# Simple value getters against STATE_FILE.
current_issue() { jq -r '.current_issue // empty' "$STATE_FILE"; }
current_branch() { jq -r '.branch // empty' "$STATE_FILE"; }
current_pr() { jq -r '.pr // empty' "$STATE_FILE"; }
ready_clean_since() { jq -r '.ready_clean_since // empty' "$STATE_FILE"; }

is_done() {
    local n="$1" f=0
    while IFS= read -r d; do
        [[ -n "$d" && "$d" == "$n" ]] && { f=1; break; }
    done < <(jq -r '.done[]?' "$STATE_FILE")
    [[ "$f" -eq 1 ]]
}

record_done() {
    set_state --arg n "$1" '.done = ((.done // []) + [$n | tonumber] | unique)'
}

# ------------------------------------------------------------- worktree ----'
branch_for() { echo "${BRANCH_PREFIX}$1"; }

ensure_worktree() {
    local branch="$1"
    # Refresh remote view so we know whether the branch exists upstream.
    (cd "$ROOT_DIR" && git fetch -q origin)

    if git -C "$ROOT_DIR" worktree list --porcelain | grep -qE "^worktree $WORKTREE$"; then
        (cd "$WORKTREE" && git checkout -q "$branch" 2>/dev/null || true)
        return 0
    fi

    if git -C "$ROOT_DIR" show-ref --verify --quiet "refs/remotes/origin/$branch"; then
        git -C "$ROOT_DIR" worktree add "$WORKTREE" -b "$branch" "origin/$branch" >/dev/null 2>&1 \
            || git -C "$ROOT_DIR" worktree add "$WORKTREE" "origin/$branch" >/dev/null 2>&1
    else
        git -C "$ROOT_DIR" worktree add -b "$branch" "$WORKTREE" origin/main >/dev/null
    fi
}

remove_worktree() {
    local branch="$1"
    if git -C "$ROOT_DIR" worktree list --porcelain | grep -qE "^worktree $WORKTREE$"; then
        git -C "$ROOT_DIR" worktree remove --force "$WORKTREE" >/dev/null 2>&1 || true
    fi
    git -C "$ROOT_DIR" branch -D "$branch" >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------- gh/pp ----'
pick_next_issue() {
    local nums
    nums="$(gh api "repos/$GITHUB_REPO/issues?state=open&per_page=100" \
        --jq 'map(select(has("pull_request") | not)) | sort_by(.number) | .[].number' 2>/dev/null || true)"
    local n
    while IFS= read -r n; do
        [[ -z "$n" ]] && continue
        if ! is_done "$n"; then
            echo "$n"
            return 0
        fi
    done <<< "$nums"
    return 1
}

issue_title() { gh issue view "$1" --repo "$GITHUB_REPO" --json title -q .title 2>/dev/null || echo "issue $1"; }
issue_body()  { gh issue view "$1" --repo "$GITHUB_REPO" --json body  -q .body  2>/dev/null || true; }
issue_state() { gh issue view "$1" --repo "$GITHUB_REPO" --json state -q .state 2>/dev/null || echo ""; }
pr_state()    { gh pr view "$1" --repo "$GITHUB_REPO" --json state,isDraft -q '.state' 2>/dev/null || true; }
pr_is_draft() { gh pr view "$1" --repo "$GITHUB_REPO" --json state,isDraft -q '.isDraft' 2>/dev/null || echo "true"; }

# Returns 0 (true) if the PR still has any "open" review thread. A thread counts
# as open only if it is neither resolved nor outdated; a push that addresses a
# thread auto-outdates it, so outdated threads are treated as handled.
has_open_threads() {
    local pr="$1" owner repo count
    owner="${GITHUB_REPO%%/*}"
    repo="${GITHUB_REPO#*/}"
    count="$(gh api graphql -f owner="$owner" -f repo="$repo" -F number="$pr" \
        -f query='query($owner:String!,$repo:String!,$number:Int!){ repository(owner:$owner,name:$repo){ pullRequest(number:$number){ reviewThreads(first:100){ nodes{ isOutdated isResolved } } } } }' \
        -q '.data.repository.pullRequest.reviewThreads.nodes | [.[] | select(.isOutdated == false) | select(.isResolved == false)] | length' 2>/dev/null || echo "1")"
    # On any error, conservatively assume there are open threads (don't flip).
    [[ -z "$count" ]] && count="1"
    [[ "$count" -gt 0 ]]
}

# Flip the draft PR to "ready for review" only after it has had no open review
# threads continuously for READY_GRACE_SECONDS (default 30m). The timestamp is
# recorded in state (ready_clean_since); any run that sees threads again resets
# it, so the timer reflects a sustained clean state rather than a transient blip.
mark_ready_if_clean() {
    local pr="$1" issue="$2" now since elapsed
    if [[ "$(pr_is_draft "$pr")" != "true" ]]; then
        return 0
    fi

    if has_open_threads "$pr"; then
        # Threads are open again: any existing clean timer is invalidated.
        if [[ -n "$(ready_clean_since)" ]]; then
            set_state --arg n "$pr" --arg i "$issue" '.ready_clean_since = null'
            log "PR #$pr has open review threads again (issue #$issue); resetting ready timer"
        fi
        return 0
    fi

    now="$(date +%s)"
    since="$(ready_clean_since)"
    if [[ -z "$since" ]]; then
        set_state --arg now "$now" '.ready_clean_since = ($now | tonumber)'
        log "PR #$pr has no open review threads (issue #$issue); starting ${READY_GRACE_SECONDS}s ready timer"
        return 0
    fi

    elapsed=$(( now - since ))
    if (( elapsed < READY_GRACE_SECONDS )); then
        log "PR #$pr clean for ${elapsed}s (issue #$issue); waiting ${READY_GRACE_SECONDS}s before marking ready"
        return 0
    fi

    if gh pr ready "$pr" --repo "$GITHUB_REPO" >/dev/null 2>&1; then
        log "Marked PR #$pr ready for review (issue #$issue)"
        notify "Marked PR #$pr ready for review (issue #$issue)"
        set_state '.ready_clean_since = null'
    else
        log "Failed to mark PR #$pr ready (issue #$issue)"
        notify "FAILED to mark PR #$pr ready for review (issue #$issue)"
    fi
}

remote_branch_exists() { git -C "$ROOT_DIR" show-ref --verify --quiet "refs/remotes/origin/$1"; }

# Returns 0 (true) if the PR has merge conflicts with its base branch. Uses
# GitHub's authoritative mergeStateStatus, which is "DIRTY" exactly when the PR
# cannot be merged due to conflicts.
pr_has_merge_conflicts() {
    local pr="$1" s
    s="$(gh pr view "$pr" --repo "$GITHUB_REPO" --json mergeStateStatus -q .mergeStateStatus 2>/dev/null || true)"
    [[ "$s" == "DIRTY" ]]
}

# Resolve merge conflicts between the PR's branch and the base branch (main).
# First try a plain `git merge origin/main`; if it completes cleanly, push the
# no-op/up-to-date branch. If it stops on conflicts, the conflict markers are
# left in the worktree and handed to OpenCode to resolve and push.
resolve_merge_conflicts() {
    local pr="$1" issue="$2" branch="$3"
    log "PR #$pr (issue #$issue) has merge conflicts; resolving"
    ensure_worktree "$branch"
    (cd "$WORKTREE" && git fetch -q origin)

    if (cd "$WORKTREE" && git merge --no-edit origin/main >/dev/null 2>&1); then
        if (cd "$WORKTREE" && git push origin "$branch"); then
            log "Resolved PR #$pr by merging main into $branch"
            notify "Resolved merge conflicts on PR #$pr (issue #$issue) by merging main"
        else
            log "Merged main into $branch but push failed for PR #$pr"
        fi
        return 0
    fi

    log "Merge of main into $branch conflicts for PR #$pr; handing to OpenCode"
    run_opencode "resolve PR #$pr merge conflicts (issue #$issue)" \
        "$(build_conflict_prompt "$issue" "$branch" "$pr")"
}

# Fetch all current comment ids on the PR (top-level discussion + inline review
# comments); also produce a readable payload of "new" comments to work on.
pr_comment_ids() {
    {
        gh api "repos/$GITHUB_REPO/issues/$1/comments" --paginate \
            --jq '.[].id' 2>/dev/null || true
        gh api "repos/$GITHUB_REPO/pulls/$1/comments" --paginate \
            --jq '.[].id' 2>/dev/null || true
    } | grep -E '^[0-9]+$' || true
}

already_known() {
    local id="$1" f=0
    while IFS= read -r k; do
        [[ -n "$k" && "$k" == "$id" ]] && { f=1; break; }
    done < <(jq -r '.known_comments[]?' "$STATE_FILE")
    [[ "$f" -eq 1 ]]
}

# Fetch all comments (top-level discussion + inline review) as tab-separated
# lines "id<author<body" via the list endpoints (one call each). Using the list
# endpoints avoids per-comment GET calls, which can 404 for comment ids that
# nevertheless appear in the lists. jq @tsv escapes tabs/newlines in bodies so
# each comment is emitted on exactly one line.
pr_comment_details() {
    {
        gh api "repos/$GITHUB_REPO/issues/$1/comments" --paginate \
            --jq '.[] | [.id, .user.login, .body] | @tsv' 2>/dev/null || true
        gh api "repos/$GITHUB_REPO/pulls/$1/comments" --paginate \
            --jq '.[] | [.id, .user.login, .body] | @tsv' 2>/dev/null || true
    }
}

known_comments_json() { jq -c '.known_comments // []' "$STATE_FILE"; }

# Record a set of comment ids as already handled so they are never re-addressed.
# Only reviewer (untagged) comment ids land here; the loop's own comments are
# identified by their marker tag instead. Caps the list like the inline logic
# elsewhere in check_comments.
record_known_ids() { # record_known_ids <id...>
    local -a ids=("$@")
    (( ${#ids[@]} > 0 )) || return 0
    local current known
    current="$(printf '%s\n' "${ids[@]}" | jq -R 'select(. != "") | tonumber' | jq -s . 2>/dev/null || echo '[]')"
    known="$(known_comments_json)"
    set_state --argjson current "$current" --argjson known "$known" \
        '.known_comments = (($known + $current) | unique | sort | .[-200:])'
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

# ----------------------------------------------------- prompts ----------------'
build_fix_prompt() {
    local issue="$1" branch="$2" title="$3" body="$4"
    cat <<EOF
You are an autonomous OpenCode session that implements a GitHub issue fix.

Repository worktree: $WORKTREE  (current branch is already $branch)
GitHub issue #$issue in $GITHUB_REPO.

Title: $title

Body:
$body

Implement a thorough fix for this issue in the worktree only. Verify your
changes build/pass where applicable and keep the change scoped to the issue.

When finished, also write the draft PR's description. Read the PR template at
$PR_TEMPLATE and fill in every section based on the change you just made
(Description, Type of change, Checklist, How this has been tested, Additional
context) so a reviewer has what they need. Save the completed body to this path:
$PR_BODY_FILE
That file is outside the git worktree (it won't be committed), so just write it
with a shell heredoc or the editor — do not git add it.

Then run these steps in order:
1. git status --short   (confirm only intended files changed)
2. git add -A
3. git commit -m "Fix #$issue: $title"
4. git push -u origin $branch

A draft pull request for branch $branch (with the body you wrote) will be opened
automatically. Do not create the PR yourself. Do not ask for confirmation.
EOF
}

build_comments_prompt() {
    local issue="$1" branch="$2" pr="$3" payload="$4"
    cat <<EOF
You are an autonomous OpenCode session that addresses reviewer feedback on a
draft pull request.

Repository worktree: $WORKTREE  (current branch is $branch)
GitHub draft PR #$pr fixing issue #$issue in $GITHUB_REPO.

The following NEW comments were left on the PR (id, author, and text):

$payload

Address each comment: make the required code changes in the worktree. Keep the
change scoped and coherent across all comments.

When finished, run these steps in order:
1. git status --short   (confirm only intended files changed)
2. git add -A
3. git commit -m "Address review comments on #$pr (issue #$issue)"
4. git push origin $branch
5. Post a short summary of what changed to the PR so the reviewer sees it was
   addressed. The comment body MUST end with this exact marker line (it lets
   the loop recognize bot-generated comments and never re-process them):
   <!-- issue fixer comment -->
   gh pr comment "$pr" --repo "$GITHUB_REPO" --body "<concise summary of changes>

<!-- issue fixer comment -->"

Do not create a new PR. Do not ask for confirmation.
EOF
}

build_conflict_prompt() {
    local issue="$1" branch="$2" pr="$3"
    cat <<EOF
You are an autonomous OpenCode session that resolves a merge conflict on a pull request.

Repository worktree: $WORKTREE  (current branch is $branch)
GitHub PR #$pr fixing issue #$issue in $GITHUB_REPO.

A merge of the base branch (origin/main) into $branch has stopped on conflicts. The
worktree currently contains conflict markers (<<<<<<< / ======= / >>>>>>>). The fix
branch implements a solution for issue #$issue; the base branch has since moved on.
Reconcile the two so the fix is preserved and correct.

Resolve every conflict in the worktree, keeping the intended fix for issue #$issue
intact while incorporating the relevant changes from origin/main. Do not drop either
side thoughtlessly. Ensure the result still builds/passes where applicable, and keep
the change scoped.

When finished, run these steps in order to complete the merge and push:
1. git status --short   (confirm only intended files remain modified once conflicts resolved)
2. git add -A
3. git commit -m "Merge main into $branch (resolve conflicts for PR #$pr)"
4. git push origin $branch
5. Post a short summary of the conflict resolution to the PR so the reviewer sees what
   changed and how conflicts were resolved. The comment body MUST end with this exact
   marker line (it lets the loop recognize bot-generated comments and never re-process them):
   <!-- issue fixer comment -->
   gh pr comment "$pr" --repo "$GITHUB_REPO" --body "<concise summary>

<!-- issue fixer comment -->"

Do not create a new PR. Do not ask for confirmation.
EOF
}

# ------------------------------------------------------- actions -------'
start_issue() {
    local issue="$1" branch title body
    branch="$(branch_for "$issue")"
    title="$(issue_title "$issue")"
    body="$(issue_body "$issue")"

    log "Starting issue #$issue ($title) on branch $branch"
    set_state --arg i "$issue" --arg b "$branch" \
        '.current_issue = ($i | tonumber) | .branch = $b | .pr = null'
    ensure_worktree "$branch"

    if ! remote_branch_exists "$branch"; then
        run_opencode "fix issue #$issue" "$(build_fix_prompt "$issue" "$branch" "$title" "$body")" || return 1
    fi

    # (Re)open the draft PR if we don't yet have one.
    if [[ -z "$(current_pr)" ]]; then
        local pr
        # Use the PR body the fix session filled out from the template if it
        # produced one; otherwise fall back to a small default body.
        local pr_body="Draft PR to fix issue #$issue. More context: $GITHUB_REPO/issues/$issue

Closes #$issue once merged."
        if [[ -f "$PR_BODY_FILE" && -s "$PR_BODY_FILE" ]]; then
            pr_body="$(cat "$PR_BODY_FILE")

---

Closes #$issue once merged."
            rm -f "$PR_BODY_FILE"
        fi

        # gh prints the new PR's URL on success; parse the number from it.
        # (Some gh versions don't support `--json` on `pr create`, so parse
        # the URL instead of relying on `--json number`.)
        pr="$(gh pr create --repo "$GITHUB_REPO" --draft \
            --base main --head "$branch" \
            --title "Fix #$issue: $title" \
            --body "$pr_body" 2>/dev/null | sed -n 's#.*/pull/\([0-9][0-9]*\).*#\1#p' | head -n 1)" || true
        if [[ -n "$pr" ]]; then
            set_state --arg pr "$pr" '.pr = ($pr | tonumber)'
            log "Opened draft PR #$pr for issue #$issue"
        else
            log "Failed to open draft PR for issue #$issue"
            return 1
        fi
    fi
}

check_comments() {
    local issue pr branch pr_state
    issue="$(current_issue)"
    pr="$(current_pr)"
    branch="$(current_branch)"
    [[ -n "$pr" ]] || return 0

    pr_state="$(pr_state "$pr")"
    if [[ "$pr_state" == "CLOSED" || "$pr_state" == "MERGED" ]]; then
        # The issue is still open but the PR is no longer open; cannot work on it.
        log "PR #$pr is $pr_state but issue #$issue is still open; going idle"
        notify "PR #$pr is $pr_state but issue #$issue is still open"
        return 0
    fi

    ensure_worktree "$branch"

    # If the PR has drifted from the base branch and now conflicts, resolve those
    # conflicts before processing any new review comments so the branch stays clean.
    if pr_has_merge_conflicts "$pr"; then
        if resolve_merge_conflicts "$pr" "$issue" "$branch"; then
            log "Resolved merge conflicts on PR #$pr (issue #$issue)"
        else
            log "Failed to resolve merge conflicts on PR #$pr; will retry next run"
            return 0
        fi
    fi

    # Build a lookup of comment id -> "author<tab>body" from the list endpoints.
    local -A details
    while IFS=$'\t' read -r cid cauthor cbody; do
        [[ -z "$cid" ]] && continue
        details["$cid"]="$cauthor"$'\t'"$cbody"
    done < <(pr_comment_details "$pr")

    # Classify comments: anything carrying the loop's marker tag is the loop's
    # own comment (summary notes, conflict resolutions, close notes) and is
    # skipped without any bookkeeping — the tag is the tracking. Untagged
    # comments are reviewer feedback; address them once and record their ids so
    # they aren't re-read on later runs.
    local new_ids=() id d body
    while IFS= read -r id; do
        [[ -z "$id" ]] && continue
        d="${details[$id]:-}"
        body="${d#*$'\t'}"
        [[ "$body" == *"$ISSUE_FIXER_TAG"* ]] && continue
        already_known "$id" && continue
        new_ids+=("$id")
    done < <(pr_comment_ids "$pr")

    if (( ${#new_ids[@]} == 0 )); then
        log "No new comments on PR #$pr (issue #$issue)"
        mark_ready_if_clean "$pr" "$issue"
        return 0
    fi

    log "Found ${#new_ids[@]} new comment(s) on PR #$pr (issue #$issue); addressing"

    local payload_text="" d
    for id in "${new_ids[@]}"; do
        d="${details[$id]:-}"
        if [[ -n "$d" ]]; then
            payload_text+="- id=$id author=${d%%$'\t'*} text: ${d#*$'\t'}"$'\n'
        else
            payload_text+="- id=$id (comment details not found)"$'\n'
        fi
    done

    if run_opencode "address PR #$pr comments (issue #$issue)" \
        "$(build_comments_prompt "$issue" "$branch" "$pr" "$payload_text")"; then
        # Record the addressed reviewer comments as handled. The loop's own
        # (tagged) summary comment is not recorded; the tag identifies it.
        record_known_ids "${new_ids[@]}"
        log "Addressed ${#new_ids[@]} comment(s) on PR #$pr"
        mark_ready_if_clean "$pr" "$issue"
    else
        log "Failed to address comments; will retry next run without marking them known"
    fi
}

finalize_issue() {
    local issue pr branch
    issue="$(current_issue)"
    pr="$(current_pr)"
    branch="$(current_branch)"

    log "Issue #$issue is closed; finalizing PR #${pr:-none}"
    if [[ -n "$pr" ]]; then
        local st
        st="$(pr_state "$pr")"
        if [[ "$st" == "OPEN" ]]; then
            gh pr close "$pr" --repo "$GITHUB_REPO" \
                --comment "Issue #$issue is closed; closing the draft PR.
$ISSUE_FIXER_TAG" >/dev/null 2>&1 || true
            log "Closed PR #$pr"
        else
            log "PR #$pr already $st; nothing to close"
        fi
    fi
    if [[ -n "$branch" ]]; then
        (cd "$ROOT_DIR" && git push -q origin --delete "$branch" >/dev/null 2>&1) || true
        remove_worktree "$branch"
    fi
    record_done "$issue"
    set_state '.current_issue = null | .branch = null | .pr = null | .known_comments = [] | .ready_clean_since = null'
    log "Marked issue #$issue done"
}

# --------------------------------------------------------------- main -------'
init_state
log "Running (repo=$GITHUB_REPO)"

issue="$(current_issue)"

# No issue in progress -> start the next open one.
if [[ -z "$issue" ]]; then
    if next="$(pick_next_issue)"; then
        start_issue "$next" || log "Failed to start issue #$next"
    else
        log "No open issues remaining; nothing to do"
    fi
    exit 0
fi

# Something is in progress. If the issue is already closed, finalize and move
# on regardless of whether a PR exists yet.
state="$(issue_state "$issue")"
if [[ "$state" == "closed" || "$state" == "CLOSED" ]]; then
    finalize_issue
    if next="$(pick_next_issue)"; then
        start_issue "$next" || log "Failed to start issue #$next"
    else
        log "No open issues remaining; nothing to do"
    fi
    exit 0
fi

# Issue is still open.
case "$state" in
    ""|open|OPEN)
        if [[ -z "$(current_pr)" ]]; then
            # A previous run set the current issue but did not finish opening
            # the draft PR (e.g. the fix session failed/timed out); resume it.
            start_issue "$issue" || log "Failed to resume issue #$issue"
        else
            check_comments
        fi
        exit 0
        ;;
    *)
        log "Unexpected state '$state' for issue #$issue"
        exit 0
        ;;
esac