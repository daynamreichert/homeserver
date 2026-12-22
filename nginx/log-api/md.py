"""Pure-Python Markdown-to-safe-HTML renderer for homelab log entries."""

import html
import re
import urllib.parse

_SAFE_SCHEMES = {"http", "https", "mailto", ""}
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*([a-zA-Z0-9_-]*)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+\s*)?$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+\.)\s+(.*)$")
_TABLE_SEP_RE = re.compile(
    r"^\s*\|?\s*(:?-{3,}:?)\s*(?:\|\s*(:?-{3,}:?)\s*)*\|?\s*$"
)
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_AUTO_URL_RE = re.compile(r"(?<![\"'=])(https?://[^\s<>()]+)")


def _is_safe_url(raw_url: str) -> bool:
    """Allow only http, https, mailto, and relative URLs."""
    cleaned = raw_url.strip()
    if not cleaned:
        return False
    parsed = urllib.parse.urlparse(cleaned)
    return parsed.scheme.lower() in _SAFE_SCHEMES


def _split_table_row(line: str) -> list[str]:
    """Split a Markdown pipe-table row into trimmed cells."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _parse_table_alignments(sep_line: str) -> list[str]:
    """Extract column alignments from a GFM table separator row."""
    alignments = []
    for cell in _split_table_row(sep_line):
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            alignments.append("center")
        elif right:
            alignments.append("right")
        elif left:
            alignments.append("left")
        else:
            alignments.append("")
    return alignments


def _render_inline(text: str, allow_links: bool = True) -> str:
    """Render inline Markdown formatting into escaped HTML."""
    cleaned = text.replace("\x00", "")
    placeholders: list[str] = []

    def stash(html_fragment: str) -> str:
        token = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(html_fragment)
        return token

    # 1. Protect inline code spans first
    def repl_code(match: re.Match[str]) -> str:
        code_body = match.group(2).strip() if len(match.group(2)) > 1 else match.group(2)
        return stash(f"<code>{html.escape(code_body, quote=True)}</code>")

    cleaned = _CODE_SPAN_RE.sub(repl_code, cleaned)

    # 2. Protect images and links
    if allow_links:
        def repl_image(match: re.Match[str]) -> str:
            alt, url = match.group(1), match.group(2)
            if not _is_safe_url(url):
                return html.escape(match.group(0), quote=True)
            safe_url = html.escape(url, quote=True)
            safe_alt = html.escape(alt, quote=True)
            return stash(f'<img src="{safe_url}" alt="{safe_alt}" loading="lazy">')

        def repl_link(match: re.Match[str]) -> str:
            label, url = match.group(1), match.group(2)
            if not _is_safe_url(url):
                return _render_inline(label, allow_links=False)
            safe_url = html.escape(url, quote=True)
            inner = _render_inline(label, allow_links=False)
            is_external = url.startswith(("http://", "https://"))
            attrs = ' target="_blank" rel="noopener noreferrer"' if is_external else ""
            return stash(f'<a href="{safe_url}"{attrs}>{inner}</a>')

        cleaned = _IMAGE_RE.sub(repl_image, cleaned)
        cleaned = _LINK_RE.sub(repl_link, cleaned)

    # 3. Escape remaining raw HTML
    escaped = html.escape(cleaned, quote=True)

    # 4. Auto-link bare URLs
    if allow_links:
        def repl_auto_url(match: re.Match[str]) -> str:
            url = match.group(1)
            trailing = ""
            while url and url[-1] in ".,;:!?)":
                trailing = url[-1] + trailing
                url = url[:-1]
            if not url:
                return match.group(1)
            return (
                stash(f'<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>')
                + trailing
            )

        escaped = _AUTO_URL_RE.sub(repl_auto_url, escaped)

    # 5. Emphasis & strikethrough
    escaped = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", escaped)
    escaped = re.sub(r"___(.+?)___", r"<strong><em>\1</em></strong>", escaped)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*(?!\s)(.+?)(?<!\s)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<em>\1</em>", escaped)
    escaped = re.sub(r"~~(.+?)~~", r"<del>\1</del>", escaped)

    # 6. Restore stashed fragments
    for idx, fragment in enumerate(placeholders):
        escaped = escaped.replace(f"\x00PH{idx}\x00", fragment)
    return escaped


def _is_block_start(lines: list[str], idx: int) -> bool:
    """Return True if lines[idx] starts a non-paragraph block element."""
    line = lines[idx]
    if not line.strip():
        return True
    if _FENCE_RE.match(line) or _HEADING_RE.match(line) or _HR_RE.match(line):
        return True
    if _QUOTE_RE.match(line) or _LIST_RE.match(line):
        return True
    if "|" in line and idx + 1 < len(lines) and _TABLE_SEP_RE.match(lines[idx + 1]):
        return True
    return False


def _render_list(lines: list[str], start: int) -> tuple[str, int]:
    """Parse an ordered or unordered list (including nested sublists)."""
    first_match = _LIST_RE.match(lines[start])
    assert first_match is not None
    base_indent = len(first_match.group(1).expandtabs(4))
    is_ordered = first_match.group(2).endswith(".")
    tag = "ol" if is_ordered else "ul"

    items_html: list[str] = []
    idx = start

    while idx < len(lines):
        match = _LIST_RE.match(lines[idx])
        if not match:
            break
        indent = len(match.group(1).expandtabs(4))
        marker = match.group(2)
        item_ordered = marker.endswith(".")
        if indent < base_indent or (indent == base_indent and item_ordered != is_ordered):
            break
        if indent > base_indent:
            sub_html, idx = _render_list(lines, idx)
            if items_html:
                items_html[-1] = items_html[-1][:-5] + "\n" + sub_html + "</li>"
            else:
                items_html.append(f"<li>{sub_html}</li>")
            continue

        item_text = match.group(3)
        idx += 1

        # Collect indented continuation lines that aren't new list items
        cont_lines = [item_text]
        while idx < len(lines):
            nxt = lines[idx]
            if not nxt.strip():
                break
            if _LIST_RE.match(nxt) or _FENCE_RE.match(nxt):
                break
            nxt_indent = len(nxt) - len(nxt.lstrip(" \t"))
            if nxt_indent > base_indent:
                cont_lines.append(nxt.strip())
                idx += 1
            else:
                break

        joined = " ".join(cont_lines)
        task_match = _TASK_RE.match(joined)
        if task_match:
            checked = " checked" if task_match.group(1).lower() == "x" else ""
            body = _render_inline(task_match.group(2))
            li_html = (
                f'<li class="task-item">'
                f'<input type="checkbox" disabled{checked}> {body}'
                f"</li>"
            )
        else:
            li_html = f"<li>{_render_inline(joined)}</li>"

        # Handle nested sublists immediately following this item
        while idx < len(lines):
            sub_match = _LIST_RE.match(lines[idx])
            if sub_match and len(sub_match.group(1).expandtabs(4)) > base_indent:
                sub_html, idx = _render_list(lines, idx)
                li_html = li_html[:-5] + "\n" + sub_html + "</li>"
            else:
                break

        items_html.append(li_html)

    return f"<{tag}>\n" + "\n".join(items_html) + f"\n</{tag}>", idx


def render_markdown(source: str) -> str:
    """Convert Markdown text into sanitized HTML."""
    normalized = source.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = normalized.split("\n")
    blocks: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue

        # Fenced code block
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            fence_char = fence_match.group(1)[0]
            fence_len = len(fence_match.group(1))
            lang = fence_match.group(2)
            idx += 1
            code_lines: list[str] = []
            while idx < total:
                end_line = lines[idx]
                if re.match(rf"^\s{{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$", end_line):
                    idx += 1
                    break
                code_lines.append(end_line)
                idx += 1
            code_escaped = html.escape("\n".join(code_lines), quote=True)
            lang_attr = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            blocks.append(f"<pre><code{lang_attr}>{code_escaped}</code></pre>")
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            blocks.append("<hr>")
            idx += 1
            continue

        # ATX heading
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            content = _render_inline(heading_match.group(2))
            blocks.append(f"<h{level}>{content}</h{level}>")
            idx += 1
            continue

        # Blockquote
        if _QUOTE_RE.match(line):
            quote_lines: list[str] = []
            while idx < total:
                qm = _QUOTE_RE.match(lines[idx])
                if not qm:
                    break
                quote_lines.append(qm.group(1))
                idx += 1
            inner_html = render_markdown("\n".join(quote_lines))
            blocks.append(f"<blockquote>\n{inner_html}\n</blockquote>")
            continue

        # GFM table
        if "|" in line and idx + 1 < total and _TABLE_SEP_RE.match(lines[idx + 1]):
            headers = _split_table_row(line)
            alignments = _parse_table_alignments(lines[idx + 1])
            idx += 2
            rows: list[list[str]] = []
            while idx < total and lines[idx].strip() and "|" in lines[idx]:
                if _is_block_start(lines, idx):
                    break
                rows.append(_split_table_row(lines[idx]))
                idx += 1

            def fmt_cell(tag_name: str, cell_text: str, col_idx: int) -> str:
                align = alignments[col_idx] if col_idx < len(alignments) else ""
                style = f' style="text-align:{align}"' if align else ""
                return f"<{tag_name}{style}>{_render_inline(cell_text)}</{tag_name}>"

            th_html = "".join(fmt_cell("th", cell, c) for c, cell in enumerate(headers))
            body_rows = []
            for row in rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(fmt_cell("td", cell, c) for c, cell in enumerate(padded[:len(headers)]))
                body_rows.append(f"<tr>{tds}</tr>")
            tbody_html = "\n".join(body_rows)
            blocks.append(
                f"<table>\n<thead><tr>{th_html}</tr></thead>\n"
                f"<tbody>\n{tbody_html}\n</tbody>\n</table>"
            )
            continue

        # Lists
        if _LIST_RE.match(line):
            list_html, idx = _render_list(lines, idx)
            blocks.append(list_html)
            continue

        # Paragraph
        para_lines = [line.strip()]
        idx += 1
        while idx < total and not _is_block_start(lines, idx):
            para_lines.append(lines[idx].strip())
            idx += 1
        rendered_para = "<br>\n".join(_render_inline(pl) for pl in para_lines)
        blocks.append(f"<p>{rendered_para}</p>")

    return "\n".join(blocks)
