#!/usr/bin/env python3
"""Tests for the optional Ollama cache proxy (stdlib only)."""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import proxy  # noqa: E402


class FakeRedis:
    def __init__(self) -> None:
        self.strings = {}
        self.hashes = {}
        self.zsets = {}

    def ping(self):
        return True

    def get(self, key):
        return self.strings.get(key)

    def set(self, key, value, ex=None):
        self.strings[key] = value
        return "OK"

    def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.strings:
                del self.strings[key]
                removed += 1
            if key in self.hashes:
                del self.hashes[key]
                removed += 1
            if key in self.zsets:
                del self.zsets[key]
                removed += 1
        return removed

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def hdel(self, key, *fields):
        bucket = self.hashes.get(key, {})
        removed = 0
        for field in fields:
            if field in bucket:
                del bucket[field]
                removed += 1
        return removed

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def zadd(self, key, score, member):
        self.zsets.setdefault(key, {})[member] = float(score)
        return 1

    def zcard(self, key):
        return len(self.zsets.get(key, {}))

    def zpopmin(self, key, count=1):
        bucket = self.zsets.get(key, {})
        ordered = sorted(bucket.items(), key=lambda item: (item[1], item[0]))
        popped = ordered[:count]
        for member, _ in popped:
            del bucket[member]
        return popped

    def zrem(self, key, *members):
        bucket = self.zsets.get(key, {})
        removed = 0
        for member in members:
            if member in bucket:
                del bucket[member]
                removed += 1
        return removed


class BrokenRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise proxy.RedisError("redis unavailable")

        return fail


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.calls += 1
        path = self.path.split("?", 1)[0]
        model = body.get("model", "test-model")
        stream = bool(body.get("stream", path.startswith("/api/")))

        if path == "/api/chat":
            prompt = body["messages"][-1]["content"]
            text = f"answer to {prompt}"
            if stream:
                lines = [
                    {
                        "model": model,
                        "created_at": "2026-01-01T00:00:00Z",
                        "message": {"role": "assistant", "content": text[:5]},
                        "done": False,
                    },
                    {
                        "model": model,
                        "created_at": "2026-01-01T00:00:00Z",
                        "message": {"role": "assistant", "content": text[5:]},
                        "done": False,
                    },
                    {
                        "model": model,
                        "created_at": "2026-01-01T00:00:00Z",
                        "message": {"role": "assistant", "content": ""},
                        "done": True,
                        "eval_count": 7,
                        "done_reason": "stop",
                    },
                ]
                payload = ("\n".join(json.dumps(line) for line in lines) + "\n").encode()
                content_type = "application/x-ndjson"
            else:
                payload = json.dumps(
                    {
                        "model": model,
                        "created_at": "2026-01-01T00:00:00Z",
                        "message": {"role": "assistant", "content": text},
                        "done": True,
                        "eval_count": 7,
                        "done_reason": "stop",
                    }
                ).encode()
                content_type = "application/json"
        elif path == "/api/generate":
            prompt = body.get("prompt", "")
            text = f"gen {prompt}"
            payload = json.dumps(
                {
                    "model": model,
                    "created_at": "2026-01-01T00:00:00Z",
                    "response": text,
                    "done": True,
                }
            ).encode()
            content_type = "application/json"
        elif path == "/v1/chat/completions":
            prompt = body["messages"][-1]["content"]
            text = f"openai {prompt}"
            if stream:
                chunks = [
                    {
                        "id": "chatcmpl-1",
                        "created": 123,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": text},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl-1",
                        "created": 123,
                        "model": model,
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ],
                    },
                ]
                payload = (
                    "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                    + "data: [DONE]\n\n"
                ).encode()
                content_type = "text/event-stream"
            else:
                payload = json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "created": 123,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"total_tokens": 12},
                    }
                ).encode()
                content_type = "application/json"
        else:
            payload = json.dumps({"error": "not found"}).encode()
            content_type = "application/json"
            self.send_response(404)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def start_threaded_server(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


class EmbeddingTests(unittest.TestCase):
    def test_identical_vectors_have_similarity_one(self):
        left = proxy.embed_text("Summarize the document about solar panels")
        right = proxy.embed_text("Summarize the document about solar panels")
        self.assertAlmostEqual(proxy.cosine_similarity(left, right), 1.0, places=5)

    def test_near_duplicate_scores_above_unrelated(self):
        base = proxy.embed_text("Parse this tool payload and list all hostnames")
        near = proxy.embed_text("Parse this tool payload and list all hostnames.")
        far = proxy.embed_text("Write a poem about the ocean at midnight")
        near_score = proxy.cosine_similarity(base, near)
        far_score = proxy.cosine_similarity(base, far)
        self.assertGreater(near_score, 0.99)
        self.assertLess(far_score, near_score)

    def test_embedding_is_normalized_and_bounded(self):
        vector = proxy.embed_text("alpha beta gamma delta", dim=64)
        norm = sum(v * v for v in vector) ** 0.5
        self.assertAlmostEqual(norm, 1.0, places=5)
        self.assertEqual(len(vector), 64)


class RequestParsingTests(unittest.TestCase):
    def base_settings(self, **kwargs):
        settings = proxy.Settings(enabled=True)
        for key, value in kwargs.items():
            setattr(settings, key, value)
        return settings

    def test_ollama_chat_requires_explicit_low_temperature(self):
        body = {
            "model": "qwen",
            "messages": [{"role": "user", "content": "hello"}],
            "options": {},
        }
        parsed = proxy.parse_request("/api/chat", body)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed.stream)
        self.assertIsNone(parsed.temperature)
        self.assertFalse(proxy.is_cacheable(parsed, self.base_settings()))

        body["options"]["temperature"] = 0
        parsed = proxy.parse_request("/api/chat", body)
        self.assertTrue(proxy.is_cacheable(parsed, self.base_settings()))

        body["options"]["temperature"] = 0.8
        parsed = proxy.parse_request("/api/chat", body)
        self.assertFalse(proxy.is_cacheable(parsed, self.base_settings()))

    def test_non_deterministic_opt_in(self):
        body = {
            "model": "qwen",
            "messages": [{"role": "user", "content": "hello"}],
            "options": {"temperature": 0.9},
        }
        parsed = proxy.parse_request("/api/chat", body)
        settings = self.base_settings(allow_non_deterministic=True)
        self.assertTrue(proxy.is_cacheable(parsed, settings))

    def test_stream_flag_does_not_change_exact_key(self):
        nonstream = proxy.parse_request(
            "/api/chat",
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "options": {"temperature": 0},
                "stream": False,
            },
        )
        stream = proxy.parse_request(
            "/api/chat",
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "options": {"temperature": 0},
                "stream": True,
            },
        )
        self.assertEqual(nonstream.exact_hash, stream.exact_hash)
        self.assertFalse(nonstream.stream)
        self.assertTrue(stream.stream)

    def test_scope_changes_for_model_system_options_and_tools(self):
        base = {
            "model": "m",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "hi"},
            ],
            "options": {"temperature": 0},
        }
        first = proxy.parse_request("/api/chat", base)
        different_model = proxy.parse_request(
            "/api/chat", {**base, "model": "other"}
        )
        different_system = proxy.parse_request(
            "/api/chat",
            {
                **base,
                "messages": [
                    {"role": "system", "content": "be verbose"},
                    {"role": "user", "content": "hi"},
                ],
            },
        )
        different_tools = proxy.parse_request(
            "/api/chat",
            {**base, "tools": [{"type": "function", "function": {"name": "x"}}]},
        )
        self.assertNotEqual(first.scope_hash, different_model.scope_hash)
        self.assertNotEqual(first.scope_hash, different_system.scope_hash)
        self.assertNotEqual(first.scope_hash, different_tools.scope_hash)

    def test_openai_route_defaults(self):
        parsed = proxy.parse_request(
            "/v1/chat/completions",
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0,
            },
        )
        self.assertEqual(parsed.route, "openai_chat")
        self.assertFalse(parsed.stream)
        self.assertTrue(proxy.is_cacheable(parsed, self.base_settings()))

    def test_size_and_model_guards(self):
        parsed = proxy.parse_request(
            "/api/generate",
            {
                "model": "m",
                "prompt": "x" * 100,
                "options": {"temperature": 0},
            },
        )
        self.assertFalse(
            proxy.is_cacheable(parsed, self.base_settings(max_prompt_chars=10))
        )
        self.assertFalse(
            proxy.is_cacheable(parsed, self.base_settings(models=("other",)))
        )
        self.assertTrue(
            proxy.is_cacheable(parsed, self.base_settings(models=("m",)))
        )


class ResponseTests(unittest.TestCase):
    def test_ollama_chat_stream_extract_and_synthesize(self):
        raw = (
            json.dumps(
                {
                    "model": "m",
                    "created_at": "2026-01-01T00:00:00Z",
                    "message": {"role": "assistant", "content": "hel"},
                    "done": False,
                }
            )
            + "\n"
            + json.dumps(
                {
                    "model": "m",
                    "created_at": "2026-01-01T00:00:00Z",
                    "message": {"role": "assistant", "content": "lo"},
                    "done": False,
                }
            )
            + "\n"
            + json.dumps(
                {
                    "model": "m",
                    "created_at": "2026-01-01T00:00:00Z",
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "eval_count": 3,
                }
            )
            + "\n"
        ).encode()
        extracted = proxy.extract_response("ollama_chat", True, raw, "m")
        self.assertEqual(extracted["text"], "hello")
        self.assertTrue(extracted["done_meta"]["done"])
        entry = {
            "route": "ollama_chat",
            "model": "m",
            "text": "hello",
            "has_tool_calls": False,
            "done_meta": extracted["done_meta"],
            "openai_meta": {},
            "original_stream": False,
        }
        body, content_type = proxy.render_cached_response(entry, is_stream=True)
        self.assertEqual(content_type, "application/x-ndjson")
        lines = [json.loads(line) for line in body.decode().splitlines()]
        self.assertEqual("".join(line["message"]["content"] for line in lines), "hello")
        self.assertTrue(lines[-1]["done"])
        self.assertEqual(lines[-1]["eval_count"], 3)

    def test_ollama_generate_nonstream_to_stream(self):
        raw = json.dumps(
            {
                "model": "m",
                "created_at": "2026-01-01T00:00:00Z",
                "response": "world",
                "done": True,
            }
        ).encode()
        extracted = proxy.extract_response("ollama_generate", False, raw, "m")
        self.assertEqual(extracted["text"], "world")
        entry = {
            "route": "ollama_generate",
            "model": "m",
            "text": "world",
            "has_tool_calls": False,
            "done_meta": extracted["done_meta"],
            "openai_meta": {},
            "original_stream": False,
        }
        body, _ = proxy.render_cached_response(entry, is_stream=True)
        lines = [json.loads(line) for line in body.decode().splitlines()]
        self.assertEqual("".join(line["response"] for line in lines), "world")
        self.assertTrue(lines[-1]["done"])

    def test_openai_stream_extract_and_nonstream_render(self):
        raw = (
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-9",
                    "created": 42,
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "hi"},
                            "finish_reason": None,
                        }
                    ],
                }
            )
            + "\n\ndata: "
            + json.dumps(
                {
                    "id": "chatcmpl-9",
                    "created": 42,
                    "model": "m",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "stop"}
                    ],
                    "usage": {"total_tokens": 5},
                }
            )
            + "\n\ndata: [DONE]\n\n"
        ).encode()
        extracted = proxy.extract_response("openai_chat", True, raw, "m")
        self.assertEqual(extracted["text"], "hi")
        self.assertEqual(extracted["openai_meta"]["finish_reason"], "stop")
        entry = {
            "route": "openai_chat",
            "model": "m",
            "text": "hi",
            "has_tool_calls": False,
            "done_meta": {},
            "openai_meta": extracted["openai_meta"],
            "original_stream": False,
        }
        body, content_type = proxy.render_cached_response(entry, is_stream=False)
        self.assertEqual(content_type, "application/json")
        payload = json.loads(body)
        self.assertEqual(payload["choices"][0]["message"]["content"], "hi")
        self.assertEqual(payload["usage"]["total_tokens"], 5)


class CacheStoreTests(unittest.TestCase):
    def test_store_exact_and_semantic(self):
        redis = FakeRedis()
        store = proxy.CacheStore(redis, max_entries=10)
        entry = {
            "route": "ollama_chat",
            "model": "m",
            "text": "hi",
            "has_tool_calls": False,
            "original_stream": False,
        }
        embedding = proxy.embed_text("hello world")
        store.store_entry(
            entry,
            "hash1",
            ttl_seconds=60,
            semantic_meta={"scope": "scope1", "embedding": embedding},
        )
        found = store.get_exact("hash1")
        self.assertIsNotNone(found)
        self.assertEqual(found["text"], "hi")
        semantic = store.find_semantic("scope1", embedding, 0.9)
        self.assertIsNotNone(semantic)
        self.assertEqual(semantic[0]["text"], "hi")
        self.assertIsNone(store.find_semantic("other-scope", embedding, 0.0))
        unrelated = proxy.embed_text("totally different words here")
        self.assertIsNone(store.find_semantic("scope1", unrelated, 0.9))

    def test_pruning_respects_max_entries(self):
        redis = FakeRedis()
        store = proxy.CacheStore(redis, max_entries=2)
        base = time.time()
        with mock.patch.object(
            proxy.time, "time", side_effect=[base, base + 1, base + 2]
        ):
            for index in range(3):
                store.store_entry(
                    {"text": f"t{index}", "route": "ollama_chat"},
                    f"h{index}",
                    ttl_seconds=600,
                    semantic_meta={
                        "scope": "s",
                        "embedding": proxy.embed_text(f"text {index}"),
                    },
                )
        self.assertEqual(redis.zcard(proxy.ENTRY_ORDER_KEY), 2)
        self.assertIsNone(store.get_exact("h0"))
        self.assertIsNotNone(store.get_exact("h1"))
        self.assertIsNotNone(store.get_exact("h2"))

    def test_expired_entry_is_not_returned(self):
        redis = FakeRedis()
        store = proxy.CacheStore(redis, max_entries=10)
        store.store_entry(
            {"text": "old", "route": "ollama_chat"},
            "hash",
            ttl_seconds=60,
            semantic_meta={
                "scope": "s",
                "embedding": proxy.embed_text("old"),
            },
        )
        # Rewrite expires_at into the past in both entry and semantic metadata.
        entry_key = store._entry_key("hash")
        entry = json.loads(redis.strings[entry_key])
        entry["expires_at"] = 1.0
        redis.strings[entry_key] = json.dumps(entry)
        meta = json.loads(redis.hashes[proxy.SEM_INDEX_KEY]["hash"])
        meta["expires_at"] = 1.0
        redis.hashes[proxy.SEM_INDEX_KEY]["hash"] = json.dumps(meta)
        self.assertIsNone(
            store.find_semantic("s", proxy.embed_text("old"), 0.5)
        )
        self.assertIsNone(store.get_exact("hash"))


class ProxyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
        self.upstream.calls = 0
        start_threaded_server(self.upstream)
        upstream_host, upstream_port = self.upstream.server_address[:2]

        self.redis = FakeRedis()
        self.settings = proxy.Settings(
            enabled=True,
            upstream_url=f"http://{upstream_host}:{upstream_port}",
            listen_host="127.0.0.1",
            listen_port=0,
            semantic_threshold=0.8,
            max_entries=16,
        )
        self.store = proxy.CacheStore(self.redis, max_entries=16)
        self.proxy_server = proxy.create_server(self.settings, self.store)
        start_threaded_server(self.proxy_server)
        self.proxy_port = self.proxy_server.server_address[1]

    def tearDown(self):
        self.proxy_server.shutdown()
        self.proxy_server.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=10)
        payload = None
        request_headers = {"Content-Type": "application/json"}
        if headers:
            request_headers.update(headers)
        if body is not None:
            payload = json.dumps(body).encode()
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        result = (response.status, dict(response.getheaders()), raw)
        connection.close()
        return result

    def test_exact_hit_and_stream_replay(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hello"}],
            "options": {"temperature": 0},
            "stream": False,
        }
        status, headers, raw = self.request("POST", "/api/chat", body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "miss")
        self.assertEqual(json.loads(raw)["message"]["content"], "answer to hello")
        self.assertEqual(self.upstream.calls, 1)

        status, headers, raw = self.request("POST", "/api/chat", body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "hit")
        self.assertEqual(headers["X-Ollama-Cache-Type"], "exact")
        self.assertEqual(json.loads(raw)["message"]["content"], "answer to hello")
        self.assertEqual(self.upstream.calls, 1)

        # Same canonical request asking for a stream is synthesized from cache.
        stream_body = {**body, "stream": True}
        status, headers, raw = self.request("POST", "/api/chat", stream_body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "hit")
        self.assertEqual(headers["Content-Type"], "application/x-ndjson")
        lines = [json.loads(line) for line in raw.decode().splitlines()]
        self.assertEqual("".join(line["message"]["content"] for line in lines), "answer to hello")
        self.assertTrue(lines[-1]["done"])
        self.assertEqual(self.upstream.calls, 1)

    def test_semantic_hit(self):
        first = {
            "model": "m",
            "messages": [
                {"role": "user", "content": "Summarize the solar panel document"}
            ],
            "options": {"temperature": 0},
            "stream": False,
        }
        status, headers, _ = self.request("POST", "/api/chat", first)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "miss")

        # Punctuation change: different exact hash, identical embedding.
        second = {
            "model": "m",
            "messages": [
                {"role": "user", "content": "Summarize the solar panel document."}
            ],
            "options": {"temperature": 0},
            "stream": False,
        }
        status, headers, raw = self.request("POST", "/api/chat", second)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "hit")
        self.assertEqual(headers["X-Ollama-Cache-Type"], "semantic")
        self.assertIn("X-Ollama-Cache-Similarity", headers)
        self.assertEqual(json.loads(raw)["message"]["content"], "answer to Summarize the solar panel document")
        self.assertEqual(self.upstream.calls, 1)

    def test_non_deterministic_requests_bypass_cache(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "be creative"}],
            "options": {"temperature": 0.8},
            "stream": False,
        }
        _, headers, _ = self.request("POST", "/api/chat", body)
        self.assertEqual(headers["X-Ollama-Cache"], "bypass")
        _, headers, _ = self.request("POST", "/api/chat", body)
        self.assertEqual(headers["X-Ollama-Cache"], "bypass")
        self.assertEqual(self.upstream.calls, 2)

    def test_streaming_miss_is_cached(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "stream me"}],
            "options": {"temperature": 0},
            "stream": True,
        }
        status, headers, raw = self.request("POST", "/api/chat", body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "miss")
        lines = [json.loads(line) for line in raw.decode().splitlines()]
        self.assertEqual("".join(line["message"]["content"] for line in lines), "answer to stream me")
        self.assertEqual(self.upstream.calls, 1)

        status, headers, _ = self.request("POST", "/api/chat", body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Ollama-Cache"], "hit")
        self.assertEqual(headers["X-Ollama-Cache-Type"], "exact")
        self.assertEqual(self.upstream.calls, 1)

    def test_openai_route_cached(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0,
            "stream": False,
        }
        _, headers, raw = self.request("POST", "/v1/chat/completions", body)
        self.assertEqual(headers["X-Ollama-Cache"], "miss")
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "openai hi")
        _, headers, _ = self.request("POST", "/v1/chat/completions", body)
        self.assertEqual(headers["X-Ollama-Cache"], "hit")
        self.assertEqual(self.upstream.calls, 1)

    def test_stats_reports_hit_rate(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "stats"}],
            "options": {"temperature": 0},
            "stream": False,
        }
        self.request("POST", "/api/chat", body)
        self.request("POST", "/api/chat", body)
        status, headers, raw = self.request("GET", "/cache/stats")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload["enabled"])
        self.assertTrue(payload["redis_ok"])
        self.assertEqual(payload["counters"]["misses"], 1)
        self.assertEqual(payload["counters"]["exact_hits"], 1)
        self.assertEqual(payload["hit_rate"], 0.5)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_disabled_proxy_is_transparent(self):
        settings = proxy.Settings(
            enabled=False,
            upstream_url=self.settings.upstream_url,
            listen_host="127.0.0.1",
            listen_port=0,
        )
        server = proxy.create_server(settings, None)
        start_threaded_server(server)
        port = server.server_address[1]
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            payload = json.dumps(
                {
                    "model": "m",
                    "messages": [{"role": "user", "content": "x"}],
                    "options": {"temperature": 0},
                    "stream": False,
                }
            ).encode()
            connection.request("POST", "/api/chat", body=payload, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Ollama-Cache"), "disabled")
            self.assertEqual(json.loads(raw)["message"]["content"], "answer to x")
            connection.close()
        finally:
            server.shutdown()
            server.server_close()


class FailOpenTests(unittest.TestCase):
    def test_redis_failure_does_not_block_upstream(self):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
        upstream.calls = 0
        start_threaded_server(upstream)
        upstream_host, upstream_port = upstream.server_address[:2]
        settings = proxy.Settings(
            enabled=True,
            upstream_url=f"http://{upstream_host}:{upstream_port}",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        store = proxy.CacheStore(BrokenRedis(), max_entries=8)
        server = proxy.create_server(settings, store)
        start_threaded_server(server)
        port = server.server_address[1]
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            payload = json.dumps(
                {
                    "model": "m",
                    "messages": [{"role": "user", "content": "still works"}],
                    "options": {"temperature": 0},
                    "stream": False,
                }
            ).encode()
            connection.request("POST", "/api/chat", body=payload, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Ollama-Cache"), "miss")
            self.assertEqual(json.loads(raw)["message"]["content"], "answer to still works")
            self.assertEqual(upstream.calls, 1)
            connection.close()
            stats = server.app.stats.snapshot()
            self.assertGreaterEqual(stats["lookup_errors"], 1)
            self.assertGreaterEqual(stats["store_errors"], 1)
        finally:
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()


if __name__ == "__main__":
    unittest.main()
