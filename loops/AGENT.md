# AGENT.md — Loops

This directory contains small Bash scripts meant to be run periodically by
`cron` on the homeserver (Raspberry Pi, Raspberry Pi OS, `wlan0` Wi-Fi). Each
script is self-contained and uses a lock file so overlapping cron runs are safe.

Last updated: 2026-12-28

## Directory Layout

```text
loops/
├── README.md             # User-facing conventions and crontab examples
├── .env                  # Local config/credentials (gitignored)
├── .env.example          # Template for .env
├── example_loop.sh       # Starter template; not installed in cron
├── issue_fixer.sh        # Autonomously fixes GitHub issues via draft PRs
├── pr_reviewer.sh        # Reviews each open GitHub PR exactly once
├── ntfy_prompts.sh       # Polls ntfy and runs headless OpenCode sessions
├── wifi_check.sh         # Restarts Wi-Fi when connectivity is down
├── .state/               # Runtime state and lock files (gitignored)
│   ├── ntfy_prompts.state         # Last seen timestamp + message IDs
│   ├── ntfy_prompts.prompts.json  # Prompt ID registry (P1, P2, ...)
│   ├── ntfy_prompts.lock
│   ├── issue_fixer.state.json     # Issue-fixer state machine (gitignored)
│   ├── issue_fixer.lock
│   ├── issue_fixer_wt/            # Dedicated git worktree (gitignored)
│   ├── pr_reviewer.state.json     # Reviewed PR numbers (gitignored)
│   ├── pr_reviewer.lock
│   ├── pr_reviewer_wt/            # Dedicated review worktree (gitignored)
│   └── wifi_check.lock
└── AGENT.md              # This file
```

## Conventions

- `#!/usr/bin/env bash` with `set -euo pipefail`.
- Resolve paths from `SCRIPT_DIR` / `ROOT_DIR`, never the caller's cwd.
- Source `loops/.env` if present (both existing scripts do this).
- Take a `flock` lock under `.state/` before doing work; exit 0 if already locked.
- Cron entries use absolute paths and redirect output to `/tmp/<script>.log`.
- Scripts should be idempotent and quiet when there is nothing to do.

## Current Crontab

```cron
* * * * * /home/dayna/Documents/homeserver/loops/ntfy_prompts.sh >> /tmp/ntfy_prompts.log 2>&1
*/5 * * * * /home/dayna/Documents/homeserver/loops/wifi_check.sh >> /tmp/wifi_check.log 2>&1
*/5 * * * * /home/dayna/Documents/homeserver/loops/issue_fixer.sh >> /tmp/issue_fixer.log 2>&1
# pr_reviewer.sh is documented in loops/README.md but not installed in cron yet
```

Check with `crontab -l`. When adding or editing a loop, update the crontab entry
only if the user asked for it to be installed; otherwise document the line in
`loops/README.md`.

## Scripts

### `wifi_check.sh`

- Auto-detects the Wi-Fi interface with
  `nmcli -t -f DEVICE,TYPE device status` (`wlan0` on this host), or uses
  `WIFI_IFACE`.
- Connectivity check: `nmcli` device state must contain `(connected)`, then
  `ping` succeeds against `PING_TARGET` (default: default gateway for the
  interface, falling back to `1.1.1.1`).
- On failure: `nmcli device disconnect` + `connect`, with a fallback to
  `nmcli radio wifi off/on`; then verifies after `VERIFY_DELAY`.
- `nmcli` network changes require root here (the `dayna` user is not authorized
  for `network-control`), so the script uses `sudo -n nmcli`; passwordless sudo
  is configured.
- Silent in cron output when healthy; logs on failure/restart.
- Optional env: `WIFI_IFACE`, `PING_TARGET`, `PING_COUNT` (3),
  `RECONNECT_DELAY` (2), `VERIFY_DELAY` (5).
- Testing restarts actually drops Wi-Fi briefly (~14s), which will interrupt
  remote access. Run `loops/wifi_check.sh` while connected to verify it no-ops;
  to test the restart path, disconnect `wlan0` manually and run the script
  locally. Previous test: disconnected -> restored -> ping 0% loss.

### `ntfy_prompts.sh`

- Runs every minute from cron. Polls the ntfy topic (`NTFY_TOPIC`, default
  `homeserver-prompts`) for new messages since the last seen timestamp.
- Assigns each message a sequential prompt ID (`P1`, `P2`, ...), records it in
  `ntfy_prompts.prompts.json` before execution, and marks the ntfy message ID
  seen in `ntfy_prompts.state` so a crash does not resubmit it.
- Builds a prompt instructing a headless OpenCode session to work in the repo
  root, upload a Markdown result entry to the log API
  (`LOG_API_URL`, default `http://localhost:8085`) with `prompt_id`, and send a
  short summary to `NOTIFY_TOPIC` (`homeserver-notifications`).
- After the session exits, queries
  `/api/logs?prompt_id=<ID>&page_size=100` and records returned entry IDs in
  the registry's `result_ids`.
- Longer prompts can reference earlier IDs; results are retrievable with the
  same API query.
- State is updated atomically via temp files; keep `ntfy_prompts.prompts.json`
  valid JSON if editing/debugging.
- Optional env: `NTFY_URL`, `NTFY_TOPIC`, `NOTIFY_TOPIC`, `NTFY_TOKEN` or
  `NTFY_USER`/`NTFY_PASS`, `LOG_API_URL`, `LOG_WRITE_TOKEN`
  (optional `X-Api-Key` for log API writes), `OPENCODE_BIN`,
  `OPENCODE_MODEL`,
  `OPENCODE_TIMEOUT` (1800), `FIRST_RUN_SINCE`, `PROMPT_ID_PREFIX` (P).
- `.env` currently holds ntfy basic-auth credentials; do not print or commit
  them.

### `issue_fixer.sh`

- Runs every 5 minutes. Works on one GitHub issue at a time and does NOT start
  the next issue until the current one is closed.
- Picks the oldest open issue (not already in `.done`), creates a dedicated
  branch + worktree, runs a headless OpenCode session to implement the fix,
  pushes it, and opens a DRAFT PR.
- On later runs, polls the draft PR's top-level and inline-review comments. New
  comments => another headless OpenCode session addresses them and pushes;
  `known_comments` in the state file prevents re-processing old ones. Every
  comment the loop posts carries the `<!-- issue fixer comment -->` marker, and
  any comment containing it is recognized as its own and ignored (the marker,
  not the state file, is how it avoids responding to itself).
- When `gh` shows the issue closed, it closes any still-open draft PR, deletes
  the branch/worktree, records the issue as done, and picks up the next issue.
- Does all git work in the gitignored worktree `loops/.state/issue_fixer_wt` so
  it never disturbs the checked-out branch or the user's uncommitted changes.
- State machine lives in `issue_fixer.state.json`: `current_issue`, `branch`,
  `pr`, `known_comments`, `done`.
- Optional env: `GITHUB_REPO`, `BRANCH_PREFIX` (fix/issue-),
  `OPENCODE_BIN`,
  `OPENCODE_MODEL`, `OPENCODE_TIMEOUT` (1800), `NTFY_URL`/`NOTIFY_TOPIC`
  (notifications on failures and stalls).
- Uses the same `flock` lock + `.env` sourcing conventions as the other loops;
  `bash -n loops/issue_fixer.sh` and the `jq` state ops are the local checks.
- Requires `gh` authenticated (see `gh auth status`) and `jq`. A long fix session
  inside the 5-minute tick means a later tick simply exits via the lock, like
  the ntfy loop's long sessions.

### `pr_reviewer.sh`

- Runs every 5 minutes (documented in `loops/README.md`, not yet in cron).
- Lists open PRs with `gh pr list --state open`; reviews all of them including
  drafts and the current `gh` user's own PRs by default. Set `INCLUDE_DRAFTS=0`
  to skip drafts or `REVIEW_SELF=0` to skip your own PRs.
- Each PR is reviewed exactly once: reviewed PR numbers are kept in
  `pr_reviewer.state.json` (`reviewed`), and a PR seen there is never re-reviewed.
- For each new PR, points the shared worktree `loops/.state/pr_reviewer_wt` at
  the PR head branch and runs a headless OpenCode session that diffs the PR and
  reviews it in place (no file changes, no commits).
- The session posts `gh pr review --comment` with ONLY concrete bug-causing
  issues (logic errors, security holes, crashes, races, data loss, broken error
  handling, regressions). Style/formatting/performance nits and compliments are
  explicitly forbidden; it posts nothing when nothing is bug-causing.
- A timed-out/failed session leaves the PR unreviewed so a later run retries it;
  on success the PR is marked reviewed. Uses the `flock` lock + `.env` sourcing
  conventions. Requires `gh` authenticated and `jq`.

## Local Checks

```bash
bash -n loops/wifi_check.sh
bash -n loops/ntfy_prompts.sh
bash -n loops/issue_fixer.sh
bash -n loops/pr_reviewer.sh
shellcheck loops/*.sh            # if installed
jq . loops/.state/ntfy_prompts.prompts.json
crontab -l
```

## Gotchas

- `loops/.env` and `loops/.state/` are gitignored; never commit credentials or
  runtime state.
- Cron does not inherit the interactive shell environment; scripts load `.env`
  themselves.
- `wifi_check.sh` can briefly take down the network; do not run it casually in a
  way that could strand a remote session without a recovery path.
- `ntfy_prompts.sh` launches long-running (`OPENCODE_TIMEOUT`, 30 min default)
  sessions inside the cron invocation; the per-minute lock causes later ticks
  to exit while a session is still running.
