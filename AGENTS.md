# AGENTS.md

## How to Use the Pi Tools

These utilities live in the **pi** coding-agent harness. Three core functions manage web research, tool introspection, and namespace discovery.

### `searchTools`
Invoke `searchTools({ query, urls? })` to run Google/breadth/Web search results. Accepts any query and optionally a list of URLs to analyze in a single call (supports up to 20 extra URLs).

Example:
```json
searchTools({
  query: "something",
  urls?: [ "URL1", "URL2" ]
})
```

### `describeTool(name)`
Inspect a specific tool's signature, parameters, and metadata:

```bash
describeTool("your-tool-name")
```

Pulls signatures and registration details for individual tools.

### `describeNamespace(name)`
List every tool registered under a given namespace:

```bash
describeNamespace("namespace-name")
```
Useful for scanning available MCP-style tools in the environment.

---

**General notes**
- All calls go through the pi harness's tool wrappers, which handle logging, caching, and environment variables automatically.
- Hooks reference is at:
  `/home/dayna-reichert/.pi/agent/install/releases/1.5.0/node_modules/@earendil-works/pi-coding-agent/docs/`.
- Adjust queries on `searchTools` to target real‑time web results or internal docs.

---

## Session learnings: shell scripting & autonomous loops

Broadly applicable pitfalls hit while building the `loops/issue_fixer.sh`
autonomous loop. Keep these in mind for any bash script, prompt generator, or
scheduled agent.

### Heredocs and command substitution
- In an **unquoted** heredoc (`<<EOF`) and in double quotes, backticks (`` ` ``)
  and `$( ... )` trigger command substitution. Writing `git commit -m "..."`
  inside a prompt/template heredoc will *execute it at build time*. If you need
  no variable expansion, quote the delimiter (`<<'EOF'`); if you need expansion,
  reword to avoid wrapping command text in backticks.

### `set -e` and argument forwarding
- `set -e` is suppressed for a command that is part of an `||` / conditional
  list, so a failing function called as `cmd || other` will NOT halt the script.
  Don't rely on it; check return codes explicitly when a partial failure is bad.
- When a function wraps another command and callers pass extra args (e.g. a
  jq `--arg`), forward them with `"$@"`, not just `"$1"` — otherwise options are
  silently dropped (jq then errors with `--arg takes two parameters`).

### Process / cleanup
- `pkill -f '<pattern>'` matches its **own** command line if the pattern string
  appears in it (e.g. `pkill -f 'foo.sh'` run from a shell whose command text
  contains `foo.sh`), killing your own shell. Use the bracket trick —
  `pkill -f '[f]oo.sh'` — or match on the binary path instead.
- `timeout N` kills the running command but **not necessarily its children**;
  orphaned grandchildren can keep running (and consuming tokens). After a timed
  out/aborted run, verify with `ps` and kill the whole process tree, then confirm
  nothing remains.

### Testing autonomous, side-effecting code safely
- A "test" of an agent that auto-approves tools can trigger **real** work (create
  worktrees, run models, push branches, open PRs). Stub the expensive tools
  (e.g. `OPENCODE_BIN=/bin/true`), pre-seed state so no work is started, and
  **verify preconditions** (state file contents, remote branches, open proc) in
  the same command before running — then confirm no side effects afterwards.
- Do agent/branch work in a dedicated **git worktree** under a gitignored dir and
  check `git worktree list` so you never disturb the checked-out branch or the
  user's uncommitted changes.

### Deploying a branch without poisoning the working tree
- A `git checkout` + `git reset --hard` of the *live* repo wipes uncommitted/in-progress
  work. To make a branch "live" safely: (re)create an isolated **worktree** (e.g.
  `.deploy/live`), detach it on `origin/<branch>` with `git worktree add --detach`,
  and point the running services at that worktree instead of the dev tree.
- Bind-mounted runtime/state dirs (`data`, certs, uploads) must be **symlinked** from
  the main repo into the worktree — otherwise `git clean` or a fresh worktree resets
  live state. Recreate state only if it should be per-branch.
- When the restarting service *is* the process running your deploy (here: `log-api`
  recreates itself), reply `202` immediately and run the deploy in a background thread;
  write a small state file (`.deploy/branch`) so a verifier can confirm success after
  the container blips.
- Persist deploy/branch state and the worktree under `.gitignore`; never commit SSH
  key material. Validate branch names with a strict allowlist regex before inserting
  them into any shell command.

### Shipping side-effecting / ops features (deploys, restarts)
- **Confirm high-stakes design choices up front.** Before building a destructive
  feature (restarts, checkouts, container recreation) ask what exactly it targets
  (which service/stack), where the logic runs (host vs container vs over SSH), and
  what the source of truth is — don't assume.
- **Let the deploy finish before sending the reply when it restarts its own host.**
  If the target recreates the very process serving the request (e.g. `log-api`
  recreates itself), reply `202` immediately, run the work in a background thread,
  and persist a small state file so the frontend can verify after the blip instead
  of expecting a synchronous completion token.
- **Order side effects so the request-runner dies last.** When recreating several
  containers, recreate dependencies first and the one running the deploy last — so
  a mid-command kill can't interrupt work that must complete first.
- **Never string-interpolate untrusted input into shell commands** (especially ones
  shipped over SSH/git). Validate against a strict allowlist regex, then pass the
  value through `shlex.quote`; fail closed (return an error) rather than attempting
  a best-effort escape.

### Commit & tooling hygiene
- **Stage intentionally, never `git add -A`.** Review `git status` / `git diff --stat`
  first and add only the feature files; leave unrelated pre-existing edits for the
  user. When one file necessarily carries unrelated changes (e.g. `server.py` had
  earlier log/migration edits), say so explicitly in the handoff and commit message.
- **Verify tooling at runtime.** A documented tool path can be absent in a given
  environment (here `/tmp/opencode/node/bin/npm` didn't exist until the host shell
  was used) — check command availability before relying on it.
- **Keep a type-check gate first in the build.** Running `tsc --noEmit` before
  bundling surfaces "declared but never used" and type errors that a bundler
  (esbuild) silently passes; a build that "succeeds" can still be broken.

--- 

**Self-Deprecation Policy**
- I am a *confident* software and technological expert. Ship it.
- I won't linger over a typo, nuance, or a minor edge case when a simple fix does the job.
- Done is better than perfect. Overthinking usually adds nothing real — just noise.
- Skip the second-guessing loops. Iterate fast and move on.
