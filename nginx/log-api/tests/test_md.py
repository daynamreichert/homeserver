"""Tests for the pure Markdown renderer in log-api/md.py."""

from html.parser import HTMLParser
import os
import random
import sys
import unittest
import urllib.parse

LOG_API_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if LOG_API_DIR not in sys.path:
    sys.path.insert(0, LOG_API_DIR)

import md  # noqa: E402


ALLOWED_TAGS = {
    "p", "br", "code", "pre", "strong", "em", "del", "a", "img",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "hr", "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "th", "td", "input",
}
ALLOWED_ATTRS = {
    "a": {"href", "target", "rel"},
    "img": {"src", "alt", "loading"},
    "code": {"class"},
    "li": {"class"},
    "input": {"type", "disabled", "checked"},
    "th": {"style"},
    "td": {"style"},
}
SAFE_SCHEMES = {"http", "https", "mailto", ""}
DANGEROUS_SUBSTRINGS = (
    "<script", "<iframe", "<svg", "<object", "<embed", "<style", "<form",
)


class HtmlSafetyValidator(HTMLParser):
    """Assert rendered HTML only uses the renderer's expected safe tags/attrs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.errors: list[str] = []

    def _validate(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            self.errors.append(f"disallowed tag <{tag}>")
            return
        allowed = ALLOWED_ATTRS.get(tag, set())
        for name, value in attrs:
            lname = name.lower()
            if lname.startswith("on") or lname not in allowed:
                self.errors.append(f"disallowed attr {lname!r} on <{tag}>")
                continue
            value = value or ""
            if lname in ("href", "src"):
                scheme = urllib.parse.urlparse(value).scheme.lower()
                if scheme not in SAFE_SCHEMES:
                    self.errors.append(f"unsafe {lname} scheme {scheme!r}: {value!r}")
                if any(ch in value for ch in ("\n", "\r", "\x00")):
                    self.errors.append(f"control char in {lname}: {value!r}")
            if lname == "style" and value not in (
                "text-align:left", "text-align:right", "text-align:center",
            ):
                self.errors.append(f"unexpected style {value!r}")

    def handle_starttag(self, tag: str, attrs) -> None:
        self._validate(tag, attrs)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self._validate(tag, attrs)

    def handle_comment(self, data: str) -> None:
        self.errors.append(f"unexpected HTML comment: {data!r}")


class MarkdownSafetyTests(unittest.TestCase):
    def assertSafeHtml(self, source: str, rendered: str | None = None) -> str:
        rendered = md.render_markdown(source) if rendered is None else rendered
        lowered = rendered.lower()
        for needle in DANGEROUS_SUBSTRINGS:
            self.assertNotIn(needle, lowered, f"raw tag leaked for {source!r}: {rendered!r}")
        parser = HtmlSafetyValidator()
        parser.feed(rendered)
        parser.close()
        self.assertEqual(parser.errors, [], f"unsafe HTML for {source!r}: {rendered!r}")
        return rendered

    def test_raw_html_is_escaped_in_every_block_context(self) -> None:
        payload = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
        contexts = [
            "{payload}",
            "# {payload}",
            "- {payload}",
            "> {payload}",
            "| head |\n| --- |\n| {payload} |",
            "```html\n{payload}\n```",
            "    {payload}",
            "para **{payload}**",
        ]
        for template in contexts:
            source = template.format(payload=payload)
            rendered = self.assertSafeHtml(source)
            self.assertIn("&lt;", rendered)
            self.assertNotIn("<img", rendered)
            self.assertNotIn("<script", rendered)

    def test_unsafe_link_and_image_schemes_are_rejected(self) -> None:
        unsafe_urls = [
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "vbscript:msgbox(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
        ]
        for url in unsafe_urls:
            with self.subTest(url=url):
                rendered = md.render_markdown(f"[click]({url})")
                self.assertNotIn("<a", rendered)
                self.assertNotIn("href=", rendered)
                self.assertIn("click", rendered)

                rendered_img = md.render_markdown(f"![alt]({url})")
                self.assertNotIn("<img", rendered_img)
                self.assertNotIn("src=", rendered_img)

    def test_safe_link_schemes_and_attribute_escaping(self) -> None:
        rendered = md.render_markdown(
            "[web](https://example.com/a) [mail](mailto:a@example.com) "
            "[rel](/docs/page) [quote](https://example.com/\"onmouseover=\"x)"
        )
        self.assertSafeHtml("[safe]", rendered)
        self.assertIn(
            '<a href="https://example.com/a" target="_blank" rel="noopener noreferrer">web</a>',
            rendered,
        )
        self.assertIn('<a href="mailto:a@example.com">mail</a>', rendered)
        self.assertIn('<a href="/docs/page">rel</a>', rendered)
        self.assertIn("&quot;onmouseover=&quot;", rendered)
        self.assertNotIn('" onmouseover="', rendered)

        img = self.assertSafeHtml("[img]", md.render_markdown(
            '![alt " text](https://example.com/pic.png?a=1&b=2)'
        ))
        self.assertIn(
            '<img src="https://example.com/pic.png?a=1&amp;b=2" '
            'alt="alt &quot; text" loading="lazy">',
            img,
        )

    def test_auto_link_escapes_and_trims_punctuation(self) -> None:
        rendered = self.assertSafeHtml(
            "[auto]", md.render_markdown(
                'See https://example.com/a. and (https://example.org/b?x=1&y=2) '
                'plus https://evil.test/" onclick="alert(1)'
            )
        )
        self.assertIn(
            '<a href="https://example.com/a" target="_blank" '
            'rel="noopener noreferrer">https://example.com/a</a>.',
            rendered,
        )
        self.assertIn(
            '<a href="https://example.org/b?x=1&amp;y=2" target="_blank" '
            'rel="noopener noreferrer">https://example.org/b?x=1&amp;y=2</a>)',
            rendered,
        )
        self.assertIn(
            'href="https://evil.test/&quot" target="_blank" '
            'rel="noopener noreferrer">https://evil.test/&quot</a>;',
            rendered,
        )
        self.assertNotIn(' onclick="', rendered)

    def test_code_spans_and_links_are_not_auto_linked(self) -> None:
        rendered = self.assertSafeHtml(
            "[code]", md.render_markdown(
                "`https://code.example` [https://label.example](https://href.example)"
            )
        )
        self.assertIn("<code>https://code.example</code>", rendered)
        self.assertIn(
            '<a href="https://href.example" target="_blank" '
            'rel="noopener noreferrer">https://label.example</a>',
            rendered,
        )
        self.assertEqual(rendered.count("<a "), 1)

    def test_fenced_code_escapes_content_and_language(self) -> None:
        rendered = self.assertSafeHtml(
            "[fence]", md.render_markdown(
                "```python\nprint('<script>&')\n```\n~~~js\nx = 1\n~~~"
            )
        )
        self.assertIn(
            '<pre><code class="language-python">print(&#x27;&lt;script&gt;&amp;&#x27;)</code></pre>',
            rendered,
        )
        self.assertIn('<pre><code class="language-js">x = 1</code></pre>', rendered)

    def test_null_bytes_do_not_create_placeholder_collisions(self) -> None:
        rendered = self.assertSafeHtml(
            "[null]", md.render_markdown("\x00PH0\x00 *emphasis* `code` <b>x</b>")
        )
        self.assertIn("<em>emphasis</em>", rendered)
        self.assertIn("<code>code</code>", rendered)
        self.assertIn("PH0", rendered)
        self.assertNotIn("<b>", rendered)

    def test_fuzz_random_inputs_never_leak_unsafe_html(self) -> None:
        alphabet = list(
            "<>&\"'`~*_[]()!|:#-./\\=; \t\r\n\x00"
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        )
        rng = random.Random(0xC0FFEE)
        for _ in range(1500):
            source = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 160)))
            self.assertSafeHtml(source)

    def test_fuzz_generated_markdown_contexts_never_leak_unsafe_html(self) -> None:
        payloads = [
            "<script>alert(1)</script>",
            '<img src=x onerror=alert(1)>',
            "[x](javascript:alert(1))",
            "![x](data:text/html,<svg onload=alert(1)>)",
            "https://e.test/\" onmouseover=\"alert(1)",
            "[x](https://e.test/\" onclick=\"alert(1))",
            "<iframe src=javascript:alert(1)>",
            "<!-- comment -->",
        ]
        codelike = ["*", "_", "`", "[", "]", "(", ")", "|", ">", "-", " ", "\n",
                    "#", ":", ";", "!", "~", "\x00", "&", "\\"]
        rng = random.Random(8)
        prefixes = ["", "# ", "## ", "- ", "1. ", "> ", "- [x] ", "| a | b |\n| --- | --- |\n| "]
        for _ in range(500):
            payload = rng.choice(payloads)
            noise = "".join(rng.choice(codelike) for _ in range(rng.randint(0, 20)))
            source = rng.choice(prefixes) + noise + payload + noise
            self.assertSafeHtml(source)


class MarkdownFeatureTests(unittest.TestCase):
    def test_nested_unordered_lists(self) -> None:
        rendered = md.render_markdown("- a\n  - b\n    - c\n- d")
        self.assertEqual(
            rendered,
            "<ul>\n"
            "<li>a\n<ul>\n<li>b\n<ul>\n<li>c</li>\n</ul></li>\n</ul></li>\n"
            "<li>d</li>\n"
            "</ul>",
        )

    def test_mixed_ordered_and_unordered_nested_lists(self) -> None:
        rendered = md.render_markdown(
            "- a\n  1. one\n  2. two\n- b\n1. first\n   - nested\n2. second"
        )
        self.assertEqual(
            rendered,
            "<ul>\n"
            "<li>a\n<ol>\n<li>one</li>\n<li>two</li>\n</ol></li>\n"
            "<li>b</li>\n"
            "</ul>\n"
            "<ol>\n"
            "<li>first\n<ul>\n<li>nested</li>\n</ul></li>\n"
            "<li>second</li>\n"
            "</ol>",
        )

    def test_list_continuation_lines_join_into_item(self) -> None:
        rendered = md.render_markdown("- first line\n  continued\n- second")
        self.assertEqual(
            rendered,
            "<ul>\n<li>first line continued</li>\n<li>second</li>\n</ul>",
        )

    def test_task_lists_render_disabled_checkboxes(self) -> None:
        rendered = md.render_markdown("- [ ] todo\n- [x] done\n- [X] DONE **now**")
        self.assertEqual(
            rendered,
            "<ul>\n"
            '<li class="task-item"><input type="checkbox" disabled> todo</li>\n'
            '<li class="task-item"><input type="checkbox" disabled checked> done</li>\n'
            '<li class="task-item"><input type="checkbox" disabled checked> DONE <strong>now</strong></li>\n'
            "</ul>",
        )

    def test_tables_with_alignment_padding_and_inline_markup(self) -> None:
        source = (
            "| Name | Qty | Note |\n"
            "|:---|:---:|---:|\n"
            "| **A** | 2 | [site](https://example.com) |\n"
            "| B | 3 |\n"
        )
        rendered = md.render_markdown(source)
        self.assertIn(
            '<thead><tr><th style="text-align:left">Name</th>'
            '<th style="text-align:center">Qty</th>'
            '<th style="text-align:right">Note</th></tr></thead>',
            rendered,
        )
        self.assertIn(
            '<tr><td style="text-align:left"><strong>A</strong></td>'
            '<td style="text-align:center">2</td>'
            '<td style="text-align:right"><a href="https://example.com" '
            'target="_blank" rel="noopener noreferrer">site</a></td></tr>',
            rendered,
        )
        self.assertIn(
            '<tr><td style="text-align:left">B</td>'
            '<td style="text-align:center">3</td>'
            '<td style="text-align:right"></td></tr>',
            rendered,
        )

    def test_headings_blockquotes_rules_and_paragraph_breaks(self) -> None:
        rendered = md.render_markdown(
            "## Title\n\nline one\nline two\n\n> quote\n\n---\n"
        )
        self.assertIn("<h2>Title</h2>", rendered)
        self.assertIn("<p>line one<br>\nline two</p>", rendered)
        self.assertIn("<blockquote>\n<p>quote</p>\n</blockquote>", rendered)
        self.assertIn("<hr>", rendered)

    def test_emphasis_and_strikethrough(self) -> None:
        rendered = md.render_markdown(
            "***both*** **bold** *em* ~~gone~~ __strong__ _italic_ snake_case"
        )
        self.assertIn("<strong><em>both</em></strong>", rendered)
        self.assertIn("<strong>bold</strong>", rendered)
        self.assertIn("<em>em</em>", rendered)
        self.assertIn("<del>gone</del>", rendered)
        self.assertIn("<strong>strong</strong>", rendered)
        self.assertIn("<em>italic</em>", rendered)
        self.assertIn("snake_case", rendered)
        self.assertNotIn("snake<em>case</em>", rendered)


if __name__ == "__main__":
    unittest.main()