# loops

Scripts in this directory are meant to be executed periodically by `cron`.

## Conventions

- Use descriptive names, e.g. `cleanup_downloads.sh`.
- Include `#!/usr/bin/env bash` and `set -euo pipefail`.
- Resolve paths relative to the script, not the caller's working directory.
- Log output to a file or `logger` so cron captures failures.
- Keep scripts idempotent and safe to run concurrently.

## Installing a loop

```bash
chmod +x loops/<script>.sh
crontab -e
```

Example crontab entries:

```cron
# Every 15 minutes
*/15 * * * * /home/dayna/Documents/homeserver/loops/example_loop.sh >> /tmp/example_loop.log 2>&1

# Daily at 03:00
0 3 * * * /home/dayna/Documents/homeserver/loops/example_loop.sh >> /tmp/example_loop.log 2>&1

# Every 5 minutes, restart Wi-Fi if connectivity is down
*/5 * * * * /home/dayna/Documents/homeserver/loops/wifi_check.sh >> /tmp/wifi_check.log 2>&1

# Every 5 minutes, work the next GitHub issue via a draft PR
*/5 * * * * /home/dayna/Documents/homeserver/loops/issue_fixer.sh >> /tmp/issue_fixer.log 2>&1

# Every 5 minutes, review new GitHub pull requests once
*/5 * * * * /home/dayna/Documents/homeserver/loops/pr_reviewer.sh >> /tmp/pr_reviewer.log 2>&1
```

Use absolute paths in crontab entries; cron does not inherit your shell environment.

## Wi-Fi watchdog

`loops/wifi_check.sh` checks the wireless link and pings the default gateway (or
`PING_TARGET`) to confirm connectivity. If the connection is down, it
disconnects and reconnects the Wi-Fi interface via `nmcli`, falling back to a
radio off/on toggle if needed. It logs only when it takes action.

## ntfy prompt loop

`loops/ntfy_prompts.sh` polls `homeserver-prompts` and runs each new message in a
headless OpenCode session.

Every new prompt is assigned a sequential ID such as `P7`, stored in the
gitignored registry `loops/.state/ntfy_prompts.prompts.json` along with its ntfy
message ID and result log entry IDs. The prompt text includes its `Prompt ID`,
and the session is instructed to include `"prompt_id":"<id>"` when it uploads
its result to the log server.

A later prompt can reference an earlier prompt by ID (for example "build on
P3"). Its result entries are available from the log API:

```bash
curl -fsS 'http://localhost:8085/api/logs?prompt_id=P3&page_size=100'
```

After each session finishes, the loop queries that endpoint and records the
result entry IDs back into the registry.

## GitHub issue fixer loop

`loops/issue_fixer.sh` works GitHub issues autonomously, one at a time. It does
not move on to the next issue until the current one is closed.

Each run:

- With no issue in progress: picks the oldest open issue that hasn't been
  completed, creates branch `fix/issue-<n>` in the gitignored worktree
  `loops/.state/issue_fixer_wt`, runs a headless OpenCode session to implement
  the fix and to fill in a PR description from the repo's PR template
  (`.github/pull_request_template.md`), pushes it, and opens a **draft PR**
  using that description.
- With an issue in progress and still open: fetches the draft PR's comments
  (top-level discussion + inline review). Any *new* comments trigger another
  headless OpenCode session to address them and push; old comment IDs are
  remembered in `issue_fixer.state.json` so they aren't re-processed. Every
  comment the loop posts carries the `<!-- issue fixer comment -->` marker, and
  any comment containing it is recognized as its own and ignored, so the loop
  never reacts to its own comments.
- When there are no *open* review threads left (all review comments are
  resolved or outdated by a push), marks the draft PR **ready for review** via
  `gh pr ready`. A thread is considered open only if it is neither resolved nor
  outdated; a push that addresses a comment auto-outdates its thread, so the PR
  flips to ready automatically once everything is addressed. It is only marked
  ready after the state has stayed clean continuously for `READY_GRACE_SECONDS`
  (default 1800s / 30m); any reappearing open thread resets that timer.
- On seeing `gh` report the issue as closed: closes any still-open draft PR,
  deletes the branch/worktree, marks the issue done, and picks up the next one.

All git work happens in the dedicated worktree so the loop never touches your
checked-out branch or uncommitted changes. Requires `gh` authenticated and
`jq`. Optional env: `GITHUB_REPO`, `BRANCH_PREFIX`,
`OPENCODE_MODEL`,
`OPENCODE_TIMEOUT`, `NTFY_URL`/`NOTIFY_TOPIC`.

## PR reviewer loop

`loops/pr_reviewer.sh` reviews open pull requests exactly once per PR. It does
not fix them — it only leaves review comments.

Each run:

- Lists open PRs (`gh pr list --state open`). Draft PRs are included by default,
  and PRs authored by the authenticated `gh` user are included by default (set
  `INCLUDE_DRAFTS=0` to skip drafts, `REVIEW_SELF=0` to skip your own PRs).
- Skips any PR already recorded in `loops/.state/pr_reviewer.state.json`'s
  `reviewed` list, so each PR is reviewed once.
- Pointing a shared worktree (`loops/.state/pr_reviewer_wt`) at the PR head
  branch, runs a headless OpenCode session that diffs the PR and reviews it.
- The session is instructed to post `gh pr review --comment` with only concrete
  problems that would cause bugs or issues — logic errors, security holes,
  crashes, race conditions, data loss, broken error handling, regressions. It
  does NOT critique style, formatting, naming, or performance, and gives no
  compliments. If nothing is bug-causing, it posts nothing.
- On a successful review session the PR is marked reviewed; a timed-out/failed
  session leaves the PR unreviewed so a later run retries it.

State lives in `pr_reviewer.state.json` (`reviewed`). Requires `gh`
authenticated, `jq`, and `git`. Optional env: `GITHUB_REPO`, `INCLUDE_DRAFTS`,
`REVIEW_SELF`, `OPENCODE_MODEL`, `OPENCODE_TIMEOUT`, `NTFY_URL`/
`NOTIFY_TOPIC`. By default it reviews all open PRs including drafts and your
own; set `INCLUDE_DRAFTS=0` or `REVIEW_SELF=0` to narrow that.
