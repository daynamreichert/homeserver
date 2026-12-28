#!/usr/bin/env python3
"""Lightweight HTTP API and static renderer for homelab log.html."""

from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import threading
import urllib.parse
import uuid

from md import render_markdown

DATA_DIR = os.environ.get("LOG_DATA_DIR", "/app")
LOGS_JSON_PATH = os.path.join(DATA_DIR, "logs.json")
CATEGORIES_JSON_PATH = os.path.join(DATA_DIR, "categories.json")
UPLOAD_DIR = os.environ.get("LOG_UPLOAD_DIR", os.path.join(DATA_DIR, "uploads"))
LOG_HTML_PATH = os.environ.get("LOG_HTML_PATH", "/app/log.html")
PORT = int(os.environ.get("PORT", "8085"))
MAX_ENTRIES = 500
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100
MAX_BODY_BYTES = 131072
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_CHARS = 20000
DEFAULT_CATEGORIES = ["Note", "Maintenance", "Update", "Incident", "Setup", "Test"]

INITIAL_ENTRIES = [
    {
        "id": "init-test",
        "timestamp": "2026-12-18 02:15",
        "badge": "Test",
        "author": "system",
        "title": "Test log entry",
        "message": "Verified live updates to log.html.",
    },
    {
        "id": "init-setup",
        "timestamp": "2026-12-18 02:13",
        "badge": "Setup",
        "author": "system",
        "title": "Log page initialized",
        "message": "Added log.html and linked it from the Network Services dashboard.",
    },
]

_LOCK = threading.Lock()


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


def _load_entries() -> list[dict]:
    """Load persisted log entries, initializing defaults if missing."""
    if not os.path.exists(LOGS_JSON_PATH):
        _save_entries(INITIAL_ENTRIES)
        return list(INITIAL_ENTRIES)
    with open(LOGS_JSON_PATH, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []


def _save_entries(entries: list[dict]) -> None:
    """Atomically write entries to logs.json."""
    tmp_path = LOGS_JSON_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(entries[:MAX_ENTRIES], fh, indent=2)
    os.replace(tmp_path, LOGS_JSON_PATH)


def _save_categories(categories: list[str]) -> None:
    """Atomically write categories to categories.json."""
    tmp_path = CATEGORIES_JSON_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(categories, fh, indent=2)
    os.replace(tmp_path, CATEGORIES_JSON_PATH)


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


def _load_categories(entries: list[dict] | None = None) -> list[str]:
    """Load persisted categories, seeding defaults and any categories found in entries."""
    changed = False
    if not os.path.exists(CATEGORIES_JSON_PATH):
        categories = list(DEFAULT_CATEGORIES)
        changed = True
    else:
        with open(CATEGORIES_JSON_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        categories = [str(item).strip()[:30] for item in raw if str(item).strip()] if isinstance(raw, list) else list(DEFAULT_CATEGORIES)

    if entries is not None:
        for entry in entries:
            if _merge_category(categories, str(entry.get("badge", ""))):
                changed = True

    if changed:
        _save_categories(categories)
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


def _filter_entries(
    entries: list[dict],
    include_categories: list[str] | str | None,
    exclude_categories: list[str] | str | None,
    date_from: str,
    date_to: str,
) -> list[dict]:
    """Apply category include/exclude and inclusive date-range filters to entries."""
    includes = {c.lower() for c in _normalize_categories(include_categories)}
    excludes = {c.lower() for c in _normalize_categories(exclude_categories)}
    filtered = []
    for entry in entries:
        badge = str(entry.get("badge", "")).lower()
        if includes and badge not in includes:
            continue
        if excludes and badge in excludes:
            continue
        if date_from or date_to:
            day = str(entry.get("timestamp", ""))[:10]
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                continue
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
        filtered.append(entry)
    return filtered


def _paginate_entries(entries: list[dict], page: int, page_size: int) -> tuple[list[dict], dict]:
    """Return a single page of entries and pagination metadata."""
    total = len(entries)
    total_pages = (total + page_size - 1) // page_size
    if total_pages == 0:
        page = 1
    else:
        page = min(max(page, 1), total_pages)
    start = (page - 1) * page_size if total else 0
    page_entries = entries[start:start + page_size]
    metadata = {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }
    return page_entries, metadata


def _build_logs_payload(
    entries: list[dict],
    categories: list[str],
    version: str,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    include_categories: list[str] | None = None,
    exclude_categories: list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
) -> dict:
    """Build a paginated, filtered /api/logs response payload."""
    includes = _normalize_categories(include_categories)
    excludes = _normalize_categories(exclude_categories)
    filtered = _filter_entries(entries, includes, excludes, date_from, date_to)
    page_entries, pagination = _paginate_entries(filtered, page, page_size)
    pagination["total_all"] = len(entries)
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
    """Return a lightweight version token derived from logs.json mtime and size."""
    try:
        st = os.stat(LOGS_JSON_PATH)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "0:0"


def _sync_storage() -> list[dict]:
    """Initialize logs.json and categories.json under lock."""
    with _LOCK:
        entries = _load_entries()
        _load_categories(entries)
        return entries


class LogRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for reading and updating homelab logs on the local network."""

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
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
            if client_addr is None:
                return [], False
            addresses.append(client_addr)

        if not addresses:
            return [], False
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

        return {
            "page": page,
            "page_size": page_size,
            "include_categories": include_categories,
            "exclude_categories": exclude_categories,
            "date_from": date_from,
            "date_to": date_to,
        }

    def do_GET(self) -> None:
        if not self._check_local_access():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/version":
            self._send_json(200, {"version": _get_logs_version()})
            return
        if path == "/api/logs":
            params = self._parse_log_query()
            if params is None:
                return
            with _LOCK:
                entries = _load_entries()
                categories = _load_categories(entries)
                version = _get_logs_version()
            payload = _build_logs_payload(
                entries,
                categories,
                version,
                page=params["page"],
                page_size=params["page_size"],
                include_categories=params["include_categories"],
                exclude_categories=params["exclude_categories"],
                date_from=params["date_from"],
                date_to=params["date_to"],
            )
            self._send_json(200, payload)
            return
        if path == "/api/categories":
            with _LOCK:
                entries = _load_entries()
                categories = _load_categories(entries)
            self._send_json(200, {"categories": categories})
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
        ctype_lower = content_type.lower()
        raw = self.rfile.read(length)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        q_filename = query.get("filename", [""])[0]
        q_author = query.get("author", [""])[0]

        filename = "upload.md"
        md_text = ""
        author = ""
        title = ""

        if ctype_lower.startswith("multipart/form-data"):
            if "\r" in content_type or "\n" in content_type:
                self._send_json(400, {"error": "Invalid Content-Type header."})
                return
            header_blob = (
                "Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n"
            ).encode("utf-8", errors="replace")
            try:
                message = BytesParser(policy=email_policy).parsebytes(header_blob + raw)
            except Exception:
                message = None
            if message is None or not message.is_multipart():
                self._send_json(400, {"error": "Invalid multipart upload."})
                return

            file_part = None
            fields: dict[str, str] = {}
            for part in message.iter_parts():
                part_name = part.get_param("name", header="content-disposition")
                part_filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="replace")
                if part_filename:
                    if file_part is None:
                        file_part = (part_filename, text)
                elif part_name:
                    fields[part_name] = text

            if file_part is not None:
                filename, md_text = file_part
            elif fields.get("content") or fields.get("markdown") or fields.get("message"):
                md_text = fields.get("content") or fields.get("markdown") or fields.get("message") or ""
                filename = fields.get("filename") or fields.get("name") or filename
            else:
                self._send_json(400, {"error": "No Markdown file found in upload."})
                return
            author = fields.get("author", "")
            title = fields.get("title", "")
        elif "application/json" in ctype_lower:
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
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
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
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
                os.replace(md_tmp, md_path)

                html_path = os.path.join(UPLOAD_DIR, html_filename)
                html_tmp = html_path + ".tmp"
                with open(html_tmp, "w", encoding="utf-8") as fh:
                    fh.write(html_document)
                os.replace(html_tmp, html_path)

                entries = _load_entries()
                entries.insert(0, entry)
                entries = entries[:MAX_ENTRIES]
                _save_entries(entries)
                categories = _load_categories(entries)
                version = _get_logs_version()
        except OSError as exc:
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
        if not self._check_local_access():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/upload":
            self._handle_upload()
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

        if not title or not message:
            self._send_json(400, {"error": "Both 'title' and 'message' are required."})
            return

        entry = {
            "id": uuid.uuid4().hex[:12],
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "badge": badge,
            "author": author,
            "title": title,
            "message": message,
        }

        with _LOCK:
            entries = _load_entries()
            entries.insert(0, entry)
            entries = entries[:MAX_ENTRIES]
            _save_entries(entries)
            categories = _load_categories(entries)
            version = _get_logs_version()
            payload = _build_logs_payload(entries, categories, version)
        payload["entry"] = _serialize_entry(entry)
        self._send_json(201, payload)

    def do_DELETE(self) -> None:
        if not self._check_local_access():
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

        with _LOCK:
            entries = _load_entries()
            updated = [item for item in entries if item.get("id") != entry_id]
            if len(updated) == len(entries):
                self._send_json(404, {"error": "Log entry not found."})
                return
            _save_entries(updated)
            categories = _load_categories(updated)
            version = _get_logs_version()
            payload = _build_logs_payload(updated, categories, version)

        self._send_json(200, payload)


def main() -> None:
    """Initialize log files and start the HTTP server."""
    _sync_storage()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), LogRequestHandler)
    print(f"log-api listening on 0.0.0.0:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
