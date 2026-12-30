"""Tests for log-api/server.py using a fake Elasticsearch transport."""

from datetime import datetime, timedelta, timezone
import email.message
from functools import cmp_to_key
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

LOG_API_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if LOG_API_DIR not in sys.path:
    sys.path.insert(0, LOG_API_DIR)

import server  # noqa: E402


class FakeElasticsearch:
    """In-memory Elasticsearch transport double for tests."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.indices: dict[str, dict[str, dict]] = {}

    # --- test helpers -----------------------------------------------------
    def seed_logs(self, docs: dict[str, dict]) -> None:
        self.indices[server.ES_LOGS_INDEX] = {str(k): dict(v) for k, v in docs.items()}

    def seed_meta(self, categories: list[str]) -> None:
        self.indices[server.ES_META_INDEX] = {
            "categories": {"seeded": True, "categories": list(categories)}
        }

    def documents(self) -> dict[str, dict]:
        return self.indices.setdefault(server.ES_LOGS_INDEX, {})

    def requests_to(self, method: str, substring: str) -> list[dict]:
        return [
            req for req in self.requests
            if req["method"] == method and substring in req["path"]
        ]

    # --- transport interface ---------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        data: bytes | None = None,
        headers: dict | None = None,
        timeout: float = 15,
    ) -> tuple[int, bytes]:
        parsed_url = urllib.parse.urlsplit(path)
        route = parsed_url.path
        query = urllib.parse.parse_qs(parsed_url.query)
        content_type = (headers or {}).get("Content-Type", "")
        body = None
        if data:
            raw = data.decode("utf-8")
            if content_type == "application/x-ndjson":
                body = [json.loads(line) for line in raw.splitlines() if line.strip()]
            else:
                body = json.loads(raw)
        self.requests.append(
            {
                "method": method,
                "path": path,
                "route": route,
                "query": query,
                "headers": dict(headers or {}),
                "body": body,
                "timeout": timeout,
            }
        )
        status, payload = self._dispatch(method, route, query, body)
        return status, json.dumps(payload).encode("utf-8")

    # --- routing ----------------------------------------------------------
    def _dispatch(self, method: str, route: str, query: dict, body):
        if route == "/" and method == "GET":
            return 200, {"version": {"number": "8.17.0"}}
        if route == "/_bulk" and method == "POST":
            assert isinstance(body, list)
            for idx in range(0, len(body), 2):
                action = body[idx]
                doc = body[idx + 1]
                meta = action["index"]
                index = meta["_index"]
                doc_id = str(meta["_id"])
                self.indices.setdefault(index, {})[doc_id] = dict(doc)
            return 200, {"errors": False, "items": []}

        segments = [urllib.parse.unquote(seg) for seg in route.strip("/").split("/")]
        if len(segments) == 1:
            index = segments[0]
            if method == "GET":
                if index in self.indices:
                    return 200, {index: {"mappings": {}}}
                return 404, {"error": {"type": "index_not_found_exception"}}
            if method == "PUT":
                self.indices.setdefault(index, {})
                return 200, {"acknowledged": True}
        if len(segments) == 2 and segments[1] == "_mapping" and method == "PUT":
            self.indices.setdefault(segments[0], {})
            return 200, {"acknowledged": True}
        if len(segments) == 2 and segments[1] == "_search" and method == "POST":
            return self._search(segments[0], body or {})
        if len(segments) == 3 and segments[1] == "_doc":
            index, doc_id = segments[0], segments[2]
            docs = self.indices.setdefault(index, {})
            if method == "GET":
                if doc_id in docs:
                    return 200, {"_id": doc_id, "found": True, "_source": docs[doc_id]}
                return 404, {"_id": doc_id, "found": False}
            if method == "PUT":
                docs[doc_id] = dict(body or {})
                return 201, {"result": "created", "_id": doc_id}
            if method == "DELETE":
                if doc_id in docs:
                    del docs[doc_id]
                    return 200, {"result": "deleted", "_id": doc_id}
                return 404, {"result": "not_found", "_id": doc_id}
        raise AssertionError(f"Unhandled fake ES request: {method} {route}")

    # --- query/sort/agg emulation ----------------------------------------
    @staticmethod
    def _matches(doc: dict, query: dict) -> bool:
        if not query or "match_all" in query:
            return True
        if "bool" in query:
            clause = query["bool"]
            filters = clause.get("filter", []) or []
            must_not = clause.get("must_not", []) or []
            should = clause.get("should", []) or []
            for sub in filters:
                if not FakeElasticsearch._matches(doc, sub):
                    return False
            for sub in must_not:
                if FakeElasticsearch._matches(doc, sub):
                    return False
            if should:
                default_min = 0 if (filters or must_not) else 1
                minimum = int(clause.get("minimum_should_match", default_min))
                matched = sum(
                    1 for sub in should if FakeElasticsearch._matches(doc, sub)
                )
                if matched < minimum:
                    return False
            return True
        if "term" in query:
            field, cond = next(iter(query["term"].items()))
            if isinstance(cond, dict):
                expected = cond.get("value")
                insensitive = bool(cond.get("case_insensitive"))
            else:
                expected = cond
                insensitive = False
            actual = doc.get(field)
            if insensitive:
                return str(actual).lower() == str(expected).lower()
            return str(actual) == str(expected)
        if "range" in query:
            field, bounds = next(iter(query["range"].items()))
            actual = str(doc.get(field, ""))
            if "gte" in bounds and actual < str(bounds["gte"]):
                return False
            if "lt" in bounds and actual >= str(bounds["lt"]):
                return False
            return True
        if "multi_match" in query:
            spec = query["multi_match"]
            terms = [t for t in str(spec.get("query", "")).lower().split() if t]
            fields = [f.split("^")[0] for f in spec.get("fields", [])]
            haystack = " ".join(str(doc.get(field, "")) for field in fields).lower()
            if spec.get("operator") == "and":
                return all(term in haystack for term in terms)
            return any(term in haystack for term in terms)
        raise AssertionError(f"Unhandled query: {query!r}")

    @staticmethod
    def _sort_value(doc_id: str, doc: dict, field: str) -> str:
        if field == "id":
            return str(doc.get("id") or doc_id)
        value = doc.get(field)
        return "" if value is None else str(value)

    def _search(self, index: str, body: dict) -> tuple[int, dict]:
        all_docs = list(self.indices.get(index, {}).items())
        query = body.get("query") or {"match_all": {}}
        filtered = [(doc_id, doc) for doc_id, doc in all_docs if self._matches(doc, query)]

        sort_spec = body.get("sort") or [
            {"created": {"order": "desc"}},
            {"id": {"order": "desc"}},
        ]
        sort_fields = []
        for entry in sort_spec:
            field, opts = next(iter(entry.items()))
            order = opts.get("order", "asc") if isinstance(opts, dict) else "asc"
            sort_fields.append((field, order))

        def compare_keys(left: tuple, right: tuple) -> int:
            for idx, (_field, order) in enumerate(sort_fields):
                lv, rv = left[idx], right[idx]
                if lv == rv:
                    continue
                result = -1 if lv < rv else 1
                return -result if order == "desc" else result
            return 0

        def key_of(item: tuple[str, dict]) -> tuple:
            doc_id, doc = item
            return tuple(self._sort_value(doc_id, doc, field) for field, _ in sort_fields)

        ordered = sorted(
            filtered,
            key=cmp_to_key(lambda a, b: compare_keys(key_of(a), key_of(b))),
        )

        anchor = body.get("search_after")
        if anchor is not None:
            anchor_tuple = tuple("" if value is None else str(value) for value in anchor)
            start = len(ordered)
            for pos, item in enumerate(ordered):
                if compare_keys(key_of(item), anchor_tuple) > 0:
                    start = pos
                    break
        else:
            start = int(body.get("from", 0) or 0)

        size = int(body.get("size", 10))
        page = ordered[start:start + size]
        total = len(filtered)
        hits = [
            {
                "_id": doc_id,
                "_source": doc,
                "sort": list(key_of((doc_id, doc))),
            }
            for doc_id, doc in page
        ]

        response: dict = {
            "hits": {
                "total": {"value": total, "relation": "eq"},
                "hits": hits,
            }
        }
        aggs = body.get("aggs") or {}
        if aggs:
            aggregations: dict = {}
            if "total_all" in aggs:
                aggregations["total_all"] = {"count": {"value": len(all_docs)}}
            if "badges" in aggs:
                counts: dict[str, int] = {}
                for _doc_id, doc in filtered:
                    badge = str(doc.get("badge", ""))
                    if badge:
                        counts[badge] = counts.get(badge, 0) + 1
                buckets = [
                    {"key": key, "doc_count": count}
                    for key, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
                ]
                aggregations["badges"] = {"buckets": buckets}
            if "latest" in aggs:
                latest = None
                for _doc_id, doc in filtered:
                    value = doc.get("created")
                    if isinstance(value, (int, float)):
                        numeric = float(value)
                    elif isinstance(value, str) and value:
                        try:
                            numeric = datetime.fromisoformat(
                                value.replace("Z", "+00:00")
                            ).timestamp()
                        except ValueError:
                            continue
                    else:
                        continue
                    latest = numeric if latest is None else max(latest, numeric)
                aggregations["latest"] = {"value": latest}
            response["aggregations"] = aggregations
        return 200, response


def make_headers(items=None) -> email.message.Message:
    headers = email.message.Message()
    for name, value in (items or []):
        headers.add_header(name, value)
    return headers


def json_headers(payload: dict, extra=None) -> tuple[email.message.Message, bytes]:
    body = json.dumps(payload).encode("utf-8")
    pairs = [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ] + list(extra or [])
    return make_headers(pairs), body


class HandlerHarness(server.LogRequestHandler):
    """Drive LogRequestHandler methods without opening a socket."""

    def __init__(
        self,
        path: str = "/",
        method: str = "GET",
        headers=None,
        body: bytes = b"",
        client_address: tuple[str, int] = ("127.0.0.1", 12345),
    ) -> None:
        self.path = path
        self.command = method
        self.headers = headers if headers is not None else make_headers()
        self.client_address = client_address
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status_code: int | None = None
        self.response_headers: list[tuple[str, str]] = []

    def send_response(self, code, message=None) -> None:
        self.status_code = code

    def send_header(self, keyword, value) -> None:
        self.response_headers.append((keyword, value))

    def end_headers(self) -> None:
        pass

    def json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))

    def text(self) -> str:
        return self.wfile.getvalue().decode("utf-8")


class ServerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeElasticsearch()
        server.set_es_transport(self.fake)
        self.addCleanup(server.set_es_transport, None)
        env_patch = mock.patch.dict(
            os.environ,
            {
                "TRUSTED_PROXY_IPS": "",
                "LOG_WRITE_TOKEN": "",
                "LOG_PUBLIC_BASE_URL": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        server._invalidate_caches()
        self.addCleanup(server._invalidate_caches)

    def seed_sample_logs(self, count: int = 5) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        docs: dict[str, dict] = {}
        for i in range(count):
            entry_id = f"e{i:03d}"
            created = base + timedelta(seconds=i)
            docs[entry_id] = {
                "id": entry_id,
                "timestamp": created.isoformat(timespec="seconds"),
                "badge": "Note" if i % 2 == 0 else "Test",
                "author": "tester",
                "title": f"Title {i}",
                "message": f"Message {i}",
                "created": created.isoformat(),
            }
        self.fake.seed_logs(docs)
        self.fake.seed_meta(["Note", "Test"])


class QueryBuildingTests(ServerTestCase):
    def test_empty_filters_build_match_all(self) -> None:
        self.assertEqual(
            server._build_log_search_query([], [], "", "", search="", prompt_id=""),
            {"match_all": {}},
        )

    def test_all_filters_build_expected_bool_query(self) -> None:
        query = server._build_log_search_query(
            ["Incident", "Update"],
            ["Note"],
            "2026-01-01",
            "2026-01-03",
            search="disk full",
            prompt_id="P3",
        )
        self.assertEqual(
            query,
            {
                "bool": {
                    "filter": [
                        {"term": {"prompt_id": "P3"}},
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "badge": {
                                                "value": "Incident",
                                                "case_insensitive": True,
                                            }
                                        }
                                    },
                                    {
                                        "term": {
                                            "badge": {
                                                "value": "Update",
                                                "case_insensitive": True,
                                            }
                                        }
                                    },
                                ],
                                "minimum_should_match": 1,
                            }
                        },
                        {"range": {"timestamp": {"gte": "2026-01-01", "lt": "2026-01-04"}}},
                        {
                            "multi_match": {
                                "query": "disk full",
                                "fields": [
                                    "title^2",
                                    "message",
                                    "author",
                                    "badge",
                                    "timestamp",
                                    "prompt_id",
                                ],
                                "type": "cross_fields",
                                "operator": "and",
                            }
                        },
                    ],
                    "must_not": [
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "badge": {
                                                "value": "Note",
                                                "case_insensitive": True,
                                            }
                                        }
                                    }
                                ],
                                "minimum_should_match": 1,
                            }
                        }
                    ],
                }
            },
        )

    def test_date_to_only_uses_lt_next_day(self) -> None:
        query = server._build_log_search_query([], [], "", "2026-02-28")
        self.assertEqual(
            query,
            {
                "bool": {
                    "filter": [
                        {"range": {"timestamp": {"lt": "2026-03-01"}}}
                    ]
                }
            },
        )


class PagingTests(ServerTestCase):
    def test_first_page_query_shape_and_serialization(self) -> None:
        self.seed_sample_logs(5)
        entries, pagination = server._search_entries_page(
            1, 2, [], [], "", "", search="", prompt_id=""
        )
        self.assertEqual([e["id"] for e in entries], ["e004", "e003"])
        self.assertEqual(
            pagination,
            {
                "page": 1,
                "page_size": 2,
                "total": 5,
                "total_pages": 3,
                "total_all": 5,
            },
        )
        search_requests = self.fake.requests_to("POST", "/_search")
        self.assertEqual(len(search_requests), 1)
        body = search_requests[0]["body"]
        self.assertEqual(body["from"], 0)
        self.assertEqual(body["size"], 2)
        self.assertEqual(body["query"], {"match_all": {}})
        self.assertEqual(body["sort"], server._LOG_SEARCH_SORT)
        self.assertTrue(body["track_total_hits"])
        self.assertIn("total_all", body["aggs"])

    def test_filters_and_payload_metadata(self) -> None:
        self.seed_sample_logs(5)
        payload = server._build_logs_payload(
            ["Note", "Test"],
            "5:v1",
            page=1,
            page_size=10,
            include_categories=["Note", "note"],
            exclude_categories=["Test"],
            date_from="2026-01-01",
            date_to="2026-01-01",
            search="  Message  ",
            prompt_id="",
        )
        self.assertEqual([e["id"] for e in payload["entries"]], ["e004", "e002", "e000"])
        self.assertEqual(
            payload["filters"],
            {
                "include": ["Note"],
                "exclude": ["Test"],
                "date_from": "2026-01-01",
                "date_to": "2026-01-01",
                "search": "Message",
                "prompt_id": "",
                "sort": "created",
                "order": "desc",
            },
        )
        self.assertIn("message_html", payload["entries"][0])
        self.assertEqual(payload["pagination"]["total"], 3)
        request_body = self.fake.requests_to("POST", "/_search")[-1]["body"]
        self.assertEqual(
            request_body["query"],
            server._build_log_search_query(
                ["Note"], ["Test"], "2026-01-01", "2026-01-01", "Message", ""
            ),
        )

    def test_out_of_range_page_clamps_to_last_page(self) -> None:
        self.seed_sample_logs(5)
        entries, pagination = server._search_entries_page(99, 2, [], [], "", "")
        self.assertEqual(pagination["page"], 3)
        self.assertEqual(pagination["total_pages"], 3)
        self.assertEqual([e["id"] for e in entries], ["e000"])
        search_requests = self.fake.requests_to("POST", "/_search")
        self.assertEqual(len(search_requests), 2)
        self.assertEqual(search_requests[0]["body"]["from"], 196)
        self.assertEqual(search_requests[1]["body"]["from"], 4)
        self.assertNotIn("track_total_hits", search_requests[1]["body"])

    def test_empty_result_clamps_to_page_one(self) -> None:
        self.seed_sample_logs(0)
        entries, pagination = server._search_entries_page(4, 10, [], [], "", "")
        self.assertEqual(entries, [])
        self.assertEqual(
            pagination,
            {
                "page": 1,
                "page_size": 10,
                "total": 0,
                "total_pages": 0,
                "total_all": 0,
            },
        )

    def test_deep_pages_use_search_after_and_anchor_cache(self) -> None:
        self.seed_sample_logs(25)
        with mock.patch.object(server, "MAX_FROM_RESULTS", 10):
            entries, pagination = server._search_entries_page(4, 5, [], [], "", "")
            self.assertEqual(
                [e["id"] for e in entries],
                ["e009", "e008", "e007", "e006", "e005"],
            )
            self.assertEqual(pagination["page"], 4)
            self.assertEqual(pagination["total_pages"], 5)
            self.assertEqual(pagination["total"], 25)
            self.assertEqual(pagination["total_all"], 25)

            search_requests = self.fake.requests_to("POST", "/_search")
            self.assertEqual(len(search_requests), 2)
            first, second = (req["body"] for req in search_requests)
            self.assertEqual(first["from"], 10)
            self.assertTrue(first["track_total_hits"])
            self.assertNotIn("search_after", first)
            self.assertNotIn("from", second)
            self.assertEqual(second["search_after"][1], "e010")
            self.assertNotIn("track_total_hits", second)

            # Sequential page 5 reuses the cached anchor with one search_after.
            before = len(search_requests)
            entries5, pagination5 = server._search_entries_page(5, 5, [], [], "", "")
            self.assertEqual(
                [e["id"] for e in entries5],
                ["e004", "e003", "e002", "e001", "e000"],
            )
            self.assertEqual(pagination5["page"], 5)
            after_requests = self.fake.requests_to("POST", "/_search")
            self.assertEqual(len(after_requests), before + 1)
            body5 = after_requests[-1]["body"]
            self.assertNotIn("from", body5)
            self.assertEqual(body5["search_after"][1], "e005")

    def test_deep_page_clamps_before_walking(self) -> None:
        self.seed_sample_logs(12)
        with mock.patch.object(server, "MAX_FROM_RESULTS", 10):
            entries, pagination = server._search_entries_page(99, 5, [], [], "", "")
        self.assertEqual(pagination["page"], 3)
        self.assertEqual(pagination["total_pages"], 3)
        self.assertEqual([e["id"] for e in entries], ["e001", "e000"])
        search_requests = self.fake.requests_to("POST", "/_search")
        # One capped direct fetch learns total and already lands on clamped page 3.
        self.assertEqual(len(search_requests), 1)
        self.assertEqual(search_requests[0]["body"]["from"], 10)

    def test_created_sort_supports_ascending_order(self) -> None:
        self.seed_sample_logs(5)
        entries, _ = server._search_entries_page(
            1, 5, [], [], "", "", sort="created", order="asc"
        )
        self.assertEqual([e["id"] for e in entries], ["e000", "e001", "e002", "e003", "e004"])
        body = self.fake.requests_to("POST", "/_search")[-1]["body"]
        self.assertEqual(
            body["sort"],
            [
                {"created": {"order": "asc"}},
                {"id": {"order": "asc"}},
            ],
        )

    def test_badge_and_author_sorts_support_both_orders(self) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        docs = {}
        rows = [
            ("a", "Test", "zoe"),
            ("b", "Incident", "amy"),
            ("c", "Note", "mike"),
        ]
        for i, (entry_id, badge, author) in enumerate(rows):
            created = base + timedelta(seconds=i)
            docs[entry_id] = {
                "id": entry_id,
                "timestamp": created.isoformat(timespec="seconds"),
                "badge": badge,
                "author": author,
                "title": f"Title {entry_id}",
                "message": f"Message {entry_id}",
                "created": created.isoformat(),
            }
        self.fake.seed_logs(docs)
        self.fake.seed_meta(["Test", "Incident", "Note"])

        badge_asc, _ = server._search_entries_page(
            1, 10, [], [], "", "", sort="badge", order="asc"
        )
        self.assertEqual([e["id"] for e in badge_asc], ["b", "c", "a"])
        badge_desc, _ = server._search_entries_page(
            1, 10, [], [], "", "", sort="badge", order="desc"
        )
        self.assertEqual([e["id"] for e in badge_desc], ["a", "c", "b"])

        author_asc, _ = server._search_entries_page(
            1, 10, [], [], "", "", sort="author", order="asc"
        )
        self.assertEqual([e["id"] for e in author_asc], ["b", "c", "a"])
        author_desc, _ = server._search_entries_page(
            1, 10, [], [], "", "", sort="author", order="desc"
        )
        self.assertEqual([e["id"] for e in author_desc], ["a", "c", "b"])

        body = self.fake.requests_to("POST", "/_search")[-1]["body"]
        self.assertEqual(
            body["sort"],
            [
                {"author": {"order": "desc", "missing": "_last"}},
                {"created": {"order": "desc", "missing": "_last"}},
                {"id": {"order": "desc"}},
            ],
        )

    def test_sort_anchor_cache_is_separated_by_sort_spec(self) -> None:
        self.seed_sample_logs(25)
        with mock.patch.object(server, "MAX_FROM_RESULTS", 10):
            desc_entries, _ = server._search_entries_page(4, 5, [], [], "", "")
            asc_entries, _ = server._search_entries_page(
                4, 5, [], [], "", "", sort="created", order="asc"
            )
        self.assertEqual([e["id"] for e in desc_entries], ["e009", "e008", "e007", "e006", "e005"])
        self.assertEqual([e["id"] for e in asc_entries], ["e015", "e016", "e017", "e018", "e019"])

    def test_logs_endpoint_passes_sort_and_order(self) -> None:
        self.seed_sample_logs(5)
        handler = HandlerHarness(
            path="/api/logs?page=1&page_size=5&sort=author&order=asc",
            method="GET",
            client_address=("127.0.0.1", 1234),
        )
        handler.do_GET()
        self.assertEqual(handler.status_code, 200)
        payload = handler.json()
        self.assertEqual(payload["filters"]["sort"], "author")
        self.assertEqual(payload["filters"]["order"], "asc")
        self.assertEqual([e["id"] for e in payload["entries"]], ["e000", "e001", "e002", "e003", "e004"])

    def test_logs_endpoint_rejects_invalid_sort_and_order(self) -> None:
        self.seed_sample_logs(2)
        for query in ("sort=title", "sort=bogus&order=asc", "order=sideways"):
            with self.subTest(query=query):
                handler = HandlerHarness(
                    path=f"/api/logs?{query}",
                    method="GET",
                    client_address=("127.0.0.1", 1234),
                )
                handler.do_GET()
                self.assertEqual(handler.status_code, 400)
                self.assertIn("error", handler.json())


class InsertAndDeleteTests(ServerTestCase):
    def test_insert_entry_prunes_oldest_beyond_max(self) -> None:
        self.seed_sample_logs(3)
        with mock.patch.object(server, "MAX_ENTRIES", 2):
            server._insert_entry(
                {
                    "id": "new1",
                    "timestamp": "2026-02-01T00:00:00+00:00",
                    "badge": "Note",
                    "author": "tester",
                    "title": "New",
                    "message": "Newest entry",
                }
            )
        docs = self.fake.documents()
        self.assertIn("new1", docs)
        self.assertEqual(len(docs), 2)
        self.assertNotIn("e000", docs)
        self.assertNotIn("e001", docs)
        self.assertIn("e002", docs)
        put_requests = self.fake.requests_to("PUT", "/_doc/new1")
        self.assertEqual(len(put_requests), 1)
        self.assertEqual(put_requests[0]["query"], {"refresh": ["true"]})

    def test_delete_entry_encodes_id_and_reports_missing(self) -> None:
        self.fake.seed_logs(
            {
                "a/b": {
                    "id": "a/b",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "badge": "Note",
                    "author": "tester",
                    "title": "Slash",
                    "message": "Encoded id",
                    "created": "2026-01-01T00:00:00+00:00",
                }
            }
        )
        self.assertTrue(server._delete_entry("a/b"))
        delete_requests = self.fake.requests_to("DELETE", "/_doc/")
        self.assertIn("/homelab-logs/_doc/a%2Fb?refresh=true", delete_requests[0]["path"])
        self.assertFalse(server._delete_entry("a/b"))
        self.assertFalse(server._delete_entry("missing"))

    def test_delete_handler_returns_payload_and_404_for_missing(self) -> None:
        self.seed_sample_logs(3)
        handler = HandlerHarness(
            path="/api/logs/e001", method="DELETE", client_address=("127.0.0.1", 1234)
        )
        handler.do_DELETE()
        self.assertEqual(handler.status_code, 200)
        payload = handler.json()
        self.assertEqual([e["id"] for e in payload["entries"]], ["e002", "e000"])
        self.assertEqual(payload["pagination"]["total"], 2)
        self.assertIn(
            "/homelab-logs/_doc/e001?refresh=true",
            [req["path"] for req in self.fake.requests_to("DELETE", "/_doc/")],
        )

        missing = HandlerHarness(
            path="/api/logs/e001", method="DELETE", client_address=("127.0.0.1", 1234)
        )
        missing.do_DELETE()
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "Log entry not found."})


class UploadTests(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.upload_dir = tempfile.mkdtemp(prefix="log-api-uploads-")
        self.addCleanup(shutil.rmtree, self.upload_dir, ignore_errors=True)
        upload_patch = mock.patch.object(server, "UPLOAD_DIR", self.upload_dir)
        upload_patch.start()
        self.addCleanup(upload_patch.stop)
        self.fake.seed_logs({})
        self.fake.seed_meta(["Note"])

    def test_json_upload_writes_md_and_rendered_html_and_logs_entry(self) -> None:
        markdown_text = (
            "# Hello\n\n"
            "- [x] done\n"
            "<script>alert(1)</script>\n"
        )
        headers, body = json_headers(
            {
                "filename": "Note.md",
                "content": markdown_text,
                "author": "tester",
                "title": "My <Doc>",
            },
            extra=[("Host", "logs.example.test")],
        )
        handler = HandlerHarness(
            path="/api/upload",
            method="POST",
            headers=headers,
            body=body,
            client_address=("127.0.0.1", 1234),
        )
        handler.do_POST()
        self.assertEqual(handler.status_code, 201, handler.text())
        payload = handler.json()
        self.assertEqual(payload["filename"], "Note.md")
        self.assertEqual(payload["html_filename"], "Note.html")
        self.assertEqual(payload["url"], "/logs/Note.html")
        self.assertEqual(payload["link"], "http://logs.example.test/logs/Note.html")
        self.assertEqual(payload["title"], "My <Doc>")
        self.assertEqual(payload["entry"]["badge"], "Upload")
        self.assertIn("Note.html", payload["entry"]["message"])
        self.assertNotIn("<script>", payload["entry"]["message_html"])
        self.assertIn("Upload", payload["categories"])

        md_file = os.path.join(self.upload_dir, "Note.md")
        html_file = os.path.join(self.upload_dir, "Note.html")
        self.assertTrue(os.path.isfile(md_file))
        self.assertTrue(os.path.isfile(html_file))
        with open(md_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), markdown_text)
        with open(html_file, "r", encoding="utf-8") as fh:
            html_text = fh.read()
        self.assertIn("<h1>Hello</h1>", html_text)
        self.assertIn("task-item", html_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertNotIn("<script>", html_text)
        self.assertIn("<title>My &lt;Doc&gt;</title>", html_text)

        entry_docs = self.fake.documents()
        self.assertEqual(len(entry_docs), 1)
        stored = next(iter(entry_docs.values()))
        self.assertEqual(stored["badge"], "Upload")
        self.assertEqual(stored["author"], "tester")

        fetch = HandlerHarness(
            path="/logs/Note.html", method="GET", client_address=("127.0.0.1", 1234)
        )
        fetch.do_GET()
        self.assertEqual(fetch.status_code, 200)
        self.assertEqual(fetch.text(), html_text)

    def test_raw_upload_sanitizes_filename_and_escapes_html(self) -> None:
        body = b"**bold** <img src=x onerror=alert(1)>"
        headers = make_headers(
            [
                ("Content-Type", "text/markdown"),
                ("Content-Length", str(len(body))),
                ("X-Filename", "../../Raw Note.markdown"),
                ("Host", "logs.example.test"),
            ]
        )
        handler = HandlerHarness(
            path="/api/upload?author=raw-user",
            method="POST",
            headers=headers,
            body=body,
            client_address=("10.0.0.5", 1234),
        )
        handler.do_POST()
        self.assertEqual(handler.status_code, 201, handler.text())
        payload = handler.json()
        self.assertEqual(payload["filename"], "Raw-Note.md")
        self.assertEqual(payload["html_filename"], "Raw-Note.html")
        self.assertEqual(payload["entry"]["author"], "raw-user")
        saved = os.listdir(self.upload_dir)
        self.assertEqual(sorted(saved), ["Raw-Note.html", "Raw-Note.md"])
        with open(os.path.join(self.upload_dir, "Raw-Note.html"), "r", encoding="utf-8") as fh:
            html_text = fh.read()
        self.assertIn("<strong>bold</strong>", html_text)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html_text)
        self.assertNotIn("<img", html_text)

    def test_multipart_upload_is_rejected(self) -> None:
        body = b"--boundary\r\nContent-Disposition: form-data; name=\"file\"\r\n\r\nhi\r\n--boundary--"
        headers = make_headers(
            [
                ("Content-Type", "multipart/form-data; boundary=boundary"),
                ("Content-Length", str(len(body))),
            ]
        )
        handler = HandlerHarness(
            path="/api/upload",
            method="POST",
            headers=headers,
            body=body,
            client_address=("127.0.0.1", 1234),
        )
        handler.do_POST()
        self.assertEqual(handler.status_code, 415)
        self.assertIn("multipart/form-data is not supported", handler.json()["error"])


class LocalAccessGateTests(ServerTestCase):
    def _options(self, peer: str, header_items=None) -> HandlerHarness:
        handler = HandlerHarness(
            path="/",
            method="OPTIONS",
            headers=make_headers(header_items),
            client_address=(peer, 12345),
        )
        handler.do_OPTIONS()
        return handler

    def test_private_loopback_and_link_local_peers_allowed(self) -> None:
        for peer in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.0.9",
            "192.168.1.20",
            "169.254.10.10",
            "::1",
            "fd00::1",
            "::ffff:192.168.1.20",
        ):
            with self.subTest(peer=peer):
                handler = self._options(peer)
                self.assertEqual(handler.status_code, 204)
                header_names = [name for name, _value in handler.response_headers]
                self.assertIn("Access-Control-Allow-Origin", header_names)

    def test_public_or_invalid_peers_are_denied(self) -> None:
        for peer in ("8.8.8.8", "1.1.1.1", "2001:4860:4860::8888", "::ffff:8.8.8.8", "bad-ip"):
            with self.subTest(peer=peer):
                handler = self._options(peer)
                self.assertEqual(handler.status_code, 403)
                self.assertEqual(
                    handler.json(), {"error": "Access restricted to local network."}
                )

    def test_trusted_proxy_forwarded_headers_are_enforced(self) -> None:
        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_IPS": "172.30.0.2/32"}):
            allowed = self._options("172.30.0.2", [("X-Real-IP", "192.168.1.50")])
            self.assertEqual(allowed.status_code, 204)

            denied_real = self._options("172.30.0.2", [("X-Real-IP", "8.8.8.8")])
            self.assertEqual(denied_real.status_code, 403)

            allowed_xff = self._options(
                "172.30.0.2", [("X-Forwarded-For", "192.168.1.50, 172.30.0.2")]
            )
            self.assertEqual(allowed_xff.status_code, 204)

            # Attacker-supplied leftmost value cannot mask the public client hop.
            spoofed = self._options(
                "172.30.0.2", [("X-Forwarded-For", "192.168.1.50, 8.8.8.8")]
            )
            self.assertEqual(spoofed.status_code, 403)

            leftmost_spoof = self._options(
                "172.30.0.2",
                [("X-Forwarded-For", "8.8.8.8, 192.168.1.50, 172.30.0.2")],
            )
            self.assertEqual(leftmost_spoof.status_code, 204)

            for headers in (
                [("X-Forwarded-For", "192.168.1.50, , 172.30.0.2")],
                [("X-Real-IP", "192.168.1.50, 10.0.0.1")],
                [("X-Real-IP", "not-an-ip")],
                [("X-Forwarded-For", "not-an-ip, 172.30.0.2")],
            ):
                with self.subTest(headers=headers):
                    malformed = self._options("172.30.0.2", headers)
                    self.assertEqual(malformed.status_code, 403)

    def test_forwarded_headers_ignored_from_untrusted_peer(self) -> None:
        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_IPS": "172.30.0.2/32"}):
            local_spoof = self._options("127.0.0.1", [("X-Real-IP", "8.8.8.8")])
            self.assertEqual(local_spoof.status_code, 204)

            public_spoof = self._options("8.8.8.8", [("X-Real-IP", "192.168.1.50")])
            self.assertEqual(public_spoof.status_code, 403)

        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_IPS": ""}):
            no_trust = self._options(
                "172.30.0.2", [("X-Forwarded-For", "8.8.8.8, 172.30.0.2")]
            )
            self.assertEqual(no_trust.status_code, 204)

    def test_write_token_required_for_post_when_configured(self) -> None:
        with mock.patch.dict(os.environ, {"LOG_WRITE_TOKEN": "s3cret"}):
            headers, body = json_headers({"message": "hello"})
            unauthorized = HandlerHarness(
                path="/api/preview",
                method="POST",
                headers=headers,
                body=body,
                client_address=("127.0.0.1", 1234),
            )
            unauthorized.do_POST()
            self.assertEqual(unauthorized.status_code, 401)

            wrong_headers, wrong_body = json_headers(
                {"message": "hello"}, extra=[("X-Api-Key", "wrong")]
            )
            wrong = HandlerHarness(
                path="/api/preview",
                method="POST",
                headers=wrong_headers,
                body=wrong_body,
                client_address=("127.0.0.1", 1234),
            )
            wrong.do_POST()
            self.assertEqual(wrong.status_code, 401)

            good_headers, good_body = json_headers(
                {"message": "**hello**"}, extra=[("X-Api-Key", "s3cret")]
            )
            good = HandlerHarness(
                path="/api/preview",
                method="POST",
                headers=good_headers,
                body=good_body,
                client_address=("127.0.0.1", 1234),
            )
            good.do_POST()
            self.assertEqual(good.status_code, 200)
            self.assertEqual(good.json(), {"html": "<p><strong>hello</strong></p>"})

    def test_health_endpoint_uses_transport(self) -> None:
        handler = HandlerHarness(
            path="/health", method="GET", client_address=("127.0.0.1", 1234)
        )
        handler.do_GET()
        self.assertEqual(handler.status_code, 200)
        self.assertEqual(handler.json(), {"status": "ok", "elasticsearch": "ok"})
        self.assertEqual(self.fake.requests_to("GET", "/")[0]["route"], "/")


if __name__ == "__main__":
    unittest.main()