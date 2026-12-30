#!/usr/bin/env python3
"""Lightweight HTTP API and static renderer for homelab log.html."""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from md import render_markdown

DATA_DIR = os.environ.get("LOG_DATA_DIR", "/app")
LOGS_JSON_PATH = os.path.join(DATA_DIR, "logs.json")
CATEGORIES_JSON_PATH = os.path.join(DATA_DIR, "categories.json")
ELASTICSEARCH_URL = os.environ.get("ELASTICSEARCH_URL", "http://elasticsearch:9200").rstrip("/")
ES_LOGS_INDEX = os.environ.get("ELASTICSEARCH_LOGS_INDEX", "homelab-logs")
ES_META_INDEX = os.environ.get("ELASTICSEARCH_META_INDEX", "homelab-log-meta")
UPLOAD_DIR = os.environ.get("LOG_UPLOAD_DIR", os.path.join(DATA_DIR, "uploads"))
LOG_HTML_PATH = os.environ.get("LOG_HTML_PATH", "/app/log.html")
PORT = int(os.environ.get("PORT", "8085"))
MAX_ENTRIES = 10000
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100
DEFAULT_SORT = "created"
DEFAULT_ORDER = "desc"
LOG_SORT_FIELDS = ("created", "badge", "author")
LOG_SORT_ORDERS = ("asc", "desc")
# Maximum Elasticsearch ``from`` offset. Deeper pages use keyset
# pagination via ``search_after`` so Elasticsearch does not have to sort and
# discard thousands of hits for every request.
MAX_FROM_RESULTS = int(os.environ.get("LOG_MAX_FROM_RESULTS", "1000"))
MAX_FROM_RESULTS = max(0, MAX_FROM_RESULTS)
MAX_BODY_BYTES = 131072
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_CHARS = 20000
DEFAULT_CATEGORIES = ["Note", "Maintenance", "Update", "Incident", "Setup", "Test"]

# --- Deploy integration (host-side git + docker via SSH) ---
# Endpoints are only usable when an SSH key is present at DEPLOY_SSH_KEY.
# See AGENT.md "Deploy page" for host setup instructions.
DEPLOY_SSH_KEY = os.environ.get("DEPLOY_SSH_KEY", os.path.join(DATA_DIR, "deploy_key"))
DEPLOY_KNOWN_HOSTS = os.environ.get("DEPLOY_KNOWN_HOSTS", os.path.join(DATA_DIR, "known_hosts"))
DEPLOY_SSH_USER = os.environ.get("DEPLOY_SSH_USER", "dayna")
DEPLOY_HOST = os.environ.get("DEPLOY_HOST", "host.docker.internal")
DEPLOY_SSH_PORT = int(os.environ.get("DEPLOY_SSH_PORT", "22"))
DEPLOY_REMOTE = os.environ.get("DEPLOY_REMOTE", "origin")
DEPLOY_REPO_DIR = os.environ.get("DEPLOY_REPO_DIR", "/home/dayna/Documents/homeserver")
DEPLOY_TIMEOUT = int(os.environ.get("DEPLOY_TIMEOUT", "180"))

_LOCK = threading.Lock()
_CATEGORY_LOCK = threading.Lock()
_DEPLOY_LOCK = threading.Lock()
_LAST_DEPLOY: dict = {}

# read-path caches: version changes only on writes, categories only when a badge
# is added. Reads no longer hold _LOCK; these small caches keep GETs to a single
# page-search query in steady state.
_VERSION_CACHE_TTL = float(os.environ.get("LOG_VERSION_CACHE_TTL", "2"))
_CATEGORIES_CACHE_TTL = float(os.environ.get("LOG_CATEGORIES_CACHE_TTL", "60"))
_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0
_VERSION_CACHE: dict = {"value": None, "expires": 0.0}
_CATEGORIES_CACHE: dict = {"value": None, "expires": 0.0}
# Small LRU of keyset anchors keyed by read generation, query, page size, and
# offset. Sequential paging (UI next/prev, CSV export) reuses the previous
# page's last sort values instead of walking from the capped ``from`` offset.
_ANCHOR_CACHE: "OrderedDict[tuple, list]" = OrderedDict()
_ANCHOR_CACHE_MAX = 256


def _invalidate_caches() -> None:
    """Drop cached read data; called after every mutation."""
    global _CACHE_GENERATION
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        _VERSION_CACHE["value"] = None
        _VERSION_CACHE["expires"] = 0.0
        _CATEGORIES_CACHE["value"] = None
        _CATEGORIES_CACHE["expires"] = 0.0
        _ANCHOR_CACHE.clear()

INITIAL_ENTRIES = [
    {
        "id": "init-test",
        "timestamp": "2026-12-18T02:15:00+00:00",
        "badge": "Test",
        "author": "system",
        "title": "Test log entry",
        "message": "Verified live updates to log.html.",
    },
    {
        "id": "init-setup",
        "timestamp": "2026-12-18T02:13:00+00:00",
        "badge": "Setup",
        "author": "system",
        "title": "Log page initialized",
        "message": "Added log.html and linked it from the Network Services dashboard.",
    },
]


def _utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _format_utc_timestamp(value: datetime | None = None) -> str:
    """Format a datetime as canonical ISO-8601 UTC with second precision.

    Naive datetimes are interpreted as local time and converted to UTC, matching
    the legacy semantics of entries written with ``datetime.now()``.
    """
    dt = value or _utc_now()
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_timestamp(value) -> datetime | None:
    """Parse a legacy or ISO-8601 timestamp string into a UTC datetime."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _normalize_timestamp(value, fallback: datetime | None = None) -> str:
    """Normalize any supported timestamp value to canonical ISO-8601 UTC."""
    parsed = _parse_timestamp(value)
    if parsed is None:
        parsed = fallback or _utc_now()
    return _format_utc_timestamp(parsed)


def _parse_ip_address(raw_ip: str):
    """Parse raw_ip into an ipaddress object, normalizing IPv4-mapped IPv6."""
    if not raw_ip:
        return None
    value = str(raw_ip).strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr


def _is_local_address(addr) -> bool:
    """Return True if parsed addr belongs to loopback, link-local, or RFC1918/ULA space."""
    if addr is None:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def _is_local_ip(raw_ip: str) -> bool:
    """Return True if raw_ip belongs to loopback, link-local, or RFC1918/ULA space."""
    return _is_local_address(_parse_ip_address(raw_ip))


def _load_write_token() -> str:
    """Return the optional write API token, or '' when token auth is disabled."""
    return os.environ.get("LOG_WRITE_TOKEN", "").strip()


def _load_trusted_proxy_networks() -> list:
    """Parse TRUSTED_PROXY_IPS as a comma-separated list of IPs/CIDRs.

    Forwarded headers are only trusted when the immediate peer matches one of
    these entries. Invalid entries are ignored (fail closed).
    """
    raw = os.environ.get("TRUSTED_PROXY_IPS", "")
    networks = []
    for token in raw.replace("\n", ",").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return networks


def _address_in_networks(addr, networks: list) -> bool:
    """Return True if parsed addr is contained in any parsed network."""
    if addr is None:
        return False
    for network in networks:
        if addr.version != network.version:
            continue
        if addr in network:
            return True
    return False


def _is_trusted_proxy(raw_ip: str, networks: list | None = None) -> bool:
    """Return True if raw_ip is explicitly listed in TRUSTED_PROXY_IPS."""
    addr = _parse_ip_address(raw_ip)
    if addr is None:
        return False
    if networks is None:
        networks = _load_trusted_proxy_networks()
    return _address_in_networks(addr, networks)


class DeployError(RuntimeError):
    """Raised when a host-side deploy/git/ssh command fails."""


def _deploy_configured() -> bool:
    """Deploy is only available when an SSH key exists and host/user are set."""
    return bool(DEPLOY_SSH_USER and DEPLOY_HOST and os.path.exists(DEPLOY_SSH_KEY))


def _valid_branch(branch: str) -> bool:
    """Strictly validate a branch name to prevent shell injection."""
    if not branch or len(branch) > 255:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch):
        return False
    if branch.startswith(("-", ".", "/")) or ".." in branch or "@{" in branch or "//" in branch:
        return False
    return True


def _ssh_base_args() -> list[str]:
    return [
        "ssh",
        "-i", DEPLOY_SSH_KEY,
        "-p", str(DEPLOY_SSH_PORT),
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile={}".format(DEPLOY_KNOWN_HOSTS),
        "-o", "ConnectTimeout=10",
        "-o", "LogLevel=ERROR",
        "{}@{}".format(DEPLOY_SSH_USER, DEPLOY_HOST),
    ]


def _run_host(remote_command: str, timeout: int = DEPLOY_TIMEOUT) -> str:
    """Run a command on the host over SSH; raise DeployError on failure."""
    if not _deploy_configured():
        raise DeployError("Deploy is not configured (missing SSH key).")
    args = list(_ssh_base_args())
    args.append(remote_command)
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise DeployError("ssh client not found inside the container.")
    except subprocess.TimeoutExpired:
        raise DeployError("Deploy command timed out on the host.")
    if proc.returncode != 0:
        raise DeployError((proc.stderr or proc.stdout or "").strip()
                          or "Deploy command failed on the host.")
    return (proc.stdout or "").strip()


def _list_deploy_branches() -> tuple[str, str, list[str]]:
    """Fetch origin, report what's live in the deploy worktree, and list branches."""
    repo = shlex.quote(DEPLOY_REPO_DIR)
    state = shlex.quote(f"{DEPLOY_REPO_DIR}/.deploy")
    remote_cmd = (
        f"set -e\n"
        f"cd {repo}\n"
        f"git fetch {DEPLOY_REMOTE} --prune --quiet\n"
        f"if [ -f {state}/branch ]; then printf 'CURRENT=%s\\n' \"$(cat {state}/branch)\"; else printf 'CURRENT=\\n'; fi\n"
        f"if [ -f {state}/sha ]; then printf 'SHA=%s\\n' \"$(cat {state}/sha)\"; else printf 'SHA=\\n'; fi\n"
        f"git for-each-ref --format='%(refname:strip=2)' refs/remotes/{DEPLOY_REMOTE}/\n"
    )
    output = _run_host(remote_cmd)
    current = ""
    sha = ""
    branches: list[str] = []
    for line in output.splitlines():
        line = line.rstrip("\r\n")
        if line.startswith("CURRENT="):
            current = line[len("CURRENT="):]
        elif line.startswith("SHA="):
            sha = line[len("SHA="):]
        elif line.startswith(f"{DEPLOY_REMOTE}/") and not line.endswith("/HEAD"):
            branches.append(line[len(f"{DEPLOY_REMOTE}/"):])
    seen: set[str] = set()
    unique = [b for b in branches if not (b in seen or seen.add(b))]
    return current, sha, unique


def _run_deploy_branch(branch: str) -> str:
    """Deploy a branch into an isolated worktree and recreate the stack on the host."""
    repo = shlex.quote(DEPLOY_REPO_DIR)
    safe_branch = shlex.quote(branch)
    script = shlex.quote(f"{DEPLOY_REPO_DIR}/nginx/log-api/deploy.sh")
    remote_cmd = f"bash {script} {safe_branch}"
    return _run_host(remote_cmd, timeout=DEPLOY_TIMEOUT)


def _deploy_worker(branch: str) -> None:
    """Run a deploy in the background and record the final status."""
    try:
        output = _run_deploy_branch(branch)
        state = {"branch": branch, "status": "done",
                 "error": "", "output": (output or "")[-500:], "at": time.time()}
    except DeployError as exc:
        state = {"branch": branch, "status": "error", "error": str(exc),
                 "output": "", "at": time.time()}
    except Exception as exc:  # pragma: no cover - defensive catch
        state = {"branch": branch, "status": "error", "error": str(exc),
                 "output": "", "at": time.time()}
    with _DEPLOY_LOCK:
        _LAST_DEPLOY.clear()
        _LAST_DEPLOY.update(state)


class ElasticsearchError(RuntimeError):
    """Raised when an Elasticsearch request fails."""


class ElasticsearchTransport:
    """HTTP transport used for Elasticsearch requests; replaceable in tests."""

    def request(
        self,
        method: str,
        path: str,
        data: bytes | None = None,
        headers: dict | None = None,
        timeout: float = 15,
    ) -> tuple[int, bytes]:
        """Perform one request against ELASTICSEARCH_URL and return (status, raw)."""
        req = urllib.request.Request(ELASTICSEARCH_URL + path, data=data, method=method)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ElasticsearchError(
                f"Elasticsearch {method} {path} request failed: {exc}"
            ) from exc


_DEFAULT_ES_TRANSPORT = ElasticsearchTransport()
_ES_TRANSPORT = None


def set_es_transport(transport) -> None:
    """Install an Elasticsearch transport (pass None to restore live HTTP)."""
    global _ES_TRANSPORT
    _ES_TRANSPORT = transport


def get_es_transport():
    """Return the active Elasticsearch transport."""
    return _ES_TRANSPORT if _ES_TRANSPORT is not None else _DEFAULT_ES_TRANSPORT


def _es_request(
    method: str,
    path: str,
    body: dict | None = None,
    ignore_statuses: tuple[int, ...] = (),
    raw_body: bytes | None = None,
    content_type: str = "application/json",
    timeout: float = 15,
) -> tuple[int, dict]:
    """Perform an Elasticsearch HTTP request and return (status, parsed JSON)."""
    data = raw_body
    if data is None and body is not None:
        data = json.dumps(body).encode("utf-8")
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = content_type
    transport = get_es_transport()
    try:
        status, raw = transport.request(
            method, path, data=data, headers=headers, timeout=timeout
        )
    except ElasticsearchError:
        raise
    except (TimeoutError, OSError) as exc:
        raise ElasticsearchError(f"Elasticsearch {method} {path} failed: {exc}") from exc

    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if status in ignore_statuses:
            parsed = {}
        elif not (200 <= status < 300):
            raise ElasticsearchError(
                f"Elasticsearch {method} {path} failed ({status}): {raw[:300]!r}"
            ) from exc
        else:
            raise ElasticsearchError(f"Elasticsearch {method} {path} failed: {exc}") from exc

    if not (200 <= status < 300) and status not in ignore_statuses:
        raise ElasticsearchError(
            f"Elasticsearch {method} {path} failed ({status}): {raw[:300]!r}"
        )
    return status, parsed


class ES:
    """Thin Elasticsearch client wrapper.

    Centralizes index/doc URL construction and quoting of document IDs so call
    sites cannot accidentally interpolate an unescaped value into a request
    path.
    """

    @staticmethod
    def _quote(value) -> str:
        """URL-quote one path segment (including slashes in document IDs)."""
        return urllib.parse.quote(str(value), safe="")

    @classmethod
    def _index_path(cls, index: str, *segments) -> str:
        """Build an index-scoped path with every segment safely quoted."""
        parts = [cls._quote(index)]
        parts.extend(cls._quote(segment) for segment in segments)
        return "/" + "/".join(parts)

    @classmethod
    def _doc_path(cls, index: str, doc_id, refresh: bool = False) -> str:
        """Build a document path, optionally requesting an immediate refresh."""
        path = cls._index_path(index, "_doc", doc_id)
        return f"{path}?refresh=true" if refresh else path

    @classmethod
    def ping(cls, timeout: float = 5) -> None:
        """Issue a cheap root request to verify Elasticsearch is reachable."""
        _es_request("GET", "/", timeout=timeout)

    @classmethod
    def ensure_index(cls, index: str, body: dict) -> None:
        """Create an index if it does not already exist."""
        path = "/" + cls._quote(index)
        status, _ = _es_request("GET", path, ignore_statuses=(404,))
        if status == 404:
            _es_request("PUT", path, body, ignore_statuses=(400,))

    @classmethod
    def put_mapping(cls, index: str, properties: dict) -> None:
        """Apply a property mapping to an existing index."""
        _es_request(
            "PUT",
            cls._index_path(index, "_mapping"),
            {"properties": properties},
            ignore_statuses=(400,),
        )

    @classmethod
    def search(cls, body: dict, index: str | None = None) -> dict:
        """Run a search request against the logs index (or an explicit index)."""
        target = ES_LOGS_INDEX if index is None else index
        _, data = _es_request("POST", cls._index_path(target, "_search"), body)
        return data

    @classmethod
    def index_doc(cls, doc_id, document: dict, index: str | None = None, refresh: bool = True) -> None:
        """Index one document by ID, quoting the ID as a single path segment."""
        target = ES_LOGS_INDEX if index is None else index
        _es_request(
            "PUT",
            cls._doc_path(target, doc_id, refresh=refresh),
            document,
        )

    @classmethod
    def get_meta(cls) -> dict | None:
        """Return the metadata document (categories, seeded flag) if present."""
        status, data = _es_request(
            "GET",
            cls._doc_path(ES_META_INDEX, "categories"),
            ignore_statuses=(404,),
        )
        if status == 404 or not data.get("found"):
            return None
        source = data.get("_source")
        return source if isinstance(source, dict) else None

    @classmethod
    def save_meta(cls, categories: list[str], seeded: bool = True) -> None:
        """Persist the metadata document to Elasticsearch."""
        _es_request(
            "PUT",
            cls._doc_path(ES_META_INDEX, "categories", refresh=True),
            {"seeded": seeded, "categories": categories},
        )

    @classmethod
    def delete(cls, doc_id, index: str | None = None, refresh: bool = True) -> bool:
        """Delete one document by ID; return False when it did not exist."""
        target = ES_LOGS_INDEX if index is None else index
        status, _ = _es_request(
            "DELETE",
            cls._doc_path(target, doc_id, refresh=refresh),
            ignore_statuses=(404,),
        )
        return status != 404

    @classmethod
    def bulk_index(cls, entries: list[dict], index: str | None = None) -> None:
        """Index multiple log entries in one bulk request."""
        if not entries:
            return
        target = ES_LOGS_INDEX if index is None else index
        lines: list[str] = []
        base = time.time()
        for position, entry in enumerate(entries[:MAX_ENTRIES]):
            doc = dict(entry)
            entry_id = str(doc.get("id") or uuid.uuid4().hex[:12])
            doc["id"] = entry_id
            doc["timestamp"] = _normalize_timestamp(doc.get("timestamp"))
            doc["created"] = datetime.fromtimestamp(
                base - position, tz=timezone.utc
            ).isoformat()
            lines.append(json.dumps({"index": {"_index": target, "_id": entry_id}}))
            lines.append(json.dumps(doc))
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        _es_request(
            "POST",
            "/_bulk?refresh=true",
            raw_body=payload,
            content_type="application/x-ndjson",
        )


def _es_ping(timeout: float = 5) -> bool:
    """Return True when Elasticsearch responds to a cheap root request."""
    try:
        ES.ping(timeout=timeout)
    except ElasticsearchError:
        return False
    return True


def _es_ensure_index(index: str, body: dict) -> None:
    """Create an Elasticsearch index if it does not already exist."""
    ES.ensure_index(index, body)


def _es_ensure_indices() -> None:
    """Ensure the logs and metadata indices exist."""
    ES.ensure_index(
        ES_LOGS_INDEX,
        {
            "mappings": {
                "properties": {
                    "id": {"type": "keyword"},
                    "timestamp": {"type": "keyword"},
                    "badge": {"type": "keyword"},
                    "author": {"type": "keyword"},
                    "title": {
                        "type": "text",
                        "fields": {"keyword": {"type": "keyword", "ignore_above": 256}},
                    },
                    "message": {"type": "text"},
                    "prompt_id": {"type": "keyword"},
                    "created": {"type": "date"},
                }
            }
        },
    )
    # Add prompt_id to pre-existing indices created before prompt IDs existed.
    ES.put_mapping(ES_LOGS_INDEX, {"prompt_id": {"type": "keyword"}})
    ES.ensure_index(ES_META_INDEX, {"mappings": {"properties": {"categories": {"type": "keyword"}}}})


def _es_get_meta() -> dict | None:
    """Return the metadata document (categories, seeded flag) if present."""
    return ES.get_meta()


def _es_save_meta(categories: list[str], seeded: bool = True) -> None:
    """Persist the metadata document to Elasticsearch."""
    ES.save_meta(categories, seeded=seeded)


def _entries_from_search(data: dict) -> list[dict]:
    """Convert Elasticsearch search hits into log entry dicts."""
    entries = []
    for hit in data.get("hits", {}).get("hits", []):
        source = hit.get("_source") or {}
        entry = dict(source)
        entry.pop("created", None)
        if not entry.get("id"):
            entry["id"] = hit.get("_id")
        entries.append(entry)
    return entries


def _load_entries() -> list[dict]:
    """Load persisted log entries from Elasticsearch."""
    data = ES.search(
        {
            "size": MAX_ENTRIES,
            "query": {"match_all": {}},
            "sort": [{"created": {"order": "desc"}}],
        }
    )
    return _entries_from_search(data)


def _insert_entry(entry: dict) -> None:
    """Index a single log entry and prune anything beyond MAX_ENTRIES."""
    doc = dict(entry)
    doc["timestamp"] = _normalize_timestamp(doc.get("timestamp"))
    doc["created"] = _utc_now().isoformat()
    ES.index_doc(entry["id"], doc)
    data = ES.search({"size": 0, "track_total_hits": True, "query": {"match_all": {}}})
    total = int(data.get("hits", {}).get("total", {}).get("value", 0))
    extra = total - MAX_ENTRIES
    if extra <= 0:
        return
    oldest = ES.search(
        {
            "size": min(extra, 1000),
            "query": {"match_all": {}},
            "sort": [{"created": {"order": "asc"}}],
            "_source": False,
        }
    )
    for hit in oldest.get("hits", {}).get("hits", []):
        ES.delete(hit.get("_id"))


def _delete_entry(entry_id: str) -> bool:
    """Delete a log entry by id; return False if it did not exist."""
    return ES.delete(entry_id)


def _bulk_index_entries(entries: list[dict]) -> None:
    """Index multiple entries in one bulk request (used for one-time migration)."""
    ES.bulk_index(entries)


def _merge_category(categories: list[str], candidate: str) -> bool:
    """Append candidate category if non-empty and not already present (case-insensitive)."""
    cleaned = candidate.strip()[:30]
    if not cleaned:
        return False
    lowered = {c.lower() for c in categories}
    if cleaned.lower() in lowered:
        return False
    categories.append(cleaned)
    return True


def _es_get_badges() -> list[str]:
    """Return distinct badge values from the logs index."""
    data = ES.search(
        {
            "size": 0,
            "aggs": {"badges": {"terms": {"field": "badge", "size": 1000}}},
        }
    )
    buckets = data.get("aggregations", {}).get("badges", {}).get("buckets", [])
    return [str(bucket.get("key")) for bucket in buckets if bucket.get("key")]


def _load_categories(entries: list[dict] | None = None) -> list[str]:
    """Return categories that currently exist in log entries, pruning stale ones."""
    if entries is None and _CATEGORIES_CACHE_TTL > 0:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _CATEGORIES_CACHE["value"]
            if cached is not None and now < _CATEGORIES_CACHE["expires"]:
                return list(cached)

    # Serialize category recomputation separately from the write lock so a slow
    # refresh does not block log writes. Re-check the cache after acquiring it.
    with _CATEGORY_LOCK:
        if entries is None and _CATEGORIES_CACHE_TTL > 0:
            now = time.monotonic()
            with _CACHE_LOCK:
                cached = _CATEGORIES_CACHE["value"]
                if cached is not None and now < _CATEGORIES_CACHE["expires"]:
                    return list(cached)
                generation = _CACHE_GENERATION

        meta = _es_get_meta()
        changed = meta is None
        raw = meta.get("categories") if meta else None
        if isinstance(raw, list):
            stored = [str(item).strip()[:30] for item in raw if str(item).strip()]
        else:
            stored = list(DEFAULT_CATEGORIES)

        if entries is None:
            badges = _es_get_badges()
        else:
            badges = [str(entry.get("badge", "")) for entry in entries]

        badge_by_lower: dict[str, str] = {}
        for badge in badges:
            cleaned = badge.strip()[:30]
            if cleaned and cleaned.lower() not in badge_by_lower:
                badge_by_lower[cleaned.lower()] = cleaned

        categories: list[str] = []
        seen: set[str] = set()
        for cat in stored:
            key = cat.lower()
            if key in badge_by_lower and key not in seen:
                categories.append(badge_by_lower[key])
                seen.add(key)
        if len(categories) != len(stored):
            changed = True

        for badge in badges:
            if _merge_category(categories, badge):
                changed = True

        if changed:
            _es_save_meta(categories)

        if entries is None and _CATEGORIES_CACHE_TTL > 0:
            with _CACHE_LOCK:
                if generation == _CACHE_GENERATION:
                    _CATEGORIES_CACHE["value"] = list(categories)
                    _CATEGORIES_CACHE["expires"] = time.monotonic() + _CATEGORIES_CACHE_TTL
        return categories


def _serialize_entry(entry: dict) -> dict:
    """Return an entry dict augmented with sanitized rendered Markdown HTML."""
    serialized = dict(entry)
    serialized["message_html"] = render_markdown(str(entry.get("message", "")))
    return serialized


def _serialize_entries(entries: list[dict]) -> list[dict]:
    """Serialize all entries for API responses."""
    return [_serialize_entry(entry) for entry in entries]


def _parse_date(value: str) -> str | None:
    """Validate an optional YYYY-MM-DD date, returning '' for empty or None for invalid."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return value


def _normalize_categories(values) -> list[str]:
    """Normalize repeated category filter values into a de-duplicated list."""
    if isinstance(values, str):
        values = [values]
    seen: set[str] = set()
    result: list[str] = []
    for value in values or []:
        cleaned = str(value).strip()[:30]
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        result.append(cleaned)
    return result


def _category_filter_clause(categories: list[str]) -> dict:
    """Build a case-insensitive match-any clause for badge values."""
    return {
        "bool": {
            "should": [
                {"term": {"badge": {"value": cat, "case_insensitive": True}}}
                for cat in categories
            ],
            "minimum_should_match": 1,
        }
    }


def _build_log_search_query(
    includes: list[str],
    excludes: list[str],
    date_from: str,
    date_to: str,
    search: str = "",
    prompt_id: str = "",
) -> dict:
    """Build an Elasticsearch query for category, date, prompt, and text filters."""
    filters: list[dict] = []
    must_not: list[dict] = []

    if prompt_id:
        filters.append({"term": {"prompt_id": prompt_id}})
    if includes:
        filters.append(_category_filter_clause(includes))
    if excludes:
        must_not.append(_category_filter_clause(excludes))
    if date_from or date_to:
        bounds: dict[str, str] = {}
        if date_from:
            bounds["gte"] = date_from
        if date_to:
            next_day = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            bounds["lt"] = next_day.strftime("%Y-%m-%d")
        filters.append({"range": {"timestamp": bounds}})
    if search:
        filters.append(
            {
                "multi_match": {
                    "query": search,
                    "fields": ["title^2", "message", "author", "badge", "timestamp", "prompt_id"],
                    "type": "cross_fields",
                    "operator": "and",
                }
            }
        )

    if not filters and not must_not:
        return {"match_all": {}}
    bool_query: dict = {}
    if filters:
        bool_query["filter"] = filters
    if must_not:
        bool_query["must_not"] = must_not
    return {"bool": bool_query}


def _normalize_sort_order(sort: str = DEFAULT_SORT, order: str = DEFAULT_ORDER) -> tuple[str, str]:
    """Normalize a sort/order pair, falling back to canonical defaults."""
    sort_value = str(sort or DEFAULT_SORT).strip().lower()
    order_value = str(order or DEFAULT_ORDER).strip().lower()
    if sort_value not in LOG_SORT_FIELDS:
        sort_value = DEFAULT_SORT
    if order_value not in LOG_SORT_ORDERS:
        order_value = DEFAULT_ORDER
    return sort_value, order_value


def _build_log_search_sort(
    sort: str = DEFAULT_SORT, order: str = DEFAULT_ORDER
) -> list[dict]:
    """Build a deterministic Elasticsearch sort with id/created tie-breakers."""
    sort_value, order_value = _normalize_sort_order(sort, order)
    if sort_value == "created":
        return [
            {"created": {"order": order_value}},
            {"id": {"order": order_value}},
        ]
    return [
        {sort_value: {"order": order_value, "missing": "_last"}},
        {"created": {"order": order_value, "missing": "_last"}},
        {"id": {"order": order_value}},
    ]


_LOG_SEARCH_SORT = _build_log_search_sort()
_LOG_SEARCH_AGGS = {
    "total_all": {
        "global": {},
        "aggs": {"count": {"value_count": {"field": "id"}}},
    }
}


def _anchor_cache_key(query: dict, page_size: int, offset: int, sort_spec: list | None = None) -> tuple:
    """Build a cache key for a keyset anchor at an exact page offset."""
    with _CACHE_LOCK:
        generation = _CACHE_GENERATION
    query_token = json.dumps(query, sort_keys=True, separators=(",", ":"))
    sort_token = json.dumps(
        sort_spec if sort_spec is not None else _LOG_SEARCH_SORT,
        sort_keys=True,
        separators=(",", ":"),
    )
    return (generation, query_token, sort_token, page_size, offset)


def _get_cached_anchor(
    query: dict, page_size: int, offset: int, sort_spec: list | None = None
) -> list | None:
    """Return the cached search_after anchor for offset, if still valid."""
    key = _anchor_cache_key(query, page_size, offset, sort_spec)
    with _CACHE_LOCK:
        anchor = _ANCHOR_CACHE.get(key)
        if anchor is None:
            return None
        _ANCHOR_CACHE.move_to_end(key)
        return list(anchor)


def _cache_anchor(
    query: dict,
    page_size: int,
    offset: int,
    anchor: list | None,
    sort_spec: list | None = None,
) -> None:
    """Remember the sort anchor that starts the page at offset."""
    if not isinstance(anchor, list) or not anchor:
        return
    key = _anchor_cache_key(query, page_size, offset, sort_spec)
    with _CACHE_LOCK:
        _ANCHOR_CACHE[key] = list(anchor)
        _ANCHOR_CACHE.move_to_end(key)
        while len(_ANCHOR_CACHE) > _ANCHOR_CACHE_MAX:
            _ANCHOR_CACHE.popitem(last=False)


def _hit_sort_values(hit: dict, sort_fields: list[str] | None = None) -> list | None:
    """Return a hit's sort values (or a source-based fallback for test doubles)."""
    sort_values = hit.get("sort")
    if isinstance(sort_values, list) and sort_values:
        return list(sort_values)
    source = hit.get("_source") or {}
    if sort_fields:
        return [
            (source.get("id") or hit.get("_id")) if field == "id" else source.get(field)
            for field in sort_fields
        ]
    if source.get("created") is not None or source.get("id") is not None:
        return [source.get("created"), source.get("id") or hit.get("_id")]
    return None


def _search_total(data: dict) -> int:
    """Extract the filtered hit total from an Elasticsearch search response."""
    total = data.get("hits", {}).get("total", {})
    if isinstance(total, dict):
        return int(total.get("value", 0))
    try:
        return int(total)
    except (TypeError, ValueError):
        return 0


def _search_entries_page(
    page: int,
    page_size: int,
    includes: list[str],
    excludes: list[str],
    date_from: str,
    date_to: str,
    search: str = "",
    prompt_id: str = "",
    sort: str = DEFAULT_SORT,
    order: str = DEFAULT_ORDER,
) -> tuple[list[dict], dict]:
    """Run a filtered paginated search using capped ``from`` plus ``search_after``."""
    query = _build_log_search_query(includes, excludes, date_from, date_to, search, prompt_id)
    sort_value, order_value = _normalize_sort_order(sort, order)
    sort_spec = _build_log_search_sort(sort_value, order_value)
    sort_fields = [next(iter(entry.items()))[0] for entry in sort_spec]
    requested_page = max(int(page), 1)
    page_size = max(int(page_size), 1)
    offset_limit = MAX_FROM_RESULTS
    meta_data: dict | None = None

    def run_search(offset: int = 0, anchor: list | None = None,
                   include_meta: bool = False) -> dict:
        nonlocal meta_data
        body: dict = {
            "size": page_size,
            "query": query,
            "sort": sort_spec,
        }
        if anchor is not None:
            body["search_after"] = anchor
        else:
            body["from"] = offset
        if include_meta:
            body["track_total_hits"] = True
            body["aggs"] = _LOG_SEARCH_AGGS
        data = ES.search(body)
        if include_meta:
            meta_data = data
        return data

    def remember_page(offset: int, data: dict, used_anchor: list | None = None) -> None:
        if used_anchor is not None:
            _cache_anchor(query, page_size, offset, used_anchor, sort_spec)
        hits = data.get("hits", {}).get("hits", [])
        if hits:
            _cache_anchor(
                query,
                page_size,
                offset + page_size,
                _hit_sort_values(hits[-1], sort_fields),
                sort_spec,
            )

    def empty_data() -> dict:
        return {"hits": {"hits": []}}

    def walk_pages(current_page: int, current_data: dict, target_page: int) -> dict:
        """Advance via search_after from current_page to target_page."""
        while current_page < target_page:
            hits = current_data.get("hits", {}).get("hits", [])
            if not hits:
                return empty_data()
            anchor = _hit_sort_values(hits[-1], sort_fields)
            if anchor is None:
                return empty_data()
            current_page += 1
            offset = (current_page - 1) * page_size
            current_data = run_search(anchor=anchor)
            remember_page(offset, current_data, anchor)
        return current_data

    def fetch_page(page_number: int, include_meta: bool) -> dict:
        """Load one exact page directly (<= cap) or via cached/keyset anchors."""
        offset = (page_number - 1) * page_size
        if offset > offset_limit:
            cached = _get_cached_anchor(query, page_size, offset, sort_spec)
            if cached is not None:
                data = run_search(anchor=cached, include_meta=include_meta)
                remember_page(offset, data, cached)
                return data

        if offset <= offset_limit:
            data = run_search(offset=offset, include_meta=include_meta)
            remember_page(offset, data)
            return data

        # Deep page with no cached token: start at the deepest offset reachable
        # with ``from`` and advance with search_after.
        max_direct_page = (offset_limit // page_size) + 1
        start_page = min(page_number, max_direct_page)
        start_offset = (start_page - 1) * page_size
        start_data = run_search(offset=start_offset, include_meta=include_meta)
        remember_page(start_offset, start_data)
        return walk_pages(start_page, start_data, page_number)

    requested_offset = (requested_page - 1) * page_size
    cached_requested = (
        _get_cached_anchor(query, page_size, requested_offset, sort_spec)
        if requested_offset > offset_limit else None
    )
    if requested_offset <= offset_limit or cached_requested is not None:
        data = fetch_page(requested_page, include_meta=True)
        total = _search_total(meta_data or data)
        total_pages = (total + page_size - 1) // page_size
        clamped_page = 1 if total_pages == 0 else min(requested_page, total_pages)
        if clamped_page != requested_page:
            data = empty_data() if total_pages == 0 else fetch_page(clamped_page, include_meta=False)
    else:
        # Deep uncached page: fetch the capped direct page first to learn the
        # total and clamp before walking, avoiding wasted keyset steps.
        max_direct_page = (offset_limit // page_size) + 1
        start_page = min(requested_page, max_direct_page)
        start_offset = (start_page - 1) * page_size
        start_data = run_search(offset=start_offset, include_meta=True)
        remember_page(start_offset, start_data)
        total = _search_total(meta_data or start_data)
        total_pages = (total + page_size - 1) // page_size
        clamped_page = 1 if total_pages == 0 else min(requested_page, total_pages)
        if clamped_page == start_page:
            data = start_data
        elif total_pages == 0:
            data = empty_data()
        elif clamped_page < start_page:
            data = fetch_page(clamped_page, include_meta=False)
        else:
            data = walk_pages(start_page, start_data, clamped_page)

    total_all = int(
        (meta_data or {}).get("aggregations", {}).get("total_all", {}).get("count", {}).get("value", 0)
    )
    pagination = {
        "page": clamped_page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "total_all": total_all,
    }
    return _entries_from_search(data), pagination


def _build_logs_payload(
    categories: list[str],
    version: str,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    include_categories: list[str] | None = None,
    exclude_categories: list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    search: str = "",
    prompt_id: str = "",
    sort: str = DEFAULT_SORT,
    order: str = DEFAULT_ORDER,
) -> dict:
    """Build a paginated, filtered /api/logs response payload using Elasticsearch."""
    includes = _normalize_categories(include_categories)
    excludes = _normalize_categories(exclude_categories)
    search = str(search or "").strip()[:200]
    prompt_id = str(prompt_id or "").strip()[:64]
    sort_value, order_value = _normalize_sort_order(sort, order)
    page_entries, pagination = _search_entries_page(
        page,
        page_size,
        includes,
        excludes,
        date_from,
        date_to,
        search,
        prompt_id,
        sort_value,
        order_value,
    )
    return {
        "entries": _serialize_entries(page_entries),
        "categories": categories,
        "version": version,
        "pagination": pagination,
        "filters": {
            "include": includes,
            "exclude": excludes,
            "date_from": date_from,
            "date_to": date_to,
            "search": search,
            "prompt_id": prompt_id,
            "sort": sort_value,
            "order": order_value,
        },
    }


def _sanitize_upload_name(raw_name: str) -> str:
    """Turn an uploaded markdown filename into a safe file stem."""
    base = os.path.basename(str(raw_name or "").replace("\\", "/")).strip()
    lowered = base.lower()
    if lowered.endswith((".md", ".markdown")):
        base = base.rsplit(".", 1)[0]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")
    return slug[:80] or "upload"


def _render_upload_html(title: str, body_html: str) -> str:
    """Wrap rendered Markdown body in a standalone dark-themed HTML page."""
    safe_title = html.escape(title, quote=True)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '    <meta charset="UTF-8">\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"    <title>{safe_title}</title>\n"
        "    <style>\n"
        "        :root { --bg: #0f172a; --card: #1e293b; --border: #334155; "
        "--text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8; }\n"
        "        * { box-sizing: border-box; }\n"
        "        body { margin: 0; background: var(--bg); color: var(--text); "
        "font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; "
        "line-height: 1.65; padding: 2rem 1rem 3rem; }\n"
        "        main.doc { max-width: 820px; margin: 0 auto; background: var(--card); "
        "border: 1px solid var(--border); border-radius: 14px; padding: 1.75rem 2rem; }\n"
        "        h1, h2, h3, h4, h5, h6 { line-height: 1.3; margin: 1.2rem 0 0.5rem; }\n"
        "        main.doc > :first-child { margin-top: 0; }\n"
        "        p, ul, ol, pre, blockquote, table { margin: 0.75rem 0; }\n"
        "        a { color: var(--accent); text-decoration: none; }\n"
        "        a:hover { text-decoration: underline; }\n"
        "        ul, ol { padding-left: 1.4rem; }\n"
        "        li { margin: 0.2rem 0; }\n"
        "        li.task-item { list-style: none; margin-left: -1.1rem; }\n"
        "        li.task-item input[type='checkbox'] { margin-right: 0.4rem; vertical-align: middle; }\n"
        "        code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; "
        "font-size: 0.85em; background: var(--bg); color: #e2e8f0; "
        "border: 1px solid var(--border); border-radius: 5px; padding: 0.1rem 0.35rem; }\n"
        "        pre { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; "
        "padding: 0.85rem 1rem; overflow-x: auto; }\n"
        "        pre code { background: transparent; border: none; padding: 0; }\n"
        "        blockquote { border-left: 3px solid var(--accent); margin-left: 0; padding: 0.2rem 0 0.2rem 0.85rem; "
        "color: var(--muted); background: rgba(56, 189, 248, 0.05); }\n"
        "        hr { border: none; border-top: 1px solid var(--border); margin: 1rem 0; }\n"
        "        table { width: 100%; border-collapse: collapse; display: block; overflow-x: auto; }\n"
        "        th, td { border: 1px solid var(--border); padding: 0.4rem 0.65rem; text-align: left; }\n"
        "        th { background: rgba(15, 23, 42, 0.65); }\n"
        "        img { max-width: 100%; border-radius: 8px; }\n"
        "    </style>\n"
        "</head>\n"
        "<body>\n"
        f"    <main class=\"doc\">\n{body_html}\n    </main>\n"
        "</body>\n"
        "</html>\n"
    )


def _public_base_url(headers) -> str:
    """Determine the base URL used for links logged after an upload."""
    configured = os.environ.get("LOG_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "localhost:8085").split(",")[0].strip()
    proto = (headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
    return f"{proto}://{host}"


def _get_logs_version() -> str:
    """Return a lightweight version token derived from Elasticsearch index state."""
    if _VERSION_CACHE_TTL > 0:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _VERSION_CACHE["value"]
            if cached is not None and now < _VERSION_CACHE["expires"]:
                return cached
            generation = _CACHE_GENERATION
    else:
        generation = None

    data = ES.search(
        {
            "size": 0,
            "track_total_hits": True,
            "query": {"match_all": {}},
            "aggs": {"latest": {"max": {"field": "created"}}},
        }
    )
    total = int(data.get("hits", {}).get("total", {}).get("value", 0))
    latest = data.get("aggregations", {}).get("latest", {}).get("value")
    latest_token = str(int(latest)) if isinstance(latest, (int, float)) else "0"
    version = f"{total}:{latest_token}"
    if _VERSION_CACHE_TTL > 0:
        with _CACHE_LOCK:
            if generation == _CACHE_GENERATION:
                _VERSION_CACHE["value"] = version
                _VERSION_CACHE["expires"] = time.monotonic() + _VERSION_CACHE_TTL
    return version


def _initialize_storage() -> None:
    """Create indices and migrate existing JSON data on first run."""
    _es_ensure_indices()
    if _es_get_meta() is not None:
        return

    entries: list[dict] = []
    if os.path.exists(LOGS_JSON_PATH):
        try:
            with open(LOGS_JSON_PATH, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, list):
                entries = [item for item in loaded if isinstance(item, dict)]
        except (OSError, json.JSONDecodeError):
            entries = []
    else:
        entries = [dict(item) for item in INITIAL_ENTRIES]

    categories: list[str] = []
    if os.path.exists(CATEGORIES_JSON_PATH):
        try:
            with open(CATEGORIES_JSON_PATH, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, list):
                categories = [str(item).strip()[:30] for item in raw if str(item).strip()]
        except (OSError, json.JSONDecodeError):
            categories = []
    if not categories:
        categories = list(DEFAULT_CATEGORIES)
    for entry in entries:
        _merge_category(categories, str(entry.get("badge", "")))

    _bulk_index_entries(entries)
    _es_save_meta(categories)


def _sync_storage() -> list[dict]:
    """Initialize Elasticsearch indices and seed/migrate data under lock."""
    with _LOCK:
        _initialize_storage()
        entries = _load_entries()
        _load_categories(entries)
        return entries


class LogRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for reading and updating homelab logs on the local network."""

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Api-Key")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html_text: str) -> None:
        body = html_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _get_forwarded_client_addresses(self, trusted_networks: list) -> tuple[list, bool]:
        """Resolve client addresses supplied by a trusted proxy.

        Returns (addresses, valid). For X-Forwarded-For chains, walk from the
        right (the hop appended by our immediate proxy) toward the left,
        skipping trusted proxies, so attacker-supplied leftmost values cannot
        spoof a local client IP.
        """
        addresses = []

        real_ip_header = self.headers.get("X-Real-IP")
        if real_ip_header is not None:
            value = real_ip_header.strip()
            if not value or "," in value:
                return [], False
            addr = _parse_ip_address(value)
            if addr is None:
                return [], False
            addresses.append(addr)

        xff_get_all = getattr(self.headers, "get_all", None)
        if callable(xff_get_all):
            xff_values = xff_get_all("X-Forwarded-For") or []
        else:
            single_xff = self.headers.get("X-Forwarded-For")
            xff_values = [single_xff] if single_xff else []
        if xff_values:
            parts = [part.strip() for value in xff_values for part in value.split(",")]
            if not parts or any(not part for part in parts):
                return [], False
            chain = []
            for part in parts:
                addr = _parse_ip_address(part)
                if addr is None:
                    return [], False
                chain.append(addr)
            client_addr = None
            for addr in reversed(chain):
                if not _address_in_networks(addr, trusted_networks):
                    client_addr = addr
                    break
            if client_addr is not None:
                addresses.append(client_addr)

        return addresses, True

    def _check_local_access(self) -> bool:
        peer_raw = self.client_address[0] if self.client_address else ""
        peer_addr = _parse_ip_address(peer_raw)
        if not _is_local_address(peer_addr):
            self._send_json(403, {"error": "Access restricted to local network."})
            return False

        trusted_networks = _load_trusted_proxy_networks()
        if _address_in_networks(peer_addr, trusted_networks):
            forwarded_addresses, valid = self._get_forwarded_client_addresses(trusted_networks)
            if not valid or any(not _is_local_address(addr) for addr in forwarded_addresses):
                self._send_json(403, {"error": "Access restricted to local network."})
                return False
        return True

    def _check_write_access(self) -> bool:
        """Require local-network access plus, when configured, a valid X-Api-Key."""
        if not self._check_local_access():
            return False
        expected = _load_write_token()
        if not expected:
            return True
        provided = self.headers.get("X-Api-Key")
        if provided is None or not hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            self._send_json(401, {"error": "Missing or invalid API key."})
            return False
        return True

    def _parse_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length header."})
            return None
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(400, {"error": f"Request body must be between 1 and {MAX_BODY_BYTES} bytes."})
            return None

        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        content_type = self.headers.get("Content-Type", "").lower()
        if "application/x-www-form-urlencoded" in content_type:
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=False)
            return {k: v[0] for k, v in parsed.items()}

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Invalid JSON payload."})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object."})
            return None
        return data

    def do_OPTIONS(self) -> None:
        if not self._check_local_access():
            return
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def _parse_log_query(self) -> dict | None:
        """Parse and validate pagination/filter query params for log listing."""
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

        def first(name: str, default: str = "") -> str:
            return query.get(name, [default])[0]

        try:
            page = int(first("page", "1") or "1")
        except ValueError:
            self._send_json(400, {"error": "Invalid 'page' parameter."})
            return None
        if page < 1:
            page = 1

        raw_page_size = first("page_size", str(DEFAULT_PAGE_SIZE)) or str(DEFAULT_PAGE_SIZE)
        try:
            page_size = int(raw_page_size)
        except ValueError:
            self._send_json(400, {"error": "Invalid 'page_size' parameter."})
            return None
        if page_size < 1 or page_size > MAX_PAGE_SIZE:
            self._send_json(400, {"error": f"'page_size' must be between 1 and {MAX_PAGE_SIZE}."})
            return None

        include_categories = _normalize_categories(
            query.get("include", []) + query.get("category", [])
        )
        exclude_categories = _normalize_categories(query.get("exclude", []))

        date_from = _parse_date(first("from", ""))
        if date_from is None:
            self._send_json(400, {"error": "Invalid 'from' date; expected YYYY-MM-DD."})
            return None
        date_to = _parse_date(first("to", ""))
        if date_to is None:
            self._send_json(400, {"error": "Invalid 'to' date; expected YYYY-MM-DD."})
            return None

        search = (first("q", "") or first("search", "")).strip()[:200]
        prompt_id = first("prompt_id", "").strip()[:64]

        sort = (first("sort", DEFAULT_SORT) or DEFAULT_SORT).strip().lower()
        if sort not in LOG_SORT_FIELDS:
            self._send_json(
                400,
                {
                    "error": "Invalid 'sort' parameter; expected one of: "
                    + ", ".join(LOG_SORT_FIELDS)
                    + "."
                },
            )
            return None
        order = (first("order", DEFAULT_ORDER) or DEFAULT_ORDER).strip().lower()
        if order not in LOG_SORT_ORDERS:
            self._send_json(
                400,
                {"error": "Invalid 'order' parameter; expected 'asc' or 'desc'."},
            )
            return None

        return {
            "page": page,
            "page_size": page_size,
            "include_categories": include_categories,
            "exclude_categories": exclude_categories,
            "date_from": date_from,
            "date_to": date_to,
            "search": search,
            "prompt_id": prompt_id,
            "sort": sort,
            "order": order,
        }

    def do_GET(self) -> None:
        if not self._check_local_access():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            if _es_ping():
                self._send_json(200, {"status": "ok", "elasticsearch": "ok"})
            else:
                self._send_json(503, {"status": "unavailable", "elasticsearch": "unreachable"})
            return
        if path == "/api/version":
            try:
                version = _get_logs_version()
            except ElasticsearchError as exc:
                self._send_json(500, {"error": str(exc)})
                return
            self._send_json(200, {"version": version})
            return
        if path == "/api/logs":
            params = self._parse_log_query()
            if params is None:
                return
            try:
                categories = _load_categories()
                version = _get_logs_version()
                payload = _build_logs_payload(
                    categories,
                    version,
                    page=params["page"],
                    page_size=params["page_size"],
                    include_categories=params["include_categories"],
                    exclude_categories=params["exclude_categories"],
                    date_from=params["date_from"],
                    date_to=params["date_to"],
                    search=params["search"],
                    prompt_id=params["prompt_id"],
                    sort=params["sort"],
                    order=params["order"],
                )
            except ElasticsearchError as exc:
                self._send_json(500, {"error": str(exc)})
                return
            self._send_json(200, payload)
            return
        if path == "/api/categories":
            try:
                categories = _load_categories()
            except ElasticsearchError as exc:
                self._send_json(500, {"error": str(exc)})
                return
            self._send_json(200, {"categories": categories})
            return
        if path == "/api/branches":
            if not _deploy_configured():
                self._send_json(200, {"configured": False, "branches": [],
                                      "current_branch": "", "current_sha": "",
                                      "error": "Deploy not configured."})
                return
            try:
                current, sha, branches = _list_deploy_branches()
            except DeployError as exc:
                self._send_json(502, {"error": str(exc)})
                return
            self._send_json(200, {"configured": True, "branches": branches,
                                  "current_branch": current, "current_sha": sha})
            return
        if path == "/api/deploy":
            with _DEPLOY_LOCK:
                status = dict(_LAST_DEPLOY)
            self._send_json(200, {"configured": _deploy_configured(), **status})
            return
        if path in ("/", "/log.html"):
            try:
                with open(LOG_HTML_PATH, "r", encoding="utf-8") as fh:
                    content = fh.read()
            except OSError:
                self._send_html(404, "<h1>Not found</h1>")
                return
            self._send_html(200, content)
            return
        if path.startswith("/logs/") and path.endswith(".html"):
            name = urllib.parse.unquote(path[len("/logs/"):])
            if name.startswith(".") or not re.fullmatch(r"[A-Za-z0-9._-]+\.html", name):
                self._send_html(404, "<h1>Not found</h1>")
                return
            file_path = os.path.join(UPLOAD_DIR, name)
            try:
                with open(file_path, "r", encoding="utf-8") as fh:
                    content = fh.read()
            except OSError:
                self._send_html(404, "<h1>Not found</h1>")
                return
            self._send_html(200, content)
            return
        self._send_json(404, {"error": "Not found."})

    def _handle_upload(self) -> None:
        """Accept a Markdown upload, save .md + rendered .html, and log its link."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length header."})
            return
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            self._send_json(400, {"error": f"Upload body must be between 1 and {MAX_UPLOAD_BYTES} bytes."})
            return

        content_type = self.headers.get("Content-Type", "")
        ctype = content_type.split(";", 1)[0].strip().lower()
        raw = self.rfile.read(length)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        q_filename = query.get("filename", [""])[0]
        q_author = query.get("author", [""])[0]

        filename = "upload.md"
        md_text = ""
        author = ""
        title = ""

        if ctype == "multipart/form-data":
            self._send_json(
                415,
                {
                    "error": "multipart/form-data is not supported; "
                    "send application/json or a raw Markdown body."
                },
            )
            return
        if ctype == "application/json":
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Invalid JSON payload."})
                return
            if not isinstance(data, dict):
                self._send_json(400, {"error": "JSON body must be an object."})
                return
            md_text = str(data.get("content") or data.get("markdown") or data.get("message") or "")
            filename = str(data.get("filename") or data.get("name") or filename)
            author = str(data.get("author") or "")
            title = str(data.get("title") or "")
        else:
            md_text = raw.decode("utf-8", errors="replace")
            filename = q_filename or self.headers.get("X-Filename") or filename

        if q_filename and filename == "upload.md":
            filename = q_filename
        if q_author:
            author = q_author

        if not md_text.strip():
            self._send_json(400, {"error": "Markdown content is required."})
            return

        base_name = os.path.basename(filename.replace("\\", "/"))
        if "." in base_name and not base_name.lower().endswith((".md", ".markdown")):
            self._send_json(400, {"error": "Only .md files are supported."})
            return

        slug = _sanitize_upload_name(filename)
        md_filename = slug + ".md"
        html_filename = slug + ".html"
        doc_title = title.strip()[:120] or md_filename
        html_document = _render_upload_html(doc_title, render_markdown(md_text))

        entry = {
            "id": uuid.uuid4().hex[:12],
            "timestamp": _format_utc_timestamp(),
            "badge": "Upload",
            "author": author.strip()[:50] or "upload",
            "title": f"Uploaded {md_filename}",
            "message": "",
        }
        link_path = f"/logs/{html_filename}"
        link = _public_base_url(self.headers) + link_path
        entry["message"] = f"Uploaded **{md_filename}** \u2014 [logs/{html_filename}]({link})"

        try:
            with _LOCK:
                os.makedirs(UPLOAD_DIR, exist_ok=True)
                md_path = os.path.join(UPLOAD_DIR, md_filename)
                md_tmp = md_path + ".tmp"
                with open(md_tmp, "w", encoding="utf-8") as fh:
                    fh.write(md_text)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(md_tmp, md_path)

                html_path = os.path.join(UPLOAD_DIR, html_filename)
                html_tmp = html_path + ".tmp"
                with open(html_tmp, "w", encoding="utf-8") as fh:
                    fh.write(html_document)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(html_tmp, html_path)

                _insert_entry(entry)
                _invalidate_caches()
        except (OSError, ElasticsearchError) as exc:
            self._send_json(500, {"error": f"Failed to save upload: {exc}"})
            return

        try:
            categories = _load_categories()
            version = _get_logs_version()
        except ElasticsearchError as exc:
            self._send_json(500, {"error": f"Failed to save upload: {exc}"})
            return

        self._send_json(
            201,
            {
                "filename": md_filename,
                "html_filename": html_filename,
                "url": link_path,
                "link": link,
                "title": doc_title,
                "entry": _serialize_entry(entry),
                "categories": categories,
                "version": version,
            },
        )

    def do_POST(self) -> None:
        if not self._check_write_access():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/upload":
            self._handle_upload()
            return
        if path == "/api/deploy":
            if not _deploy_configured():
                self._send_json(503, {"error": "Deploy is not configured. See AGENT.md for host setup."})
                return
            payload = self._parse_body()
            if payload is None:
                return
            branch = str(payload.get("branch", "")).strip()
            if not _valid_branch(branch):
                self._send_json(400, {"error": "Invalid branch name."})
                return
            with _DEPLOY_LOCK:
                if _LAST_DEPLOY.get("status") == "running":
                    self._send_json(409, {"error": "A deployment is already in progress."})
                    return
                _LAST_DEPLOY.clear()
                _LAST_DEPLOY.update({"branch": branch, "status": "running",
                                     "error": "", "output": "", "at": time.time()})
            threading.Thread(target=_deploy_worker, args=(branch,), daemon=True).start()
            self._send_json(202, {"status": "started", "branch": branch})
            return
        if path == "/api/preview":
            payload = self._parse_body()
            if payload is None:
                return
            markdown_text = str(payload.get("message", ""))[:MAX_MESSAGE_CHARS]
            self._send_json(200, {"html": render_markdown(markdown_text)})
            return
        if path != "/api/logs":
            self._send_json(404, {"error": "Not found."})
            return

        payload = self._parse_body()
        if payload is None:
            return

        title = str(payload.get("title", "")).strip()[:120]
        message = str(payload.get("message", "")).strip()[:MAX_MESSAGE_CHARS]
        raw_badge = payload.get("badge") if payload.get("badge") is not None else payload.get("category", "Note")
        badge = (str(raw_badge).strip() or "Note")[:30]
        author = str(payload.get("author", "")).strip()[:50]
        prompt_id = str(payload.get("prompt_id", "")).strip()[:64]

        if not title or not message:
            self._send_json(400, {"error": "Both 'title' and 'message' are required."})
            return

        entry = {
            "id": uuid.uuid4().hex[:12],
            "timestamp": _format_utc_timestamp(),
            "badge": badge,
            "author": author,
            "title": title,
            "message": message,
        }
        if prompt_id:
            entry["prompt_id"] = prompt_id

        try:
            with _LOCK:
                _insert_entry(entry)
                _invalidate_caches()
        except ElasticsearchError as exc:
            self._send_json(500, {"error": str(exc)})
            return

        try:
            categories = _load_categories()
            version = _get_logs_version()
            payload = _build_logs_payload(categories, version)
        except ElasticsearchError as exc:
            self._send_json(500, {"error": str(exc)})
            return

        payload["entry"] = _serialize_entry(entry)
        self._send_json(201, payload)

    def do_DELETE(self) -> None:
        if not self._check_write_access():
            return
        path = urllib.parse.urlparse(self.path).path
        prefix = "/api/logs/"
        if not path.startswith(prefix):
            self._send_json(404, {"error": "Not found."})
            return

        entry_id = urllib.parse.unquote(path[len(prefix):]).strip()
        if not entry_id:
            self._send_json(400, {"error": "Missing entry id."})
            return

        try:
            with _LOCK:
                deleted = _delete_entry(entry_id)
                if deleted:
                    _invalidate_caches()
        except ElasticsearchError as exc:
            self._send_json(500, {"error": str(exc)})
            return
        if not deleted:
            self._send_json(404, {"error": "Log entry not found."})
            return

        try:
            categories = _load_categories()
            version = _get_logs_version()
            payload = _build_logs_payload(categories, version)
        except ElasticsearchError as exc:
            self._send_json(500, {"error": str(exc)})
            return

        self._send_json(200, payload)


class LogHTTPServer(ThreadingHTTPServer):
    """HTTP server that waits for in-flight request threads on shutdown."""

    daemon_threads = False
    block_on_close = True


def _install_signal_handlers(server: LogHTTPServer) -> None:
    """Install SIGTERM/SIGINT handlers that stop the server cleanly."""
    shutting_down = threading.Event()

    def _handle_signal(signum, _frame) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        name = signal.Signals(signum).name
        print(f"received {name}, shutting down", flush=True)
        # shutdown() waits for serve_forever() to exit, so it cannot run on the
        # signal handler's thread (the same thread running serve_forever()).
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)


def main() -> None:
    """Initialize Elasticsearch storage and start the HTTP server."""
    for attempt in range(60):
        try:
            _sync_storage()
            break
        except ElasticsearchError as exc:
            if attempt == 59:
                raise
            print(f"waiting for Elasticsearch: {exc}", flush=True)
            time.sleep(2)
    server = LogHTTPServer(("0.0.0.0", PORT), LogRequestHandler)
    _install_signal_handlers(server)
    print(f"log-api listening on 0.0.0.0:{PORT}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        print("log-api stopped", flush=True)


if __name__ == "__main__":
    main()
