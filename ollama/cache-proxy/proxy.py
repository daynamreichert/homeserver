#!/usr/bin/env python3
"""Optional caching proxy for Ollama.

The proxy is intentionally dependency-free (Python standard library only) so it
can run inside the stock ``python:3.12-alpine`` image.  It implements two cache
layers backed by Redis:

* exact: canonical request hash -> cached response
* semantic: lightweight feature-hashing embedding -> cosine similarity lookup

Default behaviour is fail-open: if Redis is unavailable or any cache operation
fails, the request is forwarded to Ollama unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

CACHE_PREFIX = "ollama:cache:v1"
SEM_INDEX_KEY = f"{CACHE_PREFIX}:sem:index"
ENTRY_ORDER_KEY = f"{CACHE_PREFIX}:entries"

DEFAULT_ROUTES = ("/api/chat", "/api/generate", "/v1/chat/completions")
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed >= minimum else default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_csv(name: str, default: Sequence[str]) -> Tuple[str, ...]:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return tuple(default)
    return tuple(item.strip() for item in value.split(",") if item.strip())


@dataclass
class Settings:
    enabled: bool = False
    upstream_url: str = "http://ollama:11434"
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    redis_url: str = "redis://redis:6379/0"
    redis_password: str = ""
    redis_timeout: float = 2.0
    modes: Tuple[str, ...] = ("exact", "semantic")
    ttl_seconds: int = 3600
    max_entries: int = 256
    semantic_threshold: float = 0.92
    embed_dim: int = 256
    require_deterministic: bool = True
    allow_non_deterministic: bool = False
    deterministic_max_temp: float = 0.05
    max_prompt_chars: int = 32000
    max_response_bytes: int = 524288
    routes: Tuple[str, ...] = DEFAULT_ROUTES
    models: Tuple[str, ...] = ()
    upstream_timeout: float = 600.0

    @property
    def exact_enabled(self) -> bool:
        return "exact" in self.modes

    @property
    def semantic_enabled(self) -> bool:
        return "semantic" in self.modes

    @classmethod
    def from_env(cls) -> "Settings":
        modes = tuple(
            mode.lower()
            for mode in _env_csv("OLLAMA_CACHE_MODES", ("exact", "semantic"))
            if mode.lower() in {"exact", "semantic"}
        )
        if not modes:
            modes = ("exact",)
        threshold = _env_float("OLLAMA_CACHE_SEMANTIC_THRESHOLD", 0.92)
        threshold = min(1.0, max(0.0, threshold))
        return cls(
            enabled=_env_bool("OLLAMA_CACHE_ENABLE", False),
            upstream_url=os.environ.get("OLLAMA_UPSTREAM_URL", "http://ollama:11434"),
            listen_host=os.environ.get("OLLAMA_CACHE_LISTEN_HOST", "0.0.0.0"),
            listen_port=_env_int("OLLAMA_CACHE_LISTEN_PORT", 8080),
            redis_url=os.environ.get(
                "OLLAMA_CACHE_REDIS_URL", "redis://redis:6379/0"
            ),
            redis_password=os.environ.get("OLLAMA_CACHE_REDIS_PASSWORD", ""),
            redis_timeout=_env_float("OLLAMA_CACHE_REDIS_TIMEOUT", 2.0),
            modes=modes,
            ttl_seconds=_env_int("OLLAMA_CACHE_TTL_SECONDS", 3600),
            max_entries=_env_int("OLLAMA_CACHE_MAX_ENTRIES", 256),
            semantic_threshold=threshold,
            embed_dim=_env_int("OLLAMA_CACHE_EMBED_DIM", 256, minimum=16),
            require_deterministic=_env_bool(
                "OLLAMA_CACHE_REQUIRE_DETERMINISTIC", True
            ),
            allow_non_deterministic=_env_bool(
                "OLLAMA_CACHE_ALLOW_NON_DETERMINISTIC", False
            ),
            deterministic_max_temp=_env_float(
                "OLLAMA_CACHE_DETERMINISTIC_MAX_TEMP", 0.05
            ),
            max_prompt_chars=_env_int("OLLAMA_CACHE_MAX_PROMPT_CHARS", 32000),
            max_response_bytes=_env_int("OLLAMA_CACHE_MAX_RESPONSE_BYTES", 524288),
            routes=tuple(
                route.strip()
                for route in _env_csv("OLLAMA_CACHE_ROUTES", DEFAULT_ROUTES)
                if route.strip()
            ),
            models=_env_csv("OLLAMA_CACHE_MODELS", ()),
            upstream_timeout=_env_float("OLLAMA_UPSTREAM_TIMEOUT", 600.0),
        )


# ---------------------------------------------------------------------------
# Minimal Redis RESP client (stdlib only)
# ---------------------------------------------------------------------------


class RedisError(RuntimeError):
    pass


class RedisClient:
    """Tiny Redis client supporting the handful of commands the cache needs."""

    def __init__(self, url: str, password: str = "", timeout: float = 2.0):
        parsed = urlsplit(url)
        self.host = parsed.hostname or "redis"
        self.port = parsed.port or 6379
        path = (parsed.path or "/0").strip("/")
        try:
            self.db = int(path or "0")
        except ValueError:
            self.db = 0
        self.username = parsed.username
        self.password = password or parsed.password or ""
        self.timeout = timeout

    @staticmethod
    def _encode(*args: Any) -> bytes:
        parts = [f"*{len(args)}\r\n".encode("ascii")]
        for arg in args:
            if isinstance(arg, bytes):
                raw = arg
            else:
                raw = str(arg).encode("utf-8")
            parts.append(f"${len(raw)}\r\n".encode("ascii"))
            parts.append(raw)
            parts.append(b"\r\n")
        return b"".join(parts)

    @staticmethod
    def _read_line(stream: Any) -> bytes:
        line = stream.readline()
        if not line:
            raise RedisError("redis connection closed")
        return line.rstrip(b"\r\n")

    def _read_reply(self, stream: Any) -> Any:
        line = self._read_line(stream)
        if not line:
            raise RedisError("empty redis reply")
        prefix, rest = line[:1], line[1:]
        if prefix == b"+":
            return rest.decode("utf-8", errors="replace")
        if prefix == b"-":
            raise RedisError(rest.decode("utf-8", errors="replace"))
        if prefix == b":":
            return int(rest)
        if prefix == b"$":
            length = int(rest)
            if length == -1:
                return None
            data = stream.read(length)
            stream.read(2)
            return data
        if prefix == b"*":
            length = int(rest)
            if length == -1:
                return None
            return [self._read_reply(stream) for _ in range(length)]
        raise RedisError(f"unknown redis reply prefix: {prefix!r}")

    def execute(self, *args: Any) -> Any:
        with socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        ) as sock:
            sock.settimeout(self.timeout)
            stream = sock.makefile("rb")
            try:
                if self.password:
                    if self.username:
                        sock.sendall(
                            self._encode("AUTH", self.username, self.password)
                        )
                    else:
                        sock.sendall(self._encode("AUTH", self.password))
                    self._read_reply(stream)
                if self.db:
                    sock.sendall(self._encode("SELECT", self.db))
                    self._read_reply(stream)
                sock.sendall(self._encode(*args))
                return self._read_reply(stream)
            finally:
                stream.close()

    @staticmethod
    def _text(value: Any) -> Any:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value

    def ping(self) -> bool:
        return self._text(self.execute("PING")) == "PONG"

    def get(self, key: str) -> Optional[str]:
        value = self.execute("GET", key)
        return None if value is None else str(self._text(value))

    def set(self, key: str, value: str, ex: Optional[int] = None) -> Any:
        if ex is not None:
            return self.execute("SET", key, value, "EX", int(ex))
        return self.execute("SET", key, value)

    def delete(self, *keys: str) -> Any:
        if not keys:
            return 0
        return self.execute("DEL", *keys)

    def hset(self, key: str, field: str, value: str) -> Any:
        return self.execute("HSET", key, field, value)

    def hdel(self, key: str, *fields: str) -> Any:
        if not fields:
            return 0
        return self.execute("HDEL", key, *fields)

    def hgetall(self, key: str) -> Dict[str, str]:
        raw = self.execute("HGETALL", key) or []
        result: Dict[str, str] = {}
        for index in range(0, len(raw) - 1, 2):
            result[str(self._text(raw[index]))] = str(
                self._text(raw[index + 1])
            )
        return result

    def zadd(self, key: str, score: float, member: str) -> Any:
        return self.execute("ZADD", key, repr(float(score)), member)

    def zcard(self, key: str) -> int:
        return int(self.execute("ZCARD", key))

    def zpopmin(self, key: str, count: int = 1) -> List[Tuple[str, float]]:
        raw = self.execute("ZPOPMIN", key, count) or []
        result: List[Tuple[str, float]] = []
        for index in range(0, len(raw) - 1, 2):
            result.append(
                (str(self._text(raw[index])), float(self._text(raw[index + 1])))
            )
        return result

    def zrem(self, key: str, *members: str) -> Any:
        if not members:
            return 0
        return self.execute("ZREM", key, *members)

    def info(self, section: Optional[str] = None) -> str:
        raw = self.execute("INFO", section) if section else self.execute("INFO")
        return str(self._text(raw))


# ---------------------------------------------------------------------------
# Embeddings / similarity
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    return " ".join(text.lower().split())


def _feature_hash(feature: str, dim: int) -> Tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    index = value % dim
    sign = 1.0 if (value >> 63) == 0 else -1.0
    return index, sign


def embed_text(text: str, dim: int = 256) -> List[float]:
    """Deterministic feature-hashing embedding.

    Uses word unigrams and bigrams hashed into ``dim`` signed buckets.  This is
    not a neural embedding model; it requires no extra model RAM and is good at
    finding repeated/near-duplicate prompts and tool payloads.
    """

    vector = [0.0] * dim
    tokens = _TOKEN_RE.findall(normalize_text(text))
    if not tokens:
        return vector
    for token in tokens:
        index, sign = _feature_hash("w:" + token, dim)
        vector[index] += sign
    for left, right in zip(tokens, tokens[1:]):
        index, sign = _feature_hash("b:" + left + "\0" + right, dim)
        vector[index] += 0.5 * sign
    norm = math.sqrt(math.fsum(value * value for value in vector))
    if norm == 0:
        return vector
    return [round(value / norm, 6) for value in vector]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        return 0.0
    return math.fsum(a * b for a, b in zip(left, right))


# ---------------------------------------------------------------------------
# Request parsing / cacheability
# ---------------------------------------------------------------------------


@dataclass
class ParsedRequest:
    route: str
    path: str
    model: str
    stream: bool
    prompt_text: str
    system_text: str
    temperature: Optional[float]
    exact_hash: str
    scope_hash: str
    tools: bool = False
    body: Dict[str, Any] = field(default_factory=dict)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif part.get("type") not in (None, "text"):
                    parts.append(_canonical_json(part))
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _split_messages(messages: Any) -> Tuple[str, str]:
    system_parts: List[str] = []
    turn_parts: List[str] = []
    if not isinstance(messages, list):
        return "", ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = _content_to_text(message.get("content"))
        if role in {"system", "developer"}:
            system_parts.append(content)
            continue
        if content:
            turn_parts.append(f"{role}: {content}")
        elif message.get("tool_calls"):
            turn_parts.append(
                f"{role} tool_calls: {_canonical_json(message.get('tool_calls'))}"
            )
    return "\n".join(system_parts), "\n".join(turn_parts)


def _number_or_none(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_request(path: str, body: Dict[str, Any]) -> Optional[ParsedRequest]:
    if not isinstance(body, dict):
        return None
    route_path = path.split("?", 1)[0].rstrip("/") or "/"
    model = str(body.get("model") or "")
    if route_path == "/api/chat":
        route = "ollama_chat"
        stream_default = True
        system_text, prompt_text = _split_messages(body.get("messages"))
        options = body.get("options") if isinstance(body.get("options"), dict) else {}
        temperature = _number_or_none(options.get("temperature"))
        prompt_key = "messages"
    elif route_path == "/api/generate":
        route = "ollama_generate"
        stream_default = True
        system_text = str(body.get("system") or "")
        prompt = body.get("prompt")
        prompt_text = prompt if isinstance(prompt, str) else _content_to_text(prompt)
        options = body.get("options") if isinstance(body.get("options"), dict) else {}
        temperature = _number_or_none(options.get("temperature"))
        prompt_key = "prompt"
    elif route_path == "/v1/chat/completions":
        route = "openai_chat"
        stream_default = False
        system_text, prompt_text = _split_messages(body.get("messages"))
        temperature = _number_or_none(body.get("temperature"))
        prompt_key = "messages"
    else:
        return None

    if not prompt_text.strip():
        prompt_text = system_text
    if not prompt_text.strip():
        return None
    if not model:
        return None

    canonical_body = {
        key: value
        for key, value in body.items()
        if key not in {"stream", "stream_options"}
    }
    exact_hash = _sha256(
        _canonical_json({"route": route, "body": canonical_body})
    )

    scope_body = {
        key: value
        for key, value in canonical_body.items()
        if key not in {prompt_key, "model"}
    }
    scope_hash = _sha256(
        _canonical_json(
            {
                "route": route,
                "model": model,
                "system": _sha256(system_text),
                "body": scope_body,
            }
        )
    )

    stream = bool(body.get("stream", stream_default))
    tools = bool(body.get("tools"))
    return ParsedRequest(
        route=route,
        path=path,
        model=model,
        stream=stream,
        prompt_text=prompt_text,
        system_text=system_text,
        temperature=temperature,
        exact_hash=exact_hash,
        scope_hash=scope_hash,
        tools=tools,
        body=body,
    )


def is_cacheable(parsed: ParsedRequest, settings: Settings) -> bool:
    if not settings.enabled:
        return False
    if parsed.path.split("?", 1)[0].rstrip("/") not in {
        route.rstrip("/") for route in settings.routes
    }:
        return False
    if settings.models and parsed.model not in settings.models:
        return False
    if len(parsed.prompt_text) > settings.max_prompt_chars:
        return False
    if settings.allow_non_deterministic or not settings.require_deterministic:
        return True
    if parsed.temperature is None:
        return False
    return parsed.temperature <= settings.deterministic_max_temp


# ---------------------------------------------------------------------------
# Cache storage
# ---------------------------------------------------------------------------


class CacheStore:
    def __init__(self, redis: Any, max_entries: int = 256):
        self.redis = redis
        self.max_entries = max_entries

    @staticmethod
    def _exact_key(exact_hash: str) -> str:
        return f"{CACHE_PREFIX}:exact:{exact_hash}"

    @staticmethod
    def _entry_key(entry_id: str) -> str:
        return f"{CACHE_PREFIX}:entry:{entry_id}"

    @staticmethod
    def _encode(value: Dict[str, Any]) -> str:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _decode(value: Optional[str]) -> Optional[Dict[str, Any]]:
        if not value:
            return None
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None

    def ping(self) -> bool:
        return bool(self.redis.ping())

    def get_entry(self, entry_id: str) -> Optional[Dict[str, Any]]:
        raw = self._decode(self.redis.get(self._entry_key(entry_id)))
        if raw is None:
            return None
        if float(raw.get("expires_at", 0)) < time.time():
            self._cleanup_entry(entry_id)
            return None
        return raw

    def get_exact(self, exact_hash: str) -> Optional[Dict[str, Any]]:
        entry_id = self.redis.get(self._exact_key(exact_hash))
        if not entry_id:
            return None
        entry = self.get_entry(str(entry_id))
        if entry is None:
            self.redis.delete(self._exact_key(exact_hash))
        return entry

    def find_semantic(
        self,
        scope: str,
        embedding: Sequence[float],
        threshold: float,
    ) -> Optional[Tuple[Dict[str, Any], float]]:
        index = self.redis.hgetall(SEM_INDEX_KEY)
        now = time.time()
        best_id: Optional[str] = None
        best_score = -1.0
        stale: List[str] = []
        for entry_id, raw_meta in index.items():
            try:
                meta = json.loads(raw_meta)
            except (TypeError, ValueError):
                stale.append(entry_id)
                continue
            if meta.get("scope") != scope:
                continue
            if float(meta.get("expires_at", 0)) < now:
                stale.append(entry_id)
                continue
            candidate = meta.get("embedding") or []
            score = cosine_similarity(embedding, candidate)
            if score >= threshold and score > best_score:
                best_id = entry_id
                best_score = score
        if stale:
            try:
                self.redis.hdel(SEM_INDEX_KEY, *stale)
                self.redis.zrem(ENTRY_ORDER_KEY, *stale)
                self.redis.delete(
                    *(self._entry_key(entry_id) for entry_id in stale)
                )
            except Exception:
                pass
        if best_id is None:
            return None
        entry = self.get_entry(best_id)
        if entry is None:
            return None
        return entry, best_score

    def store_entry(
        self,
        entry: Dict[str, Any],
        exact_hash: str,
        ttl_seconds: int,
        semantic_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = time.time()
        entry_id = exact_hash
        expires_at = now + ttl_seconds
        entry = dict(entry)
        entry["id"] = entry_id
        entry["exact_hash"] = exact_hash
        entry["expires_at"] = expires_at
        encoded = self._encode(entry)
        self.redis.set(self._exact_key(exact_hash), entry_id, ex=ttl_seconds)
        self.redis.set(self._entry_key(entry_id), encoded, ex=ttl_seconds)
        self.redis.zadd(ENTRY_ORDER_KEY, now, entry_id)
        if semantic_meta is not None:
            meta = dict(semantic_meta)
            meta["scope"] = semantic_meta["scope"]
            meta["embedding"] = list(meta.get("embedding") or [])
            meta["expires_at"] = expires_at
            meta["created_at"] = now
            self.redis.hset(SEM_INDEX_KEY, entry_id, self._encode(meta))
        self._prune()

    def _prune(self) -> None:
        while self.redis.zcard(ENTRY_ORDER_KEY) > self.max_entries:
            popped = self.redis.zpopmin(ENTRY_ORDER_KEY, 1)
            if not popped:
                break
            old_id, _ = popped[0]
            old_entry = self._decode(self.redis.get(self._entry_key(old_id)))
            if old_entry and old_entry.get("exact_hash"):
                self.redis.delete(self._exact_key(str(old_entry["exact_hash"])))
            self.redis.hdel(SEM_INDEX_KEY, old_id)
            self.redis.delete(self._entry_key(old_id))

    def _cleanup_entry(self, entry_id: str) -> None:
        raw = self._decode(self.redis.get(self._entry_key(entry_id)))
        if raw and raw.get("exact_hash"):
            self.redis.delete(self._exact_key(str(raw["exact_hash"])))
        self.redis.hdel(SEM_INDEX_KEY, entry_id)
        self.redis.zrem(ENTRY_ORDER_KEY, entry_id)
        self.redis.delete(self._entry_key(entry_id))


# ---------------------------------------------------------------------------
# Response parsing / synthesis
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def default_content_type(route: str, stream: bool) -> str:
    if route == "openai_chat":
        return "text/event-stream" if stream else "application/json"
    return "application/x-ndjson" if stream else "application/json"


def extract_response(
    route: str,
    is_stream: bool,
    body: bytes,
    model_hint: str = "",
) -> Optional[Dict[str, Any]]:
    if not body:
        return None
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None

    if is_stream:
        text_parts: List[str] = []
        has_tool_calls = False
        done_meta: Dict[str, Any] = {}
        openai_meta: Dict[str, Any] = {}
        model = model_hint

        if route in {"ollama_chat", "ollama_generate"}:
            parsed_any = False
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    return None
                if not isinstance(obj, dict) or obj.get("error"):
                    return None
                parsed_any = True
                if obj.get("model"):
                    model = str(obj["model"])
                if route == "ollama_chat":
                    message = obj.get("message") or {}
                    if message.get("tool_calls"):
                        has_tool_calls = True
                    content = message.get("content")
                    if isinstance(content, str):
                        text_parts.append(content)
                else:
                    content = obj.get("response")
                    if isinstance(content, str):
                        text_parts.append(content)
                if obj.get("done") is True:
                    done_meta = {
                        key: value
                        for key, value in obj.items()
                        if key not in {"message", "response", "model", "created_at"}
                    }
            if not parsed_any or not done_meta.get("done"):
                return None
        else:
            saw_data = False
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    saw_data = True
                    continue
                try:
                    obj = json.loads(data)
                except ValueError:
                    return None
                if not isinstance(obj, dict) or obj.get("error"):
                    return None
                saw_data = True
                if obj.get("id"):
                    openai_meta["id"] = obj["id"]
                if "created" in obj:
                    openai_meta["created"] = obj["created"]
                if obj.get("model"):
                    openai_meta["model"] = obj["model"]
                    model = str(obj["model"])
                if obj.get("usage"):
                    openai_meta["usage"] = obj["usage"]
                for choice in obj.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        text_parts.append(delta["content"])
                    if delta.get("tool_calls"):
                        has_tool_calls = True
                    if choice.get("finish_reason"):
                        openai_meta["finish_reason"] = choice["finish_reason"]
            if not saw_data:
                return None
        return {
            "text": "".join(text_parts),
            "has_tool_calls": has_tool_calls,
            "done_meta": done_meta,
            "openai_meta": openai_meta,
            "model": model,
        }

    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("error"):
        return None

    if route == "ollama_chat":
        message = obj.get("message") or {}
        content = message.get("content")
        return {
            "text": content if isinstance(content, str) else "",
            "has_tool_calls": bool(message.get("tool_calls")),
            "done_meta": {
                key: value
                for key, value in obj.items()
                if key not in {"model", "created_at", "message"}
            },
            "openai_meta": {},
            "model": str(obj.get("model") or model_hint),
        }
    if route == "ollama_generate":
        content = obj.get("response")
        return {
            "text": content if isinstance(content, str) else "",
            "has_tool_calls": False,
            "done_meta": {
                key: value
                for key, value in obj.items()
                if key not in {"model", "created_at", "response"}
            },
            "openai_meta": {},
            "model": str(obj.get("model") or model_hint),
        }
    choices = obj.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message") or {}
    content = message.get("content")
    return {
        "text": content if isinstance(content, str) else "",
        "has_tool_calls": bool(message.get("tool_calls")),
        "done_meta": {},
        "openai_meta": {
            "id": obj.get("id"),
            "created": obj.get("created"),
            "model": obj.get("model"),
            "usage": obj.get("usage"),
            "finish_reason": choices[0].get("finish_reason"),
        },
        "model": str(obj.get("model") or model_hint),
    }


def render_cached_response(
    entry: Dict[str, Any], is_stream: bool
) -> Optional[Tuple[bytes, str]]:
    route = str(entry.get("route") or "")
    if entry.get("original_stream") == is_stream and entry.get("raw_body_b64"):
        try:
            raw = base64.b64decode(entry["raw_body_b64"])
        except Exception:
            raw = b""
        if raw:
            content_type = str(
                entry.get("content_type") or default_content_type(route, is_stream)
            )
            return raw, content_type

    if entry.get("has_tool_calls"):
        return None

    text = str(entry.get("text") or "")
    model = str(entry.get("model") or "")
    done_meta = dict(entry.get("done_meta") or {})
    done_meta.pop("done", None)
    openai_meta = dict(entry.get("openai_meta") or {})

    if route in {"ollama_chat", "ollama_generate"}:
        created_at = _utc_now_iso()
        if not is_stream:
            if route == "ollama_chat":
                payload = {
                    **done_meta,
                    "model": model,
                    "created_at": created_at,
                    "message": {"role": "assistant", "content": text},
                    "done": True,
                }
            else:
                payload = {
                    **done_meta,
                    "model": model,
                    "created_at": created_at,
                    "response": text,
                    "done": True,
                }
            return _canonical_json(payload).encode("utf-8"), "application/json"

        if route == "ollama_chat":
            first = {
                "model": model,
                "created_at": created_at,
                "message": {"role": "assistant", "content": text},
                "done": False,
            }
            last = {
                **done_meta,
                "model": model,
                "created_at": created_at,
                "message": {"role": "assistant", "content": ""},
                "done": True,
            }
        else:
            first = {
                "model": model,
                "created_at": created_at,
                "response": text,
                "done": False,
            }
            last = {
                **done_meta,
                "model": model,
                "created_at": created_at,
                "response": "",
                "done": True,
            }
        lines = _canonical_json(first) + "\n" + _canonical_json(last) + "\n"
        return lines.encode("utf-8"), "application/x-ndjson"

    if route != "openai_chat":
        return None
    completion_id = str(openai_meta.get("id") or "chatcmpl-cache")
    created = openai_meta.get("created")
    if not isinstance(created, (int, float)):
        created = int(time.time())
    model = str(openai_meta.get("model") or model)
    finish_reason = str(openai_meta.get("finish_reason") or "stop")
    usage = openai_meta.get("usage")
    if not is_stream:
        payload: Dict[str, Any] = {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": finish_reason,
                }
            ],
        }
        if usage:
            payload["usage"] = usage
        return _canonical_json(payload).encode("utf-8"), "application/json"

    first = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": None,
            }
        ],
    }
    last = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {"index": 0, "delta": {}, "finish_reason": finish_reason}
        ],
    }
    if usage:
        last["usage"] = usage
    chunks = (
        "data: "
        + _canonical_json(first)
        + "\n\ndata: "
        + _canonical_json(last)
        + "\n\ndata: [DONE]\n\n"
    )
    return chunks.encode("utf-8"), "text/event-stream"


def build_cache_entry(
    parsed: ParsedRequest,
    is_stream: bool,
    content_type: str,
    raw_body: bytes,
    extracted: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "version": 1,
        "route": parsed.route,
        "path": parsed.path,
        "model": extracted.get("model") or parsed.model,
        "text": extracted.get("text") or "",
        "has_tool_calls": bool(extracted.get("has_tool_calls")),
        "done_meta": extracted.get("done_meta") or {},
        "openai_meta": extracted.get("openai_meta") or {},
        "original_stream": bool(is_stream),
        "content_type": content_type or default_content_type(parsed.route, is_stream),
        "raw_body_b64": base64.b64encode(raw_body).decode("ascii"),
        "created_at": time.time(),
    }


# ---------------------------------------------------------------------------
# Proxy server
# ---------------------------------------------------------------------------


class Stats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Dict[str, int] = {
            "requests": 0,
            "cacheable_requests": 0,
            "bypass": 0,
            "exact_hits": 0,
            "semantic_hits": 0,
            "misses": 0,
            "stores": 0,
            "store_errors": 0,
            "lookup_errors": 0,
            "upstream_errors": 0,
        }

    def inc(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._counters)


class ProxyApplication:
    def __init__(
        self,
        settings: Settings,
        store: Optional[CacheStore] = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.stats = Stats()
        parsed = urlsplit(settings.upstream_url)
        self.upstream_host = parsed.hostname or "ollama"
        self.upstream_port = parsed.port or 11434
        self.upstream_scheme = parsed.scheme or "http"

    def stats_payload(self) -> Dict[str, Any]:
        counters = self.stats.snapshot()
        lookups = (
            counters.get("exact_hits", 0)
            + counters.get("semantic_hits", 0)
            + counters.get("misses", 0)
        )
        hits = counters.get("exact_hits", 0) + counters.get("semantic_hits", 0)
        redis_ok: Optional[bool] = None
        if self.settings.enabled and self.store is not None:
            try:
                redis_ok = self.store.ping()
            except Exception:
                redis_ok = False
        return {
            "enabled": self.settings.enabled,
            "modes": {
                "exact": self.settings.exact_enabled,
                "semantic": self.settings.semantic_enabled,
            },
            "ttl_seconds": self.settings.ttl_seconds,
            "max_entries": self.settings.max_entries,
            "semantic_threshold": self.settings.semantic_threshold,
            "embed_dim": self.settings.embed_dim,
            "require_deterministic": self.settings.require_deterministic,
            "allow_non_deterministic": self.settings.allow_non_deterministic,
            "redis_ok": redis_ok,
            "counters": counters,
            "lookup_total": lookups,
            "hits": hits,
            "hit_rate": round(hits / lookups, 4) if lookups else 0.0,
        }


class CacheProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ollama-cache-proxy/1.0"

    @property
    def app(self) -> ProxyApplication:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("OLLAMA_CACHE_QUIET", "").lower() in {
            "1",
            "true",
            "yes",
        }:
            return
        super().log_message(fmt, *args)

    # -- request/response helpers -----------------------------------------

    def _read_request_body(self) -> bytes:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            chunks: List[bytes] = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";", 1)[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return b""
        try:
            length = int(length_header)
        except ValueError:
            return b""
        return self.rfile.read(length) if length > 0 else b""

    @staticmethod
    def _filter_headers(headers: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
        result = []
        for key, value in headers:
            if key.lower() in HOP_BY_HOP_HEADERS:
                continue
            if key.lower() in {"content-length", "accept-encoding"}:
                continue
            result.append((key, value))
        return result

    def _send_bytes(
        self,
        status: int,
        headers: Sequence[Tuple[str, str]],
        body: bytes,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = _canonical_json(payload).encode("utf-8") + b"\n"
        self._send_bytes(
            status,
            [("Content-Type", "application/json")],
            body,
            extra_headers=extra_headers,
        )

    def _write_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _end_chunks(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _open_upstream(
        self, method: str, body: bytes
    ) -> Tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        headers: Dict[str, str] = {}
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in HOP_BY_HOP_HEADERS:
                continue
            if lower in {"host", "content-length", "accept-encoding"}:
                continue
            headers[key] = value
        headers["Host"] = f"{self.app.upstream_host}:{self.app.upstream_port}"
        headers["Accept-Encoding"] = "identity"
        if body or method in {"POST", "PUT", "PATCH"}:
            headers["Content-Length"] = str(len(body))
        connection = http.client.HTTPConnection(
            self.app.upstream_host,
            self.app.upstream_port,
            timeout=self.app.settings.upstream_timeout,
        )
        try:
            connection.request(method, self.path, body=body if body else None, headers=headers)
            response = connection.getresponse()
        except Exception:
            connection.close()
            raise
        return connection, response

    def _serve_passthrough(
        self,
        method: str,
        body: bytes,
        cache_header: Optional[str] = None,
    ) -> None:
        connection = None
        try:
            connection, response = self._open_upstream(method, body)
            headers = self._filter_headers(response.getheaders())
            if method == "HEAD":
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in HOP_BY_HOP_HEADERS:
                        self.send_header(key, value)
                if cache_header:
                    self.send_header("X-Ollama-Cache", cache_header)
                self.end_headers()
                return
            self.send_response(response.status)
            for key, value in headers:
                self.send_header(key, value)
            if cache_header:
                self.send_header("X-Ollama-Cache", cache_header)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                self._write_chunk(chunk)
            self._end_chunks()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            self.app.stats.inc("upstream_errors")
            try:
                self._send_json(
                    502, {"error": "upstream request failed"}
                )
            except Exception:
                self.close_connection = True
        finally:
            if connection is not None:
                connection.close()

    def _store_response(
        self,
        parsed: ParsedRequest,
        is_stream: bool,
        status: int,
        content_type: str,
        raw_body: bytes,
        embedding: Optional[List[float]],
    ) -> None:
        if status != 200:
            return
        if len(raw_body) > self.app.settings.max_response_bytes:
            return
        extracted = extract_response(
            parsed.route, is_stream, raw_body, model_hint=parsed.model
        )
        if extracted is None:
            return
        entry = build_cache_entry(
            parsed, is_stream, content_type, raw_body, extracted
        )
        semantic_meta = None
        if (
            self.app.settings.semantic_enabled
            and embedding is not None
            and not entry["has_tool_calls"]
            and entry["text"]
        ):
            semantic_meta = {
                "scope": parsed.scope_hash,
                "embedding": embedding,
            }
        if self.app.store is None:
            return
        try:
            self.app.store.store_entry(
                entry,
                parsed.exact_hash,
                self.app.settings.ttl_seconds,
                semantic_meta=semantic_meta,
            )
            self.app.stats.inc("stores")
        except Exception:
            self.app.stats.inc("store_errors")

    def _handle_cacheable(
        self, parsed: ParsedRequest, request_body: bytes
    ) -> None:
        settings = self.app.settings
        store = self.app.store
        embedding: Optional[List[float]] = None
        if settings.semantic_enabled:
            embedding = embed_text(parsed.prompt_text, settings.embed_dim)

        if store is not None and settings.exact_enabled:
            try:
                entry = store.get_exact(parsed.exact_hash)
            except Exception:
                self.app.stats.inc("lookup_errors")
                entry = None
            if entry is not None:
                rendered = render_cached_response(entry, parsed.stream)
                if rendered is not None:
                    body, content_type = rendered
                    self.app.stats.inc("exact_hits")
                    self._send_bytes(
                        200,
                        [("Content-Type", content_type)],
                        body,
                        extra_headers={
                            "X-Ollama-Cache": "hit",
                            "X-Ollama-Cache-Type": "exact",
                        },
                    )
                    return

        if store is not None and settings.semantic_enabled and embedding is not None:
            try:
                found = store.find_semantic(
                    parsed.scope_hash,
                    embedding,
                    settings.semantic_threshold,
                )
            except Exception:
                self.app.stats.inc("lookup_errors")
                found = None
            if found is not None:
                entry, similarity = found
                rendered = render_cached_response(entry, parsed.stream)
                if rendered is not None:
                    body, content_type = rendered
                    self.app.stats.inc("semantic_hits")
                    self._send_bytes(
                        200,
                        [("Content-Type", content_type)],
                        body,
                        extra_headers={
                            "X-Ollama-Cache": "hit",
                            "X-Ollama-Cache-Type": "semantic",
                            "X-Ollama-Cache-Similarity": f"{similarity:.4f}",
                        },
                    )
                    return

        self.app.stats.inc("misses")
        connection = None
        try:
            connection, response = self._open_upstream("POST", request_body)
            content_type = response.getheader("Content-Type") or default_content_type(
                parsed.route, parsed.stream
            )
            if parsed.stream:
                headers = self._filter_headers(response.getheaders())
                self.send_response(response.status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("X-Ollama-Cache", "miss")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                buffered = bytearray()
                too_large = False
                completed = True
                try:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        if (
                            not too_large
                            and len(buffered) + len(chunk)
                            > settings.max_response_bytes
                        ):
                            too_large = True
                            buffered = bytearray()
                        elif not too_large:
                            buffered.extend(chunk)
                        self._write_chunk(chunk)
                    self._end_chunks()
                except (BrokenPipeError, ConnectionResetError):
                    completed = False
                    self.close_connection = True
                if completed and not too_large:
                    self._store_response(
                        parsed,
                        True,
                        response.status,
                        content_type,
                        bytes(buffered),
                        embedding,
                    )
            else:
                raw = response.read()
                headers = self._filter_headers(response.getheaders())
                self._send_bytes(
                    response.status,
                    headers,
                    raw,
                    extra_headers={"X-Ollama-Cache": "miss"},
                )
                self._store_response(
                    parsed,
                    False,
                    response.status,
                    content_type,
                    raw,
                    embedding,
                )
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            self.app.stats.inc("upstream_errors")
            try:
                self._send_json(502, {"error": "upstream request failed"})
            except Exception:
                self.close_connection = True
        finally:
            if connection is not None:
                connection.close()

    # -- HTTP methods ------------------------------------------------------

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        self.app.stats.inc("requests")
        if path == "/cache/stats":
            self._send_json(200, self.app.stats_payload())
            return
        if path == "/healthz":
            payload = self.app.stats_payload()
            if not payload["enabled"]:
                self._send_json(200, {"status": "ok", "cache": "disabled"})
                return
            if payload["redis_ok"]:
                self._send_json(200, {"status": "ok", "cache": "enabled"})
            else:
                self._send_json(
                    503, {"status": "degraded", "redis_ok": False}
                )
            return
        self._serve_passthrough("GET", b"")

    def do_HEAD(self) -> None:
        self.app.stats.inc("requests")
        self._serve_passthrough("HEAD", b"")

    def do_POST(self) -> None:
        self.app.stats.inc("requests")
        body = self._read_request_body()
        settings = self.app.settings
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        parsed: Optional[ParsedRequest] = None
        if path in {route.rstrip("/") for route in settings.routes}:
            try:
                decoded = json.loads(body.decode("utf-8"))
                parsed = parse_request(self.path, decoded)
            except (UnicodeDecodeError, ValueError):
                parsed = None
        if settings.enabled and parsed is not None and is_cacheable(parsed, settings):
            self.app.stats.inc("cacheable_requests")
            self._handle_cacheable(parsed, body)
        else:
            self.app.stats.inc("bypass")
            self._serve_passthrough(
                "POST",
                body,
                cache_header="bypass" if settings.enabled else "disabled",
            )

    def do_PUT(self) -> None:
        self.app.stats.inc("requests")
        self._serve_passthrough("PUT", self._read_request_body())

    def do_PATCH(self) -> None:
        self.app.stats.inc("requests")
        self._serve_passthrough("PATCH", self._read_request_body())

    def do_DELETE(self) -> None:
        self.app.stats.inc("requests")
        self._serve_passthrough("DELETE", self._read_request_body())

    def do_OPTIONS(self) -> None:
        self.app.stats.inc("requests")
        self._serve_passthrough("OPTIONS", self._read_request_body())


class CacheProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: Tuple[str, int],
        app: ProxyApplication,
    ) -> None:
        self.app = app
        super().__init__(address, CacheProxyHandler)


def create_server(
    settings: Settings,
    store: Optional[CacheStore] = None,
) -> CacheProxyServer:
    if settings.enabled and store is None:
        redis = RedisClient(
            settings.redis_url,
            settings.redis_password,
            settings.redis_timeout,
        )
        store = CacheStore(redis, settings.max_entries)
    app = ProxyApplication(settings, store if settings.enabled else None)
    return CacheProxyServer((settings.listen_host, settings.listen_port), app)


def main() -> int:
    settings = Settings.from_env()
    server = create_server(settings)
    host, port = server.server_address[:2]
    print(
        json.dumps(
            {
                "event": "startup",
                "listen": f"{host}:{port}",
                "upstream": settings.upstream_url,
                "cache_enabled": settings.enabled,
                "modes": list(settings.modes),
                "ttl_seconds": settings.ttl_seconds,
                "max_entries": settings.max_entries,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
