# AGENT.md — Homelab Nginx / Log Stack

This directory contains the Nginx Proxy Manager (NPM) data/compose stack, the homelab dashboard and log web pages, a deploy page (git-branch → isolated worktree → stack recreate), and the small Python log API backed by Elasticsearch.

Last updated: 2026-12-28

## Directory Layout

```text
nginx/
├── docker-compose.yml       # NPM `app` service + `log-api` service
├── data/                    # NPM runtime data, sqlite DB, nginx logs/config (mounted at /data)
├── letsencrypt/             # NPM TLS certificates/accounts (mounted at /etc/letsencrypt)
├── log-api/
│   ├── server.py            # Python stdlib HTTP server + Elasticsearch client + static log page server
│   ├── deploy.sh            # Host deploy: branch -> isolated worktree (.deploy/live) -> recreate stack
│   ├── md.py                # Markdown -> sanitized HTML renderer used by server.py
│   ├── logs.json            # Legacy JSON log data; only read once during first-run migration
│   ├── categories.json      # Legacy category data; only read once during first-run migration
│   ├── log.html             # Legacy/empty local placeholder (container serves web/dist/log.html)
│   └── __pycache__/
└── web/
    ├── index.html           # Dashboard source entry
    ├── log.html             # Log page source entry (search, filters, pagination, view-only)
    ├── deploy.html          # Deploy page source entry (git branch checkout + stack restart)
    ├── src/
    │   ├── pages/index.ts   # Dashboard page logic
    │   ├── pages/log.ts     # Log page fetch/render/filter/search logic
    │   ├── pages/deploy.ts  # Deploy page fetch/render/trigger logic
    │   ├── styles/index.css
    │   ├── styles/log.css
    │   ├── styles/deploy.css
    │   └── lib/types.ts
    ├── dist/                # Built single-file pages mounted into containers
    │   ├── index.html
    │   ├── log.html
    │   └── deploy.html
    ├── package.json         # npm/vite/TypeScript build scripts (index, log, deploy)
    ├── vite.config.ts       # Builds one page per --mode (index | log | deploy) as single-file output
    └── node_modules/
```

Sibling directory `../elasticsearch/` contains the Elasticsearch compose file and its persistent `data/` directory. It is currently untracked in git.

## Running Services (Docker)

`docker-compose.yml` defines:

- **`nginx-app-1`** (`app`): `jc21/nginx-proxy-manager:2.16.0`
  - Ports: `80`, `443`, `81`
  - Mounts `./data`, `./letsencrypt`, `./web/dist/index.html`, `./web/dist/log.html`, `./web/dist/deploy.html`
  - On `default` and internal `log-api` networks (`log-api` IP `172.30.0.2`, the only trusted proxy peer)
- **`nginx-log-api-1`** (`log-api`): `python:3.12-alpine`, runs `python3 /app/server.py`
  - Port: `8085`
  - Mounts `./log-api:/app` and `./web/dist/log.html:/app/log.html`
  - `extra_hosts`: `host.docker.internal:host-gateway` (used by deploy over SSH to reach the host)
  - Command installs `openssh-client` at start (required for the deploy SSH flow)
  - Environment:
    - `TRUSTED_PROXY_IPS` (compose default `172.30.0.2/32`; unset inside `server.py` is fail-closed): only these peers may set client-IP forwarding headers
    - `ELASTICSEARCH_URL=http://elasticsearch:9200`
    - `ELASTICSEARCH_LOGS_INDEX=homelab-logs`
    - `ELASTICSEARCH_META_INDEX=homelab-log-meta`
    - `LOG_WRITE_TOKEN` (optional, default unset): when set, all write verbs (`POST`/`DELETE`, including log creation, uploads, deletes, preview, and deploy) require a matching `X-Api-Key` header in addition to the local-network check. When unset or empty, no API key is required.
    - Deploy overrides (also have sane defaults in `server.py`): `DEPLOY_SSH_KEY=/app/deploy_key`, `DEPLOY_KNOWN_HOSTS=/app/known_hosts`, `DEPLOY_SSH_USER=dayna`, `DEPLOY_HOST=host.docker.internal`, `DEPLOY_REPO_DIR=/home/dayna/Documents/homeserver`
  - On internal `log-api` (dedicated bridge shared with `app`, so NPM is the only reachable trusted proxy peer) and external `proxy-net` (to reach Elasticsearch) networks
- **`elasticsearch`** (from `../elasticsearch/docker-compose.yml`): `docker.elastic.co/elasticsearch/elasticsearch:8.17.0`
  - Single-node, security disabled, port `9200`, on external `proxy-net`
  - Health endpoint reports healthy; has ~1 GB JVM heap

Common commands from this directory:

```bash
docker compose ps
docker compose logs --tail=50 log-api
docker compose restart log-api
docker compose restart app
```

Because `server.py`, `md.py`, and `web/dist/log.html` are bind-mounted, editing files on the host affects the container immediately, but Python changes require restarting `log-api` (`docker compose restart log-api`) to reload. Static `dist/log.html` is read from disk per request, so no restart is needed after rebuilding the frontend.

## Web Pages

Source is TypeScript + Vite and outputs **single-file HTML** pages into `web/dist/`:

- `index.html` — Dashboard linking homelab services.
- `log.html` — Log viewer:
  - Lists log entries from `/api/logs` with pagination (`page`, `page_size`).
  - Sort controls for field (`sort`: date, category/badge, or author) and order (`order`: ascending or descending), persisted in the URL.
  - Category include/exclude filter pills (`include`, `exclude`).
  - Date range filters (`from`, `to`, inclusive `YYYY-MM-DD`).
  - Text search input (`q`, debounced 300 ms) across title, message, author, badge, timestamp.
  - Download filtered results as CSV.
  - Delete entry action; copies Markdown to clipboard.
  - Polls `/api/version` every 3 seconds and refreshes when the version token changes.
- `deploy.html` — Deploy page:
  - Loads `GET /api/branches` and lists every branch on the `origin` remote.
  - Shows the currently deployed branch + head SHA; marks the live branch card.
  - A "Deploy" button per branch confirms, `POST`s to `/api/deploy`, shows a progress banner, then polls `/api/branches` (tolerating the brief API blip caused by the stack restarting) until the live branch matches.
  - "Refresh branches" re-fetches. Disabled while a deploy is in flight.

Build (TypeScript typecheck + Vite builds all three pages):

```bash
cd web
npm run build
```

**Tooling note:** `npm` is usually on `PATH` on the host, but agents in a sandbox may not have it. The directory `/tmp/opencode/node/bin` is a possible Node distribution but is **not** always present. Prefer a PATH-prefixed build when available:

```bash
npm run build
# or if npm isn't on PATH:
PATH=/tmp/opencode/node/bin:$PATH npm run build
```

The build writes `web/dist/index.html`, `web/dist/log.html` and `web/dist/deploy.html`; commit/keep the built output in sync after frontend changes.

## Log API (`log-api/server.py`)

Pure Python 3 stdlib server (`ThreadingHTTPServer`) exposing port `8085`. Access is restricted to private/loopback/link-local client and forwarded IPs, and forwarded headers are only honored when the immediate peer is in `TRUSTED_PROXY_IPS`. When `LOG_WRITE_TOKEN` is set, write requests (`POST`/`DELETE`) also require a matching `X-Api-Key` header (constant-time comparison); reads remain unauthenticated beyond the local-network check. Uses a process-wide `threading.Lock` around storage operations. Elasticsearch HTTP calls go through `ElasticsearchTransport`; `set_es_transport()` swaps in a fake transport for tests (pass `None` to restore live urllib HTTP).

### Storage / Elasticsearch

Elasticsearch is the primary store; JSON files are legacy migration input only.

- `homelab-logs` index fields: `id` (keyword), `timestamp` (keyword ISO-8601 UTC `YYYY-MM-DDTHH:MM:SS+00:00`), `badge` (keyword), `author` (keyword), `title` (text + keyword subfield), `message` (text), `prompt_id` (keyword, optional; links an `opencode-loop` result to its ntfy prompt ID), `created` (date ISO-8601 UTC).
- `homelab-log-meta` stores document `_doc/categories` with `categories` and `seeded`.
- On startup, indices are created if missing. If metadata doc does not exist, `_initialize_storage()` migrates `logs.json` / `categories.json` (or `INITIAL_ENTRIES`) via bulk index and writes metadata.
- Entry limit is `MAX_ENTRIES = 10000`; new inserts prune oldest entries beyond the cap.
- Indexing/deletes use `?refresh=true` so subsequent searches see changes immediately.
- Pagination/filtering/search run in Elasticsearch:
  - Category filters: case-insensitive `term` clauses on `badge`.
  - Date filters: `range` on `timestamp`, `gte` start and `lt` next day after `to`.
  - Text search: `multi_match` over `title^2`, `message`, `author`, `badge`, `timestamp` (`cross_fields`, `AND`).
  - Direct `from`/`size` pagination is capped at `MAX_FROM_RESULTS` (env `LOG_MAX_FROM_RESULTS`, default 1000). Deeper pages use keyset `search_after` pagination with a deterministic sort (`created`/`id` by default, or the requested `sort`/`order`, with missing values last); page anchors are cached per read generation, query, and sort spec so sequential paging does one `search_after` query per page.
  - `track_total_hits` and out-of-range page clamping to the last valid page are preserved.
  - `total_all` comes from a `global` agg with `value_count` on `id`.
  - Categories refresh from a `terms` aggregation on `badge`.

### HTTP Endpoints

- `GET /api/logs?page=&page_size=&include=&exclude=&from=&to=&q=&prompt_id=&sort=&order=`
  - Returns `{entries, categories, version, pagination, filters}`.
  - `page_size` 1..100 (default 10); invalid dates/page/sort/order params return 400.
  - `prompt_id` filters to entries linked to a prompt ID such as `P3`; `q=P3` also text-matches the field.
  - `sort` is one of `created` (default), `badge`, `author`; `order` is `asc` or `desc` (default `desc`). Sorting uses deterministic `id`/`created` tie-breakers and is included in the pagination anchor cache key.
  - Each entry includes `message_html` rendered from Markdown.
- `POST /api/logs` JSON `{title, message, badge|category, author, prompt_id?}`
  - Creates entry, returns 201 with default paginated payload plus created `entry`.
- `DELETE /api/logs/<id>`
  - Deletes entry, returns updated default paginated payload.
- `POST /api/preview` JSON `{message}`
  - Returns rendered Markdown `{html}`.
- `POST /api/upload`
  - Accepts JSON (`{content|markdown|message, filename|name, author, title}`) or raw Markdown body (filename via `?filename=`, `X-Filename`, or JSON fields). Saves `.md` and rendered `.html` to `UPLOAD_DIR` (default `/app/uploads`), creates an `Upload` log entry. Rejects `multipart/form-data` with `415`.
- `GET /api/version`
  - Lightweight token `"<count>:<latest_created_epoch>"` derived from ES aggregation.
- `GET /api/categories`
  - Returns `{categories}` including badges observed in the logs index.
- `GET /health`
  - Returns `200 {"status":"ok","elasticsearch":"ok"}` only when Elasticsearch responds to a cheap root request, otherwise `503 {"status":"unavailable","elasticsearch":"unreachable"}`.
- `GET /api/branches`
  - Runs `git fetch origin --prune` on the host over SSH, then returns `{configured, branches, current_branch, current_sha}`. `current_branch`/`current_sha` are read from the deploy worktree's state (`.deploy/branch`, `.deploy/sha`) — i.e. what's actually live — not the development tree's current branch. Returns `configured:false` when no SSH key is present (and `503`-style guidance via the UI instead of failing hard).
- `POST /api/deploy` JSON `{branch}`
  - Validates the branch name (strict allowlist to prevent shell injection), then starts a background thread that runs `nginx/log-api/deploy.sh <branch>` on the host. It fetches origin, (re)creates an isolated git **worktree** at `.deploy/live` detached on `origin/<branch>` (leaving the development working tree untouched), symlinks the live runtime dirs (`data`, `letsencrypt`, `log-api/uploads`) in, then recreates the nginx stack from the worktree — `app` first, then `log-api` — under a fixed compose project name. Returns `202 {"status":"started","branch"}` immediately. The verifier polls `GET /api/branches` and confirms when the live branch matches.
- `GET /api/deploy`
  - Returns `{configured, ...}` with the in-memory status of the last deploy (`branch`, `status`, `error`, `output`, `at`). Resets on container restart.
- `GET /`, `/log.html`
  - Serves `LOG_HTML_PATH` (default `/app/log.html`, bind-mounted from `web/dist/log.html`).
- `GET /logs/<name>.html`
  - Serves uploaded rendered Markdown HTML from `UPLOAD_DIR`.

### Local Checks

```bash
# Python syntax
python3 -m py_compile log-api/server.py log-api/md.py

# Unit tests (stdlib unittest, fake Elasticsearch transport)
python3 -m unittest discover -s log-api/tests -v

# The server installs SIGTERM/SIGINT handlers that stop accepting requests,
# wait for in-flight handlers to finish, and close the listening socket.

# API smoke tests (nginx-log-api-1 publishes 8085)
curl -fsS 'http://localhost:8085/health'
curl -fsS 'http://localhost:8085/api/logs?page=1&page_size=2'
curl -fsS 'http://localhost:8085/api/logs?page=1&page_size=2&q=loop'
curl -fsS 'http://localhost:8085/api/version'

# Write requests require X-Api-Key when LOG_WRITE_TOKEN is configured.
curl -fsS -X POST -H 'X-Api-Key: <LOG_WRITE_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"title":"Test","message":"Hello","badge":"Test"}' \
  'http://localhost:8085/api/logs'

# Elasticsearch checks (port 9200 published by sibling compose)
curl -fsS 'http://localhost:9200/_cat/indices?v'
curl -fsS 'http://localhost:9200/homelab-logs/_count?pretty'

# Deploy page
curl -fsS 'http://localhost:8085/api/branches'
curl -fsS -X POST -H 'X-Api-Key: <LOG_WRITE_TOKEN>' -H 'Content-Type: application/json' \
  -d '{"branch":"main"}' 'http://localhost:8085/api/deploy'
```

## Deploy Page — Host Setup

The deploy flow runs git + `docker compose` on the **host** from inside the `log-api` container, so it needs an SSH key authorized to talk back to the host. The API disables itself (returns `configured:false`) until the pieces below are in place.

1. **Generate a dedicated SSH key** (keep the private key mountable into the container; it is gitignored):
   ```bash
   ssh-keygen -t ed25519 -N "" -f log-api/deploy_key -C "log-api-deploy"
   ```
2. **Authorize the public key** for the host user in `~/.ssh/authorized_keys` of the user that owns the repo and can run docker (e.g. `dayna`). The key must be able to run `git` inside `~/Documents/homeserver` and `docker compose` inside `~/Documents/homeserver/nginx`.
3. **Recreate the container** so the compose changes (`extra_hosts`, `openssh-client` install, newer env vars) take effect, then rebuild the frontend:
   ```bash
   cd web && PATH=/tmp/opencode/node/bin:$PATH npm run build
   cd .. && docker compose up -d log-api   # recreates with new image step + extra_hosts
   docker compose restart log-api          # reloads the new /app/server.py
   ```
   Verify: `curl -sS localhost:8085/api/branches` returns `{"configured":true,...}` with a `branches` list; adjust `DEPLOY_SSH_USER`/`DEPLOY_REPO_DIR` via compose env if the host user/path differ.
4. `nginx/log-api/deploy_key`, `deploy_key.pub` and `known_hosts` are gitignored; the public key and any authorized-key config you want to share can be documented in the repo, never the private key.

**Deploy semantics** (`nginx/log-api/deploy.sh`): `git fetch origin`, then (re)create an isolated worktree at `../.deploy/live` detached on `origin/<branch>`, symlink the live runtime dirs (`data`, `letsencrypt`, `log-api/uploads`) into it so state is preserved, then recreate the stack from the worktree (`docker compose up -d app` then `log-api`) under project `nginx`. The development working tree is never checked out or reset, so in-progress code is never lost or overwritten. Because `log-api` recreates (the container serving the request), deployment runs in a background thread: the API replies `202` immediately and the page verifies by polling `/api/branches`. Deploys are only accepted for strictly-validated branch names to prevent shell injection.

## Gotchas / Notes

- The deploy page feature (server.py deploy endpoints + SSH, deploy.sh, web/deploy.*, docker-compose wiring, this file) was **committed and pushed to `origin/main`** (commit `7e142ac`). The Dev Container reads from whatever branch is live in `.deploy/live`, not from the working tree — see "Deploy Page — Host Setup".
- Still uncommitted (pre-existing, unrelated work that shipped with `server.py`): log-page source/built edits (`web/src/pages/log.ts`, `web/src/styles/log.css`, `web/log.html`, `web/dist/log.html`) plus untracked `docs/local_llm_capacity.md`, `../elasticsearch/`, and `loops/`. `server.py`'s earlier Elasticsearch migration/search work was carried into commit `7e142ac` alongside the deploy additions. Do not discard these casually.
- Restart `log-api` after editing Python; rebuild `web/dist` after editing frontend source. Only `web/dist` files are mounted into containers, not `web/src`.
- `web/dist/index.html`, `web/dist/log.html` and `web/dist/deploy.html` are built artifacts and are tracked/used by deployment; keep them updated. Deploy the frontend by rebuilding `web/dist` and committing it.
- NPM `data/` and `letsencrypt/` contain root-owned runtime data/certs. Avoid editing those directly unless intentionally changing proxy manager state.
- The repository root has its own `AGENTS.md` with Pi harness/tool notes; this file focuses on the `nginx/` stack.
