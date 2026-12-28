"""Tests for page2pdf. Run from the repo root:

    python3 -m unittest discover -s tests -v

Everything here is offline: fixtures are local HTML files and data: images.
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import page2pdf  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ARTICLE = FIXTURES / "article.html"
EMPTY = FIXTURES / "empty.html"
MALFORMED = FIXTURES / "malformed.html"
SCRIPT = str(ROOT / "page2pdf.py")

# 8x8 red square; served over real HTTP by RedirectTests.
PNG_8X8_RED = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGO8Y2PDgA0wYRUdtBIADq8B"
    "ZKyIl7AAAAAASUVORK5CYII="
)


def squash(text: str) -> str:
    """PDF text extraction inserts line breaks and hyphens; compare without space."""
    return re.sub(r"\s+", "", text)


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True, cwd=cwd, timeout=120,
    )


def pdf_text(path) -> str:
    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    # -- happy path ------------------------------------------------------
    def test_basic_conversion(self):
        out = self.tmp / "article.pdf"
        proc = run_cli(str(ARTICLE), "-o", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"wrote {out}", proc.stdout)
        self.assertTrue(out.exists())
        self.assertEqual(out.read_bytes()[:5], b"%PDF-")

        reader = PdfReader(str(out))
        self.assertGreaterEqual(len(reader.pages), 1)
        self.assertIn("The Flame in the Voice", reader.metadata.title)
        text = squash(pdf_text(out))
        for expected in (
            "Leadparagraphwitha",
            "absolute link",
            "bold words",
            "italic words",
            "inline_code()",
            "SectionTwo",
            "Firstbulletitem",
            "Nestedbulletalpha",
            "Nestedbulletbeta",
            "Thirdnumbereditem",
            "Fourthnumbereditem",
            "Quotedparagraphinsideablockquote",
            'defhello():',
            'return"world"',
            "alpha",
            "spanningcelltext",
            "A tiny figure caption",
            "Finalparagraphinthearticle",
        ):
            self.assertIn(squash(expected), text, f"missing from PDF: {expected!r}")

    def test_reading_mode_drops_chrome(self):
        out = self.tmp / "article.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        text = squash(pdf_text(out))
        for junk in ("SITE-NAV-HOME", "SITE-NAV-ABOUT", "SIDEBAR-JUNK",
                     "FOOTER-JUNK", "OUTSIDE-MAIN"):
            self.assertNotIn(junk, text, f"page chrome leaked into PDF: {junk}")

    def test_hidden_content_not_rendered(self):
        # display:none / hidden are the page's own "don't show this" marker;
        # inline spans used to slip straight through into the printed text.
        page = self.tmp / "hidden.html"
        page.write_text(
            "<html><head><title>Hidden Span Test</title></head><body><article>"
            "<p>Visible text with <span style=\"display:none\">HIDDEN_SPAN</span>"
            " and <span hidden>HIDDEN_ATTR</span> and "
            "<span style=\"visibility: hidden\">HIDDEN_VIS</span> inside.</p>"
            "<div style=\"display:none\">HIDDEN_BLOCK</div>"
            "<p>Closing visible line.</p></article></body></html>")
        out = self.tmp / "hidden.pdf"
        proc = run_cli(str(page), "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = squash(pdf_text(out))
        self.assertIn("Visibletextwith", text)
        self.assertIn("Closingvisibleline", text)
        for junk in ("HIDDEN_SPAN", "HIDDEN_ATTR", "HIDDEN_VIS", "HIDDEN_BLOCK"):
            self.assertNotIn(junk, text, f"hidden element rendered: {junk}")

    def test_raw_keeps_whole_body(self):
        out = self.tmp / "raw.pdf"
        proc = run_cli(str(ARTICLE), "-o", str(out), "--raw", "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = squash(pdf_text(out))
        self.assertIn("OUTSIDE-MAIN", text)
        self.assertIn("Finalparagraphinthearticle", text)

    def test_special_characters_survive(self):
        out = self.tmp / "article.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        text = squash(pdf_text(out))
        self.assertIn('5<6&"straightquotes"', text)
        # The escaped <script> tag must come through as literal text, not vanish.
        self.assertIn("alert(1)", text)

    def test_title_printed_once(self):
        # The <h1> matches the cleaned <title>, so the header block must not
        # duplicate it.
        out = self.tmp / "article.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        text = squash(pdf_text(out))
        self.assertEqual(text.count(squash("TheFlameintheVoice")), 1, text[:400])

    def test_title_when_no_matching_h1(self):
        page = self.tmp / "notitle.html"
        page.write_text("<html><head><title>Standalone Doc Title</title></head>"
                        "<body><article><p>Body paragraph only.</p></article></body></html>")
        out = self.tmp / "notitle.pdf"
        proc = run_cli(str(page), "-o", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = squash(pdf_text(out))
        self.assertIn("StandaloneDocTitle", text)
        self.assertIn("Bodyparagraphonly", text)

    def test_links_are_clickable(self):
        out = self.tmp / "article.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        reader = PdfReader(str(out))
        uris = []
        for page in reader.pages:
            for annot in page.get("/Annots") or []:
                obj = annot.get_object()
                action = obj.get("/A") or {}
                if action.get("/URI"):
                    uris.append(action["/URI"])
        self.assertIn("https://example.org/abs", uris)

    def test_image_embedded_and_disabled(self):
        out = self.tmp / "img.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        reader = PdfReader(str(out))
        # Figure image plus the image wrapped in an <a>.
        self.assertGreaterEqual(len(reader.pages[0].images), 2)
        self.assertNotIn("[Wrappediconalt]", squash(pdf_text(out)))

        out2 = self.tmp / "noimg.pdf"
        run_cli(str(ARTICLE), "-o", str(out2), "--no-images", "-q")
        reader2 = PdfReader(str(out2))
        self.assertEqual(len(reader2.pages[0].images), 0)
        # Without the image, the alt text stands in.
        self.assertIn("[Tinyredsquare]", squash(pdf_text(out2)))

    def test_footer_and_no_footer(self):
        out = self.tmp / "foot.pdf"
        run_cli(str(ARTICLE), "-o", str(out), "-q")
        self.assertIn("Page 1 of 1", pdf_text(out))

        out2 = self.tmp / "nofoot.pdf"
        run_cli(str(ARTICLE), "-o", str(out2), "--no-footer", "-q")
        self.assertNotIn("Page 1 of", pdf_text(out2))

    def test_default_output_name_from_title(self):
        proc = run_cli(str(ARTICLE), "-q", cwd=str(self.tmp))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = self.tmp / "the-flame-in-the-voice.pdf"
        self.assertTrue(expected.exists(), list(self.tmp.iterdir()))

    def test_output_directory_gets_derived_name(self):
        proc = run_cli(str(ARTICLE), "-o", str(self.tmp) + "/", "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.tmp / "the-flame-in-the-voice.pdf").exists())

    def test_stdout_output(self):
        proc = subprocess.run(
            [sys.executable, SCRIPT, str(ARTICLE), "-o", "-"],
            capture_output=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout[:5], b"%PDF-")
        self.assertIn(b"wrote 1 page", proc.stderr)

    def test_paper_and_font_size_flags(self):
        out = self.tmp / "a4.pdf"
        proc = run_cli(str(ARTICLE), "-o", str(out), "--paper", "a4",
                       "--margin", "2cm", "--font-size", "12", "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader = PdfReader(str(out))
        box = reader.pages[0].mediabox
        self.assertAlmostEqual(float(box.width), 595.2756, places=1)
        self.assertAlmostEqual(float(box.height), 841.8898, places=1)

    def test_malformed_html_still_converts(self):
        out = self.tmp / "broken.pdf"
        proc = run_cli(str(MALFORMED), "-o", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = squash(pdf_text(out))
        self.assertIn("Unclosedparagraphone", text)
        self.assertIn("looseitemone", text)
        self.assertIn("brokencell", text)

    def test_richer_h1_suppresses_duplicate_title(self):
        page = self.tmp / "subset.html"
        # Tagline before the h1, like a hero block: the h1 still counts for dedup.
        page.write_text(
            "<html><head><title>Natalie Spiva</title></head><body><main><article>"
            "<p>tagline first</p>"
            "<h1>Natalie Cole-Clift Spiva <a class=\"headerlink\" href=\"#x\">¶</a></h1>"
            "<p>Paragraph text here.</p></article></main></body></html>")
        out = self.tmp / "subset.pdf"
        proc = run_cli(str(page), "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = squash(pdf_text(out))
        self.assertEqual(text.count("NatalieCole-CliftSpiva"), 1)
        self.assertNotIn("¶", text)
        self.assertIn("Paragraphtexthere", text)

    def test_table_cell_block_children_are_separated(self):
        # A cell holding a list or two paragraphs must not run the words
        # together: "alpha" "beta" is two cells' worth of text, not "alphabeta".
        page = self.tmp / "cells.html"
        page.write_text(
            "<html><head><title>Cell Blocks</title></head><body><article>"
            "<table><tr><th>Col</th><th>Other</th></tr>"
            "<tr><td><ul><li>alpha</li><li>beta</li></ul></td>"
            "<td><p>first para</p><p>second para</p></td></tr></table>"
            "</article></body></html>")
        out = self.tmp / "cells.pdf"
        proc = run_cli(str(page), "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Don't squash: the separation is the newline between items.
        text = pdf_text(out)
        self.assertIn("alpha\nbeta", text)
        self.assertIn("first para\nsecond para", text)

    # -- failures --------------------------------------------------------
    def test_missing_file_exits_1(self):
        proc = run_cli(str(self.tmp / "nope.html"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no such file", proc.stderr)

    def test_empty_page_exits_3_without_writing_file(self):
        out = self.tmp / "empty.pdf"
        proc = run_cli(str(EMPTY), "-o", str(out))
        self.assertEqual(proc.returncode, 3)
        self.assertIn("no readable content", proc.stderr)
        self.assertFalse(out.exists())

    def test_bad_font_size_exits_2(self):
        proc = run_cli(str(ARTICLE), "--font-size", "99")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--font-size", proc.stderr)

    def test_bad_timeout_exits_2(self):
        # urllib3 raised a raw ValueError traceback for <= 0; a bad flag
        # should be a usage error like --font-size.
        for bad in ("0", "-1"):
            proc = run_cli(str(ARTICLE), "--timeout", bad)
            self.assertEqual(proc.returncode, 2, (bad, proc.stderr))
            self.assertIn("--timeout", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_missing_output_dir_exits_1(self):
        proc = run_cli(str(ARTICLE), "-o", str(self.tmp / "nope" / "x.pdf"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("output directory does not exist", proc.stderr)

    def test_non_file_directory_input_exits_1(self):
        proc = run_cli(str(self.tmp))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is a directory", proc.stderr)


def _meta_stub(content: str, title: str = "Redirecting", body: str = "Redirecting...") -> bytes:
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{title}</title>"
        f'<meta http-equiv="refresh" content="{content}">'
        f"</head><body><p>{body}</p></body></html>"
    ).encode("utf-8")


class RedirectTests(unittest.TestCase):
    """Real HTTP on 127.0.0.1 so redirects are followed end to end.

    requests follows redirects on its own, but the whole point here is that the
    base URL (for relative links/images) and the displayed source URL must be
    the *final* URL, not the one typed on the command line.
    """

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        page = (
            '<!doctype html><html><head><meta charset="utf-8">'
            "<title>Redirected Article</title></head><body>"
            '<main><article><h1>Redirected Article</h1>'
            '<p>Body text with a <a href="more.html">relative link</a>, a '
            '<a href="/docs/root.html">root-relative link</a>, and a '
            '<a href="../up.html">parent-relative link</a>.</p>'
            '<figure><img src="pic.png" alt="Local pic">'
            "<figcaption>pic caption</figcaption></figure>"
            "</article></main></body></html>"
        ).encode("utf-8")

        # latin-1 body with C1 bytes the detector cannot place, so only a
        # declared charset (header or meta) decodes "Café crème" correctly.
        latin1_body = (
            '<!doctype html><html><head>{head}<title>Latin One Page</title>'
            "</head><body><article><p>Café crème \x81\x8d costs 5 EUR.</p>"
            "</article></body></html>"
        )

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output clean
                pass

            def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/start":
                    self._send(302, extra={"Location": "/articles/real.html"})
                elif path == "/chain1":
                    self._send(301, extra={"Location": "/chain2"})
                elif path == "/chain2":
                    self._send(302, extra={"Location": "/articles/real.html"})
                elif path == "/loop":
                    self._send(302, extra={"Location": "/loop"})
                elif path == "/meta":
                    self._send(200, _meta_stub("0; url=/articles/real.html"))
                elif path == "/articles/meta-relative.html":
                    self._send(200, _meta_stub("0; URL='real.html'"))
                elif path == "/meta-to-chain":
                    self._send(200, _meta_stub("0; url=/chain1"))
                elif path == "/meta-loop-a":
                    self._send(200, _meta_stub("0; url=/meta-loop-b"))
                elif path == "/meta-loop-b":
                    self._send(200, _meta_stub("0; url=/meta-loop-a"))
                elif path == "/meta-self":
                    self._send(200, _meta_stub("5; url=/meta-self",
                                               title="Self Refresh Page",
                                               body="SELF-REFRESH-CONTENT"))
                elif path == "/meta-slow":
                    self._send(200, _meta_stub("3600; url=/articles/real.html",
                                               title="Slow Refresh Page",
                                               body="SLOW-REFRESH-CONTENT"))
                elif path == "/articles/real.html":
                    self._send(200, page)
                elif path == "/latin1/declared":
                    self._send(
                        200,
                        latin1_body.format(head="").encode("iso-8859-1"),
                        ctype="text/html; charset=iso-8859-1",
                    )
                elif path == "/latin1/meta":
                    self._send(
                        200,
                        latin1_body.format(head='<meta charset="iso-8859-1">').encode("iso-8859-1"),
                        ctype="text/html",
                    )
                elif path == "/articles/pic.png":
                    self._send(200, PNG_8X8_RED, ctype="image/png")
                else:
                    self._send(404, b"not found", ctype="text/plain")

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _uris(self, path):
        reader = PdfReader(str(path))
        uris = []
        for page in reader.pages:
            for annot in page.get("/Annots") or []:
                action = annot.get_object().get("/A") or {}
                if action.get("/URI"):
                    uris.append(action["/URI"])
        return reader, uris

    def test_redirect_uses_final_url_as_base(self):
        out = self.tmp / "start.pdf"
        proc = run_cli(self.base + "/start", "-o", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        reader, uris = self._uris(out)
        final = self.base + "/articles/real.html"
        # Relative links resolve against the redirected-to URL, not /start.
        self.assertIn(self.base + "/articles/more.html", uris)
        self.assertIn(self.base + "/docs/root.html", uris)
        self.assertIn(self.base + "/up.html", uris)
        self.assertFalse(any("/start" in u for u in uris), uris)

        # Relative image loaded from the final directory.
        self.assertGreaterEqual(len(reader.pages[0].images), 1)

        # Title, header/source URL and footer all show the final URL.
        self.assertIn("Redirected Article", reader.metadata.title)
        text = pdf_text(out)
        self.assertIn(final, text)
        self.assertNotIn("/start", text)
        self.assertIn("Page 1 of 1", text)

    def test_redirect_chain(self):
        out = self.tmp / "chain.pdf"
        proc = run_cli(self.base + "/chain1", "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader, uris = self._uris(out)
        self.assertIn(self.base + "/articles/more.html", uris)
        self.assertGreaterEqual(len(reader.pages[0].images), 1)
        self.assertIn(self.base + "/articles/real.html", pdf_text(out))

    def test_redirect_loop_exits_1(self):
        out = self.tmp / "loop.pdf"
        proc = run_cli(self.base + "/loop", "-o", str(out))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("fetch failed", proc.stderr)
        self.assertFalse(out.exists())

    def test_http_404_exits_1(self):
        out = self.tmp / "404.pdf"
        proc = run_cli(self.base + "/does-not-exist", "-o", str(out))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("HTTP 404", proc.stderr)
        self.assertFalse(out.exists())

    def test_declared_latin1_charset_is_trusted(self):
        # An explicit charset=iso-8859-1 used to be discarded as if it were
        # requests' made-up default, so "Café crème" printed as "Caf■ cr■me".
        for path in ("/latin1/declared", "/latin1/meta"):
            out = self.tmp / (path.strip("/").replace("/", "-") + ".pdf")
            proc = run_cli(self.base + path, "-o", str(out), "-q")
            self.assertEqual(proc.returncode, 0, (path, proc.stderr))
            text = pdf_text(out)
            self.assertIn("Café crème", text, path)
            self.assertNotIn("\ufffd", text, path)

    # -- meta-refresh redirects -----------------------------------------
    def test_meta_refresh_followed(self):
        out = self.tmp / "meta.pdf"
        proc = run_cli(self.base + "/meta", "-o", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        reader, uris = self._uris(out)
        final = self.base + "/articles/real.html"
        self.assertIn(self.base + "/articles/more.html", uris)
        self.assertNotIn("/meta", "".join(uris))
        self.assertGreaterEqual(len(reader.pages[0].images), 1)
        self.assertIn("Redirected Article", reader.metadata.title)
        text = pdf_text(out)
        self.assertIn(final, text)
        self.assertNotIn("/meta", text)

    def test_meta_refresh_relative_url(self):
        out = self.tmp / "metarel.pdf"
        proc = run_cli(self.base + "/articles/meta-relative.html", "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader, uris = self._uris(out)
        # "real.html" resolved against its own directory, URL quoted with '
        self.assertIn(self.base + "/articles/more.html", uris)
        self.assertIn("Redirected Article", reader.metadata.title)
        self.assertIn(self.base + "/articles/real.html", pdf_text(out))

    def test_meta_refresh_into_http_redirect_chain(self):
        out = self.tmp / "metachain.pdf"
        proc = run_cli(self.base + "/meta-to-chain", "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader, uris = self._uris(out)
        self.assertIn(self.base + "/articles/more.html", uris)
        self.assertIn("Redirected Article", reader.metadata.title)

    def test_meta_refresh_loop_exits_1(self):
        out = self.tmp / "metaloop.pdf"
        proc = run_cli(self.base + "/meta-loop-a", "-o", str(out))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("meta refresh loop", proc.stderr)
        self.assertFalse(out.exists())

    def test_short_self_refresh_is_a_reload_not_redirect(self):
        out = self.tmp / "metaself.pdf"
        proc = run_cli(self.base + "/meta-self", "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader = PdfReader(str(out))
        self.assertIn("Self Refresh Page", reader.metadata.title)
        self.assertIn("SELF-REFRESH-CONTENT", squash(pdf_text(out)))

    def test_long_delay_refresh_not_followed(self):
        out = self.tmp / "metaslow.pdf"
        proc = run_cli(self.base + "/meta-slow", "-o", str(out), "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reader = PdfReader(str(out))
        self.assertIn("Slow Refresh Page", reader.metadata.title)
        self.assertIn("SLOW-REFRESH-CONTENT", squash(pdf_text(out)))


class UnitTests(unittest.TestCase):
    def test_clean_title(self):
        self.assertEqual(
            page2pdf.clean_title("The Flame in the Voice — Example Site"),
            "The Flame in the Voice",
        )
        self.assertEqual(page2pdf.clean_title("A Page Title | Site"),
                         "A Page Title | Site")  # head too short to be a title
        self.assertEqual(page2pdf.clean_title("Plain title"), "Plain title")
        self.assertEqual(page2pdf.clean_title("  spaced\n\nout  "), "spaced out")

    def test_extract_title_falls_back_to_h1(self):
        soup = page2pdf.make_soup("<html><body><h1>Heading As Title</h1><p>x</p></body></html>")
        self.assertEqual(page2pdf.extract_title(soup), "Heading As Title")

    def test_parse_length(self):
        self.assertEqual(page2pdf.parse_length("0.75"), 54.0)
        self.assertEqual(page2pdf.parse_length("0.75in"), 54.0)
        self.assertAlmostEqual(page2pdf.parse_length("2cm"), 56.6929, places=3)
        self.assertEqual(page2pdf.parse_length("20mm"), 72.0 * 20 / 25.4)
        self.assertEqual(page2pdf.parse_length("72pt"), 72.0)
        with self.assertRaises(Exception):
            page2pdf.parse_length("abc")

    def test_derive_output_name(self):
        self.assertEqual(
            page2pdf.derive_output_name("My Great Article!", "https://x.test/a/b"),
            "my-great-article.pdf",
        )
        self.assertEqual(
            page2pdf.derive_output_name("", "https://x.test/some/page.html"),
            "some-page.pdf",
        )
        self.assertEqual(page2pdf.derive_output_name("", "https://x.test/"), "x-test.pdf")

    def test_resolve_ref_uses_base_url(self):
        soup = page2pdf.make_soup("<html><body><p>x</p></body></html>")
        builder = page2pdf.Builder(
            base_url="https://example.com/dir/page.html",
            session=None, embed_images=False,
            frame_width=400, frame_height=600, base_styles={},
        )
        self.assertEqual(builder.resolve_ref("/a/b"), "https://example.com/a/b")
        self.assertEqual(builder.resolve_ref("rel.html"), "https://example.com/dir/rel.html")
        self.assertEqual(builder.resolve_ref("mailto:a@b.c"), "mailto:a@b.c")
        self.assertIsNone(builder.resolve_ref("#section"))
        self.assertIsNone(builder.resolve_ref("javascript:void(0)"))
        self.assertIsNone(builder.resolve_ref("ftp://example.com/f"))
        self.assertIsNone(builder.resolve_ref(None))
        self.assertIsNone(builder.resolve_ref("   "))

    def test_inline_renderer_escapes_and_forms_tags(self):
        soup = page2pdf.make_soup(
            "<p>a <b>b</b> <a href='/x'>link</a> <code>c</code> 1 &lt; 2<br>next</p>")
        builder = page2pdf.Builder(
            base_url="https://e.test/p/", session=None, embed_images=False,
            frame_width=400, frame_height=600, base_styles={}, base_size=10.5,
        )
        markup = builder.inline(soup.find("p"))
        self.assertIn("<b>b</b>", markup)
        self.assertIn('href="https://e.test/x"', markup)
        self.assertIn('<font name="Courier"', markup)
        self.assertIn("1 &lt; 2", markup)
        self.assertIn("<br/>", markup)
        self.assertNotIn("<a ", markup)

    def test_meta_refresh_target_parsing(self):
        def target(html):
            return page2pdf.meta_refresh_target(page2pdf.make_soup(html))

        self.assertEqual(
            target('<meta http-equiv="refresh" content="0; url=/next.html">'),
            (0.0, "/next.html"),
        )
        self.assertEqual(
            target("<meta http-equiv=REFRESH content=\"3;URL='/a b/c.html'\">"),
            (3.0, "/a b/c.html"),
        )
        self.assertEqual(
            target('<meta http-equiv="refresh" content="0;url=https://x.test/y">'),
            (0.0, "https://x.test/y"),
        )
        # Bare delay = reload, not a redirect; junk and missing content = None.
        self.assertIsNone(target('<meta http-equiv="refresh" content="5">'))
        self.assertIsNone(target('<meta http-equiv="refresh" content="soon">'))
        self.assertIsNone(target('<meta http-equiv="refresh">'))
        self.assertIsNone(target('<meta charset="utf-8">'))

    def test_strip_junk_keeps_article_header(self):
        soup = page2pdf.make_soup(
            "<html><body><header><p>PAGE-HEADER</p></header>"
            "<article><header><h1>ARTICLE TITLE</h1></header>"
            "<p>body</p></article><footer><p>PAGE-FOOTER</p></footer></body></html>")
        page2pdf.strip_junk(soup)
        text = soup.get_text()
        self.assertNotIn("PAGE-HEADER", text)
        self.assertNotIn("PAGE-FOOTER", text)
        self.assertIn("ARTICLE TITLE", text)


if __name__ == "__main__":
    unittest.main()
