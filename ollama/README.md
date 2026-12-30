# Ollama

Ollama runs in Docker (`ollama/docker-compose.yml`) on host port `11434`. The
stack is CPU-only by default and tuned for a 15 GB host (`OLLAMA_CONTEXT_LENGTH=65000`,
`OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q4_0`).

## Optional Redis cache layer

An optional, **off-by-default** cache proxy can sit in front of Ollama to avoid
re-running identical or near-identical prompts from agent workloads. Default
behaviour is unchanged when `OLLAMA_CACHE_ENABLE=0`.

Pieces:

- `redis` (`redis:7-alpine`, profile `cache`) with a bounded `maxmemory` and no
  persistence.
- `cache-proxy` (`python:3.12-alpine`, profile `cache`) serving the Ollama API
  on `:11434` and forwarding misses to `http://ollama:11434` over `proxy-net`.
- `cache-proxy/proxy.py`: standard-library-only HTTP proxy with two modes:
  - **exact**: canonical request hash match, including model/options/tools.
  - **semantic**: deterministic feature-hashing embeddings (word unigrams and
    bigrams hashed into a small vector) compared by cosine similarity within a
    scope (same route, model, system prompt, options, and tools). No extra
    embedding model is loaded, so it does not compete with Ollama for RAM.

Responses are bounded by TTL (`OLLAMA_CACHE_TTL_SECONDS`, default 3600s), maximum
entries (`OLLAMA_CACHE_MAX_ENTRIES`, default 256), prompt size, and response
size. Redis is capped at 64 MB by default (`volatile-lru`) and the proxy
container at 96 MB. The proxy fails open: if Redis is unavailable, requests are
forwarded to Ollama normally.

### Safety defaults

- Caching applies only to configured routes (`/api/chat`, `/api/generate`,
  `/v1/chat/completions`) and only when the request is deterministic by default:
  an explicit `temperature <= 0.05` (`OLLAMA_CACHE_REQUIRE_DETERMINISTIC=1`).
  Creative requests with default/high temperature bypass the cache unless
  `OLLAMA_CACHE_ALLOW_NON_DETERMINISTIC=1` is set.
- Tools and images are included in the exact key and tool definitions/schema in
  the semantic scope. Responses containing tool calls are only replayed for
  exact matching stream mode and are not used for semantic synthesis.
- Responses over `OLLAMA_CACHE_MAX_RESPONSE_BYTES` (512 KiB) and prompts over
  `OLLAMA_CACHE_MAX_PROMPT_CHARS` (32k chars) are not cached.
- `OLLAMA_CACHE_MODELS` can restrict caching to selected model names.

### Enable

Copy the cache knobs from `ollama/.env.example` into `ollama/.env` (at minimum
set `OLLAMA_CACHE_ENABLE=1`), then start the cache profile with the override
that lets the proxy own host port `11434` and keeps Ollama internal-only:

```bash
cd ollama
docker compose -f docker-compose.yml -f docker-compose.cache.yml --profile cache up -d
```

Without the override (`docker compose up -d`) only Ollama starts, on port
`11434`, exactly as before. To return to the default setup:

```bash
docker compose -f docker-compose.yml -f docker-compose.cache.yml --profile cache down
docker compose up -d
```

Clients (`opencode`, `n8n`, scripts) keep using `http://<host>:11434`; no
client changes are required when the proxy owns `11434`.

### Environment reference

All knobs are documented in `ollama/.env.example`. Key toggles:

| Variable | Default | Purpose |
| --- | --- | --- |
| `OLLAMA_CACHE_ENABLE` | `0` | Master toggle; `0` disables cache lookups/stores. |
| `OLLAMA_CACHE_MODES` | `exact,semantic` | Enable `exact`, `semantic`, or both. |
| `OLLAMA_CACHE_TTL_SECONDS` | `3600` | Entry TTL in Redis. |
| `OLLAMA_CACHE_MAX_ENTRIES` | `256` | Hard cap on stored entries. |
| `OLLAMA_CACHE_SEMANTIC_THRESHOLD` | `0.92` | Minimum cosine similarity for semantic hits. |
| `OLLAMA_CACHE_REQUIRE_DETERMINISTIC` | `1` | Only cache explicit low-temperature requests. |
| `OLLAMA_CACHE_ALLOW_NON_DETERMINISTIC` | `0` | Opt in to caching creative requests. |
| `OLLAMA_CACHE_REDIS_MAXMEMORY` | `64mb` | Redis maxmemory cap. |
| `OLLAMA_CACHE_REDIS_MEM_LIMIT` | `96m` | Redis container memory limit. |
| `OLLAMA_CACHE_PROXY_MEM_LIMIT` | `96m` | Proxy container memory limit. |

### Verification and memory check

Run `./check_cache.sh` to print cache hit-rate stats, Redis memory usage,
`ollama ps`, and host available memory (it exits non-zero if `/healthz` fails or
host available memory is below `OLLAMA_CACHE_MIN_AVAILABLE_MB`, default 1024).

Manual checks:

```bash
# Cache stats + hit rate
curl -fsS http://localhost:11434/cache/stats | jq '{enabled, redis_ok, hit_rate, counters}'

# Health
curl -fsS http://localhost:11434/healthz

# Confirm the resident model is still loaded and RAM headroom remains
docker exec ollama ollama ps
free -m

# Redis container memory usage
docker stats --no-stream ollama-redis ollama-cache-proxy ollama
```

Cache responses include diagnostic headers: `X-Ollama-Cache: hit|miss|bypass|disabled`,
`X-Ollama-Cache-Type: exact|semantic`, and `X-Ollama-Cache-Similarity` on
semantic hits. Example deterministic request:

```bash
curl -i http://localhost:11434/api/chat -d '{
  "model": "qwen2.5:3b",
  "messages": [{"role": "user", "content": "Say hello"}],
  "options": {"temperature": 0},
  "stream": false
}'
```

### Tests

Unit and local proxy integration tests use only the Python standard library:

```bash
python3 -m unittest discover -s ollama/cache-proxy -p 'test_*.py' -v
```
