#!/usr/bin/env python3
# page2pdf — download an HTML page and write a clean PDF of its content.
#
# Why this exists: printing from a browser drags in nav bars, cookie banners and
# ads, and turns a two-paragraph article into a forty-page mess. This pulls the
# content out of the page (title, headings, paragraphs, lists, code, tables,
# links) and lays it out with reportlab. No browser, no chromium, no JS.

from __future__ import annotations

import argparse
import base64
import io
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit
from xml.sax.saxutils import escape as _xml_escape, quoteattr

__version__ = "0.1.0"

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) page2pdf/{0} "
    "(+https://github.com/spivanatalie64/page2pdf)".format(__version__)
)

# Width/height of nothing useful. Network failures and bad image bytes are
# expected on real pages, so these paths fall back silently for images.
IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGE_BUDGET_BYTES = 40 * 1024 * 1024
IMAGE_MAX_HEIGHT_PT = 6.5 * 72

LINK_COLOR = "#0b57d0"

# Page chrome. These never belong in a reading copy.
# header/footer are handled carefully in strip_junk: an article's own <header>
# often holds the headline, so only page-level ones get dropped.
JUNK_TAGS = {
    "script", "style", "noscript", "template", "nav", "header", "footer",
    "aside", "form", "input", "button", "select", "textarea", "option",
    "iframe", "svg", "canvas", "video", "audio", "embed", "object", "param",
    "map", "area", "dialog", "menu",
}

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

# Elements that start a new flowable rather than joining the current inline run.
BLOCK_TAGS = {
    "address", "article", "blockquote", "body", "center", "dd", "details", "div",
    "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "img", "li", "main", "ol", "p", "pre",
    "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}

SEPARATORS = (" | ", " :: ", " — ", " – ", " » ", " · ")


def collapse(text: str) -> str:
    """Collapse all runs of whitespace (including nbsp/zero-width) to one space."""
    return re.sub(r"[\s\u200b\ufeff]+", " ", text)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _fail(message: str, code: int = 1) -> "NoReturn":  # noqa: F821
    print(f"page2pdf: {message}", file=sys.stderr)
    raise SystemExit(code)


# --------------------------------------------------------------------------
# CLI argument helpers
# --------------------------------------------------------------------------

_LENGTH_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(in|cm|mm|pt|px)?\s*$")
_UNIT_PT = {"in": 72.0, "cm": 72.0 / 2.54, "mm": 72.0 / 25.4, "pt": 1.0, "px": 0.75}


def parse_length(value: str) -> float:
    """Accept 0.75 (inches), 0.75in, 2cm, 20mm, 72pt, 96px — return points."""
    m = _LENGTH_RE.match(value or "")
    if not m:
        raise argparse.ArgumentTypeError(
            f"bad length {value!r}: use e.g. 0.75in, 2cm, 20mm, 72pt"
        )
    return float(m.group(1)) * _UNIT_PT[m.group(2) or "in"]


def _paper_size(name: str):
    from reportlab.lib.pagesizes import A3, A4, legal, letter

    return {"letter": letter, "a4": A4, "legal": legal, "a3": A3}[name]


# --------------------------------------------------------------------------
# Fetching / loading
# --------------------------------------------------------------------------

def _header_charset(headers) -> str | None:
    """Charset explicitly declared in the Content-Type header, or None.

    Read it out of the header instead of using resp.encoding: requests fills
    in ISO-8859-1 for text/* with no charset (the old RFC 2616 default), so
    resp.encoding cannot tell a real declaration from that fallback. The old
    code dropped every ISO-8859-1, which turned a declared latin-1 page into
    "Caf■ cr■me" whenever the detector could not guess better.
    """
    m = re.search(r"""charset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""",
                  headers.get("Content-Type", ""), re.I)
    return m.group(1) if m else None


def _decode_html(data: bytes, header_charset: str | None,
                 fallback_charset: str | None = None) -> str:
    encoding = header_charset
    if not encoding:
        # Read the <meta charset> out of the head before falling back. It wins
        # over detection the way it does in a browser.
        head = data[:4096].decode("ascii", errors="ignore")
        m = re.search(r"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""", head, re.I)
        if m:
            encoding = m.group(1)
    if not encoding:
        encoding = fallback_charset
    try:
        return data.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


@dataclass
class LoadedPage:
    html: str
    base_url: str | None      # for resolving relative links/images
    display_url: str | None   # what goes in the PDF header/footer
    session: object | None    # requests.Session, kept for image fetches


def _get_html(session, url: str, timeout: float) -> tuple[str, str]:
    """GET one http(s) URL and return (html, final_url_after_http_redirects)."""
    import requests

    try:
        resp = session.get(url, timeout=timeout)
    except requests.RequestException as exc:
        _fail(f"fetch failed: {exc}")
    if resp.status_code >= 400:
        _fail(f"fetch failed: HTTP {resp.status_code} {resp.reason}")
    ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    # Catch PDFs/images handed to us as a URL before bs4 makes soup out of them.
    if ctype and ctype not in ("text/html", "application/xhtml+xml") \
            and not ctype.startswith("text/"):
        _fail(f"not an HTML page (Content-Type: {ctype})")
    # Explicit header charset first, then <meta charset>, then the detector's
    # guess. resp.encoding is deliberately not used here: it carries requests'
    # made-up ISO-8859-1 default and cannot be told apart from a declaration.
    return _decode_html(resp.content, _header_charset(resp.headers),
                        resp.apparent_encoding), resp.url


def load_page(source: str, args) -> LoadedPage:
    source = source.strip()
    parsed = urlsplit(source)

    if parsed.scheme in ("http", "https"):
        import requests

        session = requests.Session()
        session.headers.update({
            "User-Agent": args.user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Encoding": "gzip, deflate",
        })
        html, final_url = _get_html(session, source, args.timeout)
        return LoadedPage(html, final_url, final_url, session)

    # Local path or file:// — offline runs and the test suite go through here.
    if parsed.scheme == "file":
        path = unquote(parsed.path)
    elif parsed.scheme and not os.path.exists(source):
        _fail(f"unsupported URL scheme: {parsed.scheme}")
    else:
        path = source
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        _fail(f"no such file: {path}")
    if os.path.isdir(path):
        _fail(f"is a directory, not an HTML file: {path}")
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        _fail(f"cannot read {path}: {exc}")
    return LoadedPage(_decode_html(data, None), None, None, None)


def make_soup(html: str):
    from bs4 import BeautifulSoup

    # lxml is faster and tolerates broken markup better; html.parser is the
    # fallback for minimal environments.
    try:
        import lxml  # noqa: F401
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


# Meta-refresh is the web's oldest redirect: a <meta http-equiv="refresh"> in
# the head, usually a whole page whose only job is to send you elsewhere.
# Only short delays are treated as redirects; a page that reloads itself after
# an hour is page behaviour, not a hop.
META_REFRESH_MAX_DELAY = 10.0
META_REFRESH_MAX_HOPS = 5

_REFRESH_CONTENT_RE = re.compile(
    r"""^\s*([0-9]*\.?[0-9]+)\s*(?:[;,]\s*(?:url\s*=\s*)?(.*))?$""", re.I | re.S
)


def meta_refresh_target(soup) -> tuple[float, str] | None:
    """Find <meta http-equiv="refresh" content="N; url=TARGET">.

    Returns (delay_seconds, target_url) when there is a target, else None.
    A bare "content=N" is a reload of the same page, not a redirect.
    """
    for meta in soup.find_all("meta"):
        if (meta.get("http-equiv") or "").strip().lower() != "refresh":
            continue
        content = collapse(meta.get("content") or "").strip()
        m = _REFRESH_CONTENT_RE.match(content)
        if not m:
            continue
        try:
            delay = float(m.group(1))
        except ValueError:
            continue
        target = (m.group(2) or "").strip()
        # Real-world markup writes url='x.html', url="x.html", or URL=x.html
        target = target.strip("'\"<> \t\r\n")
        if target:
            return delay, target
    return None


def follow_meta_refresh(page: LoadedPage, soup, args) -> tuple[LoadedPage, object]:
    """Follow meta-refresh stubs, loop-guarded, and re-parse the final page.

    The hop count is capped and visited URLs are remembered so a redirect page
    pointing at itself (or a pair pointing at each other) fails loudly instead
    of spinning.
    """
    # Local files have no session to fetch the next hop with.
    if page.session is None:
        return page, soup
    seen = {page.display_url}
    hops = 0
    while True:
        found = meta_refresh_target(soup)
        if not found:
            return page, soup
        delay, target = found
        if delay > META_REFRESH_MAX_DELAY:
            return page, soup
        try:
            nxt = urljoin(page.base_url or page.display_url or "", target)
            scheme = urlsplit(nxt).scheme.lower()
        except ValueError:
            return page, soup
        if scheme not in ("http", "https"):
            return page, soup
        if nxt == page.display_url:
            # Refresh to itself: a reload, not a redirect.
            return page, soup
        if nxt in seen:
            _fail(f"meta refresh loop: {nxt}")
        hops += 1
        if hops > META_REFRESH_MAX_HOPS:
            _fail(f"too many meta refresh redirects (>{META_REFRESH_MAX_HOPS})")
        html, final_url = _get_html(page.session, nxt, args.timeout)
        page = LoadedPage(html, final_url, final_url, page.session)
        soup = make_soup(html)
        seen.add(page.display_url)


# --------------------------------------------------------------------------
# Content extraction: title, junk stripping, content root
# --------------------------------------------------------------------------

def clean_title(raw: str) -> str:
    """Drop a trailing site name ("Article Title — Site") only when what is
    left is actually a title and the tail looks like a brand, not a subtitle."""
    text = collapse(raw).strip()
    for sep in SEPARATORS:
        if sep in text:
            head, _, tail = text.partition(sep)
            head, tail = head.strip(), tail.strip()
            if len(head) >= 15 and 0 < len(tail) <= 50:
                return head
    return text


def extract_title(soup) -> str:
    raw = ""
    if soup.title is not None:
        raw = soup.title.get_text()
    if not raw.strip():
        h1 = soup.find("h1")
        if h1 is not None:
            raw = h1.get_text()
    return clean_title(raw)


def strip_junk(soup) -> None:
    """Remove page chrome in place.

    An article's own <header> usually carries the headline, so only headers and
    footers outside <article> are treated as site chrome. Everything else in
    JUNK_TAGS is always dropped.
    """
    for el in list(soup.find_all(list(JUNK_TAGS))):
        if getattr(el, "decomposed", False):
            continue
        if el.name in ("header", "footer") and el.find_parent("article") is not None:
            continue
        el.decompose()


def _text_len(el) -> int:
    return len(collapse(el.get_text(" ", strip=True)))


def select_content_root(soup, raw: bool = False):
    """Pick where the article lives: main → [role=main] → article → body."""
    body = soup.body or soup
    if raw:
        return body
    main = soup.find("main") or soup.find(attrs={"role": "main"})
    if main is not None and _text_len(main) >= 100:
        return main
    articles = soup.find_all("article")
    if len(articles) == 1 and _text_len(articles[0]) >= 100:
        return articles[0]
    # Multiple <article> cards or nothing better: keep the whole body so a
    # listing page doesn't lose everything after the first card.
    return body


# --------------------------------------------------------------------------
# reportlab plumbing
# --------------------------------------------------------------------------

def _register_font_families() -> None:
    from reportlab.pdfbase.pdfmetrics import registerFontFamily

    # Without these, <b>/<i> inside a <font name="Courier"> run resolves to the
    # wrong face or throws.
    registerFontFamily("Helvetica", normal="Helvetica", bold="Helvetica-Bold",
                       italic="Helvetica-Oblique", boldItalic="Helvetica-BoldOblique")
    registerFontFamily("Courier", normal="Courier", bold="Courier-Bold",
                       italic="Courier-Oblique", boldItalic="Courier-BoldOblique")
    registerFontFamily("Times", normal="Times-Roman", bold="Times-Bold",
                       italic="Times-Italic", boldItalic="Times-BoldItalic")


def _make_base_styles(base: float, frame_height: float) -> dict:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.styles import ParagraphStyle

    lead = round(base * 1.42, 2)
    ink = colors.HexColor("#1a1a1a")
    st = {}
    st["body"] = ParagraphStyle(
        "body", fontName="Helvetica", fontSize=base, leading=lead, textColor=ink,
        spaceBefore=0, spaceAfter=round(base * 0.65, 2), alignment=TA_LEFT,
    )
    st["quote"] = ParagraphStyle(
        "quote", parent=st["body"], fontName="Helvetica-Oblique",
        textColor=colors.HexColor("#3d3d3d"), leftIndent=14,
        spaceBefore=2, spaceAfter=round(base * 0.6, 2),
    )
    st["caption"] = ParagraphStyle(
        "caption", parent=st["body"], fontName="Helvetica-Oblique",
        fontSize=max(base - 1.5, 6.5), leading=round(lead * 0.9, 2),
        textColor=colors.HexColor("#555555"), spaceAfter=4,
    )
    st["title"] = ParagraphStyle(
        "title", fontName="Helvetica-Bold", fontSize=round(base * 1.9, 2),
        leading=round(base * 2.3, 2), textColor=colors.HexColor("#111111"),
        spaceAfter=6,
    )
    st["url"] = ParagraphStyle(
        "url", fontName="Helvetica", fontSize=max(base - 2, 7),
        leading=round(max(base - 2, 7) * 1.4, 2),
        textColor=colors.HexColor("#666666"), spaceAfter=2,
    )
    st["bullet"] = ParagraphStyle(
        "bullet", parent=st["body"], leftIndent=18, bulletIndent=6,
        bulletFontName="Helvetica", bulletFontSize=base,
        spaceAfter=round(base * 0.35, 2),
    )
    st["table"] = ParagraphStyle(
        "table", parent=st["body"], fontSize=max(base - 1, 7),
        leading=round(max(base - 1, 7) * 1.3, 2), spaceAfter=0,
    )
    st["table_header"] = ParagraphStyle(
        "table_header", parent=st["table"], fontName="Helvetica-Bold",
    )
    st["pre"] = ParagraphStyle(
        "pre", fontName="Courier", fontSize=max(base - 0.8, 7),
        leading=round(max(base - 0.8, 7) * 1.3, 2), textColor=colors.HexColor("#111111"),
        backColor=colors.HexColor("#f4f4f4"), borderPadding=5,
        borderWidth=0.5, borderColor=colors.HexColor("#dddddd"),
        spaceBefore=4, spaceAfter=round(base * 0.8, 2),
    )
    heading_scale = {1: 1.75, 2: 1.4, 3: 1.2, 4: 1.08, 5: 1.0, 6: 0.94}
    for lvl, mult in heading_scale.items():
        before = lead * (1.5 if lvl == 1 else 1.1 if lvl == 2 else 0.9)
        st[f"h{lvl}"] = ParagraphStyle(
            f"h{lvl}", fontName="Helvetica-Bold", fontSize=round(base * mult, 2),
            leading=round(base * mult * 1.28, 2), textColor=colors.HexColor("#111111"),
            spaceBefore=round(before, 2), spaceAfter=round(lead * 0.35, 2),
        )
    return st


class _NumberedCanvas:
    """Deferred canvas so the footer can say 'Page X of Y'."""

    @staticmethod
    def make(footer):
        from reportlab.pdfgen import canvas as _canvas

        class NumberedCanvas(_canvas.Canvas):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._saved_page_states = []
                self._page2pdf_footer = footer

            def showPage(self):
                self._saved_page_states.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                total = len(self._saved_page_states)
                for state in self._saved_page_states:
                    self.__dict__.update(state)
                    if self._page2pdf_footer is not None:
                        self._page2pdf_footer(self, total)
                    super().showPage()
                super().save()

        return NumberedCanvas


# --------------------------------------------------------------------------
# The DOM → flowables walker
# --------------------------------------------------------------------------

@dataclass
class Builder:
    base_url: str | None
    session: object | None
    embed_images: bool
    frame_width: float
    frame_height: float
    base_styles: dict
    story: list = field(default_factory=list)
    emitted: bool = False
    h1_texts: list = field(default_factory=list)
    _styles: dict = field(default_factory=dict)
    _image_budget: int = IMAGE_BUDGET_BYTES
    base_size: float = 10.5

    # -- style cache ------------------------------------------------------
    def style(self, kind: str, indent: float = 0.0, quote: bool = False):
        from reportlab.lib import colors
        from reportlab.lib.styles import ParagraphStyle

        if quote and kind == "body":
            kind = "quote"
        key = (kind, indent, quote)
        st = self._styles.get(key)
        if st is not None:
            return st
        base = self.base_styles[kind]
        changes = {}
        if indent:
            changes["leftIndent"] = base.leftIndent + indent
            if kind == "bullet":
                changes["bulletIndent"] = base.bulletIndent + indent
        if quote and kind.startswith("h"):
            changes["textColor"] = colors.HexColor("#3d3d3d")
        st = ParagraphStyle(f"{kind}-{indent:g}-{int(quote)}", parent=base, **changes)
        self._styles[key] = st
        return st

    # -- emit helpers -----------------------------------------------------
    def _emit(self, flowable) -> None:
        self.story.append(flowable)
        self.emitted = True

    def _has_text(self, markup: str) -> bool:
        visible = re.sub(r"<[^>]+>", "", markup)
        visible = re.sub(r"&[a-zA-Z]+;|&#\d+;", "", visible)
        return bool(visible.strip())

    def _safe_para(self, markup: str, style, bullet: str | None = None):
        from reportlab.platypus import Paragraph

        try:
            return Paragraph(markup, style, bulletText=bullet)
        except Exception:
            # Our markup is generated and escaped, so this is a last-ditch
            # guard for exotic characters rather than an expected path.
            plain = _xml_escape(re.sub(r"<[^>]+>", "", markup))
            return Paragraph(plain, style, bulletText=bullet)

    # -- inline rendering -------------------------------------------------
    def _is_hidden(self, el) -> bool:
        """True for elements a browser would not paint: hidden attr or inline
        display:none / visibility:hidden. Only the block walker checked these
        before, so a <span style="display:none"> inside a paragraph came out as
        text — the exact "hidden junk" the whole tool exists to avoid."""
        if el.has_attr("hidden"):
            return True
        style = (el.get("style") or "").replace(" ", "").lower()
        return "display:none" in style or "visibility:hidden" in style

    def _inline_text(self, child) -> str | None:
        """Escaped text for a NavigableString, or None for comments/doctypes."""
        from bs4 import NavigableString

        if not isinstance(child, NavigableString):
            return None
        # Comment/Doctype/etc. subclass NavigableString; skip them but keep
        # real text and CDATA.
        if child.__class__.__name__ not in ("NavigableString", "CData"):
            return None
        return _xml_escape(collapse(str(child)))

    def inline(self, node) -> str:
        """Render every child of `node` as reportlab Paragraph markup."""
        from bs4 import NavigableString

        parts: list[str] = []
        for child in node.children:
            if isinstance(child, NavigableString):
                text = self._inline_text(child)
                if text is not None:
                    parts.append(text)
                continue
            parts.append(self.inline_child(child))
        return "".join(parts)

    def inline_child(self, child) -> str:
        """Render one element as inline markup, including its own wrapper."""
        from bs4 import Tag

        if not isinstance(child, Tag):
            return ""
        name = child.name.lower()
        if name in JUNK_TAGS or name in ("wbr", "source", "track"):
            return ""
        if self._is_hidden(child):
            return ""
        # Void elements have no children, so the empty-inline check below
        # would throw them away if they weren't handled first.
        if name == "br":
            return "<br/>"
        if name == "img":
            alt = collapse(child.get("alt") or "").strip()
            return _xml_escape(f"[{alt}]") if alt else ""
        inner = self.inline(child)
        if not inner.strip():
            return inner  # whitespace only: keep it for word spacing, add no tags
        if name in ("b", "strong"):
            return f"<b>{inner}</b>"
        if name in ("i", "em", "cite", "dfn", "var"):
            return f"<i>{inner}</i>"
        if name in ("u", "ins"):
            return f"<u>{inner}</u>"
        if name in ("s", "strike", "del"):
            return f"<strike>{inner}</strike>"
        if name == "sup":
            return f"<super>{inner}</super>"
        if name == "sub":
            return f"<sub>{inner}</sub>"
        if name in ("code", "kbd", "samp", "tt"):
            return (
                f'<font name="Courier" '
                f'size="{max(self.base_size - 0.5, 6):g}">{inner}</font>'
            )
        if name == "a":
            # Sphinx, MkDocs and friends wrap a bare ¶/# in a permalink anchor.
            # It's a web affordance, not prose.
            visible = collapse(child.get_text(" ", strip=True))
            classes = child.get("class") or []
            if visible in ("¶", "#", "§", "🔗", "↩") or any(
                "headerlink" in str(c) for c in classes
            ):
                return ""
            href = self.resolve_ref(child.get("href"))
            if href:
                label = inner if inner.strip() else _xml_escape(href)
                return f'<link href={quoteattr(href)} color="{LINK_COLOR}">{label}</link>'
            return inner
        return inner

    def _wraps_block(self, el) -> bool:
        """True for inline tags that hold block content, like <a><img></a>.

        HTML allows an anchor around a whole figure or set of paragraphs. Those
        have to go through the block walker or the image never gets emitted.
        """
        return el.find(list(BLOCK_TAGS)) is not None

    def resolve_ref(self, href: str | None) -> str | None:
        if not href:
            return None
        href = href.strip()
        # In-page anchors have no target once the page is a PDF.
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            return None
        try:
            absolute = urljoin(self.base_url, href) if self.base_url else href
            scheme = urlsplit(absolute).scheme.lower()
        except ValueError:
            return None
        if scheme in ("http", "https", "mailto"):
            return absolute
        return None

    # -- block walker -----------------------------------------------------
    def walk_root(self, root) -> None:
        self.walk_children(root, quote=False, indent=0.0)

    def walk_children(self, node, quote: bool, indent: float) -> None:
        from bs4 import NavigableString, Tag

        buf: list[str] = []

        def flush() -> None:
            if not buf:
                return
            markup = "".join(buf).strip()
            buf.clear()
            if not markup or not self._has_text(markup):
                return
            style = self.style("body", indent, quote)
            self._emit(self._safe_para(markup, style))

        for child in node.children:
            if isinstance(child, NavigableString):
                if child.__class__.__name__ not in ("NavigableString", "CData"):
                    continue
                buf.append(_xml_escape(collapse(str(child))))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in JUNK_TAGS:
                continue
            if name in BLOCK_TAGS or self._wraps_block(child):
                flush()
                self.block(child, quote=quote, indent=indent)
            else:
                buf.append(self.inline_child(child))
        flush()

    def block(self, el, quote: bool = False, indent: float = 0.0) -> None:
        from bs4 import Tag

        if not isinstance(el, Tag):
            return
        name = el.name.lower()
        if name in JUNK_TAGS or self._is_hidden(el):
            return

        if name in HEADING_TAGS:
            self.emit_heading(el, int(name[1]), quote, indent)
        elif name in ("ul", "ol"):
            self.emit_list(el, depth=1, quote=quote, indent=indent)
        elif name == "p":
            self.walk_children(el, quote=quote, indent=indent)
        elif name == "blockquote":
            # Indent the quote and render its text in the quote style. No CSS
            # border tricks — the indent is enough to read it as a quote.
            self.walk_children(el, quote=True, indent=indent + 14)
        elif name == "pre":
            self.emit_pre(el, indent)
        elif name == "table":
            self.emit_table(el, indent)
        elif name == "hr":
            from reportlab.lib import colors
            from reportlab.platypus import HRFlowable
            from reportlab.platypus import Spacer

            if self.story:
                self._emit(Spacer(1, 2))
                self._emit(HRFlowable(width="100%", thickness=0.6, spaceBefore=0,
                                      spaceAfter=8, color=colors.HexColor("#bbbbbb")))
        elif name == "img":
            self.emit_image(el, indent)
        elif name == "figcaption":
            markup = self.inline(el).strip()
            if self._has_text(markup):
                self._emit(self._safe_para(markup, self.style("caption", indent)))
        elif name in ("dt", "summary"):
            markup = self.inline(el).strip()
            if self._has_text(markup):
                self._emit(self._safe_para(f"<b>{markup}</b>", self.style("body", indent, quote)))
        elif name in ("dd",):
            self.walk_children(el, quote=quote, indent=indent + 16)
        elif name in ("li",):
            # A stray <li> outside a list still reads as a bullet.
            self.emit_list_item({}, el, ordered=False, number=1,
                                depth=1, quote=quote, indent=indent)
        else:
            self.walk_children(el, quote=quote, indent=indent)

    def emit_heading(self, el, level: int, quote: bool, indent: float) -> None:
        markup = self.inline(el).strip()
        if not self._has_text(markup):
            return
        text = collapse(el.get_text(" ", strip=True))
        if level == 1:
            self.h1_texts.append(text)
        self._emit(self._safe_para(markup, self.style(f"h{level}", indent, quote)))

    # -- lists ------------------------------------------------------------
    def emit_list(self, el, depth: int, quote: bool, indent: float, ordered: bool | None = None):
        from bs4 import Tag

        if ordered is None:
            ordered = el.name.lower() == "ol"
        try:
            number = int(str(el.get("start", 1)).strip())
        except ValueError:
            number = 1
        items = [li for li in el.find_all("li", recursive=False) if isinstance(li, Tag)]
        if not items:
            # Malformed lists wrap <li> in something else; take any li whose
            # nearest list ancestor is this one.
            items = [
                li for li in el.find_all("li")
                if isinstance(li, Tag) and li.find_parent(["ul", "ol"]) is el
            ]
        # `indent` is the extra offset past the bullet style's own leftIndent;
        # nesting passes indent + 16 and bullets step right by one level.
        li_indent = indent
        for li in items:
            try:
                if li.get("value") is not None:
                    number = int(str(li.get("value")).strip())
            except ValueError:
                pass
            self.emit_list_item(
                el, li, ordered=ordered, number=number,
                depth=depth, quote=quote, indent=li_indent,
            )
            if ordered:
                number += 1

    def emit_list_item(self, list_el, li, ordered: bool, number: int,
                       depth: int, quote: bool, indent: float) -> None:
        from bs4 import NavigableString, Tag

        bullet = f"{number}." if ordered else "•"
        li_style = self.style("bullet", indent, quote)
        emitted_bullet = False

        def flush(buf: list[str]) -> None:
            nonlocal emitted_bullet
            markup = "".join(buf).strip()
            buf.clear()
            if not markup or not self._has_text(markup):
                return
            self._emit(self._safe_para(
                markup, li_style, bullet=None if emitted_bullet else bullet
            ))
            # A continuation paragraph inside the same <li> aligns with the
            # text, not the bullet.
            emitted_bullet = True

        buf: list[str] = []
        for child in li.children:
            if isinstance(child, NavigableString):
                if child.__class__.__name__ not in ("NavigableString", "CData"):
                    continue
                buf.append(_xml_escape(collapse(str(child))))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in JUNK_TAGS:
                continue
            if name in ("ul", "ol"):
                flush(buf)
                if not emitted_bullet:
                    # Empty lead-in before a nested list; still show the bullet
                    # so the item itself isn't lost.
                    self._emit(self._safe_para(bullet, li_style))
                    emitted_bullet = True
                self.emit_list(child, depth=depth + 1, quote=quote,
                               indent=indent + 16, ordered=(name == "ol"))
            elif name in BLOCK_TAGS or self._wraps_block(child):
                flush(buf)
                self.block(child, quote=quote, indent=indent + 16)
            else:
                buf.append(self.inline_child(child))
        flush(buf)

    # -- pre / code -------------------------------------------------------
    def emit_pre(self, el, indent: float) -> None:
        from reportlab.platypus import XPreformatted

        text = el.get_text()
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        lines = text.split("\n")
        # Code blocks copied out of rendered pages are padded with blank lines.
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return
        body = _xml_escape("\n".join(lines).replace("\u00a0", " "))
        style = self.style("pre", indent)
        try:
            flow = XPreformatted(body, style)
        except Exception:
            flow = XPreformatted(body.encode("ascii", "replace").decode("ascii"), style)
        self._emit(flow)

    # -- images -----------------------------------------------------------
    def _fetch_image(self, src: str) -> bytes | None:
        if not src or not self.embed_images:
            return None
        src = src.strip()
        if src.startswith("data:"):
            try:
                header, _, payload = src.partition(",")
                if ";base64" in header:
                    data = base64.b64decode(payload, validate=False)
                else:
                    data = unquote(payload).encode("latin-1")
            except Exception:
                return None
            if not data or len(data) > IMAGE_MAX_BYTES or len(data) > self._image_budget:
                return None
            self._image_budget -= len(data)
            return data

        url = self.resolve_ref(src)
        if not url or not self.session or not url.lower().startswith(("http://", "https://")):
            return None
        if self._image_budget <= 0:
            return None
        try:
            resp = self.session.get(url, timeout=20, stream=True)
            if resp.status_code >= 400:
                resp.close()
                return None
            chunks, size = [], 0
            for chunk in resp.iter_content(64 * 1024):
                chunks.append(chunk)
                size += len(chunk)
                if size > IMAGE_MAX_BYTES or size > self._image_budget:
                    resp.close()
                    return None
            resp.close()
            data = b"".join(chunks)
        except Exception:
            return None
        if not data:
            return None
        self._image_budget -= len(data)
        return data

    def emit_image(self, el, indent: float) -> None:
        from reportlab.lib import colors
        from reportlab.lib.units import inch
        from reportlab.platypus import Image, Spacer

        el_name = el.name.lower()
        if el_name == "a":
            return
        src = el.get("src") or el.get("data-src") or el.get("data-original") or ""
        if isinstance(src, list):
            src = src[0] if src else ""
        # srcset-only lazy loaders: take the first candidate.
        if not src and el.get("srcset"):
            src = str(el.get("srcset")).split(",")[0].strip().split(" ")[0]
        src = str(src).strip().split(" ")[0] if src else ""
        alt = collapse(el.get("alt") or "").strip()

        data = self._fetch_image(src)
        if data:
            try:
                img = Image(io.BytesIO(data))
                iw = float(img.imageWidth or 0)
                ih = float(img.imageHeight or 0)
                if iw <= 0 or ih <= 0:
                    raise ValueError("zero-sized image")
                max_w = max(self.frame_width - indent, 72.0)
                max_h = min(IMAGE_MAX_HEIGHT_PT, self.frame_height)
                # Never upscale: a 16x16 icon blown up to page width is a blur.
                scale = min(max_w / iw, max_h / ih, 1.0)
                img.drawWidth = iw * scale
                img.drawHeight = ih * scale
                img.hAlign = "LEFT" if indent else "CENTER"
                img._page2pdf_keepalive = data  # bytes buffer must outlive build
                self._emit(img)
                self._emit(Spacer(1, 6))
                return
            except Exception:
                pass
        if alt:
            from xml.sax.saxutils import escape as esc

            style = self.style("caption", indent)
            self._emit(self._safe_para(f"[{esc(alt)}]", style))

    # -- tables -----------------------------------------------------------
    def cell_inline(self, cell) -> str:
        """Markup for one table cell.

        A cell is a Paragraph, so it needs inline markup — but cells often hold
        block children (a <ul> of tags, two <p>s). Plain inline() concatenates
        those with nothing between them, so "<li>alpha</li><li>beta</li>" came
        out as "alphabeta". Blocks become <br/>-separated chunks; img/br keep
        their inline rendering so alt text still shows.
        """
        from bs4 import NavigableString, Tag

        parts: list[str] = []
        buf: list[str] = []

        def flush_buf() -> None:
            chunk = "".join(buf).strip()
            buf.clear()
            if chunk:
                parts.append(chunk)

        for child in cell.children:
            if isinstance(child, NavigableString):
                text = self._inline_text(child)
                if text is not None:
                    buf.append(text)
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in JUNK_TAGS or self._is_hidden(child):
                continue
            if name in ("img", "br"):
                buf.append(self.inline_child(child))
            elif name in BLOCK_TAGS or self._wraps_block(child):
                flush_buf()
                piece = self.cell_inline(child).strip()
                if piece:
                    parts.append(piece)
            else:
                buf.append(self.inline_child(child))
        flush_buf()
        return "<br/>".join(parts)

    def emit_table(self, el, indent: float) -> None:
        from bs4 import Tag
        from reportlab.lib import colors
        from reportlab.platypus import Spacer, Table, TableStyle

        rows = [tr for tr in el.find_all("tr") if tr.find_parent("table") is el]
        if not rows:
            return

        # Occupancy grid so colspan/rowspan land in the right cells instead of
        # shoving every following cell one column to the left.
        cells: dict[tuple[int, int], Tag] = {}
        occupied: set[tuple[int, int]] = set()
        spans: list[tuple[int, int, int, int]] = []
        header_rows: set[int] = set()
        ncols = 0
        for r, tr in enumerate(rows):
            c = 0
            tr_cells = tr.find_all(["td", "th"], recursive=False)
            if any(isinstance(td, Tag) and td.name.lower() == "th" and td.get_text(strip=True)
                   for td in tr_cells):
                header_rows.add(r)
            for cell in tr_cells:
                if not isinstance(cell, Tag):
                    continue
                while (r, c) in occupied:
                    c += 1
                try:
                    cs = max(1, int(str(cell.get("colspan", 1)).strip()))
                except ValueError:
                    cs = 1
                try:
                    rs = max(1, int(str(cell.get("rowspan", 1)).strip()))
                except ValueError:
                    rs = 1
                rs = min(rs, len(rows) - r)
                cs = min(cs, 64)  # a typo'd colspan shouldn't allocate the page
                for dr in range(rs):
                    for dc in range(cs):
                        occupied.add((r + dr, c + dc))
                cells[(r, c)] = cell
                if cs > 1 or rs > 1:
                    spans.append((r, c, r + rs - 1, c + cs - 1))
                c += cs
                ncols = max(ncols, c)
        if ncols == 0:
            return

        cell_style = self.style("table")
        head_style = self.style("table_header")
        data = []
        any_text = False
        for r in range(len(rows)):
            row = []
            for c in range(ncols):
                cell = cells.get((r, c))
                if cell is None:
                    row.append("")
                    continue
                markup = self.cell_inline(cell).strip()
                if not self._has_text(markup):
                    row.append("")
                    continue
                any_text = True
                style = head_style if (r in header_rows or cell.name.lower() == "th") else cell_style
                row.append(self._safe_para(markup, style))
            data.append(row)
        if not any_text:
            return

        avail = max(self.frame_width - indent, 72.0)
        # Equal columns turn a two-column layout table (icon | text, label |
        # value) into half-empty rows. Weight by sqrt of the longest text in
        # each column, with a floor so a short label column stays readable.
        max_len = [0] * ncols
        for (r, c), cell in cells.items():
            if c < ncols:
                max_len[c] = max(max_len[c], len(collapse(cell.get_text(" ", strip=True))))
        weights = [max(1.0, min(n, 400) ** 0.5) for n in max_len] or [1.0] * ncols
        total_w = sum(weights)
        floor = avail * 0.08
        widths = [avail * w / total_w for w in weights]
        widths = [max(w, floor) for w in widths]
        scale = avail / sum(widths)
        widths = [w * scale for w in widths]
        table = Table(
            data,
            colWidths=widths,
            repeatRows=1 if 0 in header_rows else 0,
        )
        grid = [
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#b4b4b4")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        for r in header_rows:
            grid.append(("BACKGROUND", (0, r), (-1, r), colors.HexColor("#efefef")))
        for (r0, c0, r1, c1) in spans:
            grid.append(("SPAN", (c0, r0), (c1, r1)))
        table.setStyle(TableStyle(grid))
        self._emit(table)
        self._emit(Spacer(1, 8))


# --------------------------------------------------------------------------
# Putting the document together
# --------------------------------------------------------------------------

def derive_output_name(title: str, source: str) -> str:
    def slugify(text: str, max_len: int = 60) -> str:
        text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
        text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
        return text[:max_len].strip("-")

    slug = slugify(title or "")
    if not slug:
        parsed = urlsplit(source)
        segments = [s for s in unquote(parsed.path).split("/") if s]
        candidate = ""
        if segments:
            last = segments[-1]
            stem = last.rsplit(".", 1)[0] if "." in last else last
            # "/some/page.html" on its own says nothing; keep the parent too.
            if stem.lower() in ("index", "default", "home", "page") and len(segments) > 1:
                candidate = f"{segments[-2]}-{stem}"
            else:
                candidate = stem
        slug = slugify(candidate) or slugify(parsed.netloc) or "page"
    return slug + ".pdf"


def resolve_output_path(requested: str | None, derived: str) -> str | None:
    """Return a path, or None meaning stdout ("-")."""
    if requested == "-":
        return None
    if not requested:
        return derived
    if os.path.isdir(requested) or requested.endswith(os.sep):
        return os.path.join(requested, derived)
    return requested


def build_pdf(soup, page: LoadedPage, args, target) -> dict:
    """Lay the page out into `target` (path or file-like). Returns stats."""
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer
    from xml.sax.saxutils import escape as esc

    _register_font_families()

    pagesize = _paper_size(args.paper)
    margin = args.margin
    page_w, page_h = pagesize
    frame_width = page_w - 2 * margin
    # Leave room for the footer strip so it can't collide with body text.
    footer_band = 0 if args.no_footer else 22
    frame_height = page_h - 2 * margin - footer_band

    title = extract_title(soup)
    strip_junk(soup)
    root = select_content_root(soup, raw=args.raw)

    base_styles = _make_base_styles(args.font_size, frame_height)
    builder = Builder(
        base_url=page.base_url,
        session=page.session,
        embed_images=not args.no_images,
        frame_width=frame_width,
        frame_height=frame_height,
        base_styles=base_styles,
        base_size=args.font_size,
    )
    builder.walk_root(root)
    body = builder.story

    # Header block: title + where it came from. If the page already has an
    # <h1> that says the same thing as the title, don't print it twice. Token
    # subset matching covers both "<title>Name</title>" + richer <h1> and
    # "<title>Name — Site</title>" + plain <h1>, and any <h1> counts because
    # the headline often follows a tagline or hero block.
    tt = set(_norm(title).split()) if title else set()
    dedupe = bool(tt) and any(
        ht and (ht <= tt or tt <= ht)
        for ht in (set(_norm(h).split()) for h in builder.h1_texts)
    )
    header: list = []
    if title and not dedupe:
        header.append(Paragraph(esc(title), base_styles["title"]))
    if page.display_url:
        url_markup = (
            f'<link href={quoteattr(page.display_url)} color="#666666">'
            f"{esc(page.display_url)}</link>"
        )
        header.append(Paragraph(url_markup, base_styles["url"]))
    if header:
        header.append(Spacer(1, 2))
        header.append(HRFlowable(width="100%", thickness=0.7, spaceBefore=0,
                                 spaceAfter=10, color=colors.HexColor("#999999")))
    story = header + body

    def footer(canvas, total_pages):
        if args.no_footer:
            return
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#777777"))
        y = max(margin / 2 - 6, 16)
        label = page.display_url or ""
        if label:
            # Trim from the left on very long URLs so the tail (which usually
            # says what the page is) stays visible.
            if canvas.stringWidth(label, "Helvetica", 7.5) > frame_width * 0.72:
                while label and canvas.stringWidth("…" + label, "Helvetica", 7.5) > frame_width * 0.72:
                    label = label[1:]
                label = "…" + label
            canvas.drawString(margin, y, label)
        canvas.drawRightString(page_w - margin, y, f"Page {canvas.getPageNumber()} of {total_pages}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        target,
        pagesize=pagesize,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin + footer_band,
        title=title or "Untitled",
        subject=page.display_url or "",
        creator="page2pdf",
        author="",
    )
    canvasmaker = _NumberedCanvas.make(None if args.no_footer else footer)
    doc.build(story, canvasmaker=canvasmaker)
    return {"pages": doc.page, "title": title, "emitted": builder.emitted}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="page2pdf",
        description="Download an HTML page and write a clean PDF of its content.",
        epilog="Examples:\n"
               "  page2pdf https://example.com/article\n"
               "  page2pdf https://example.com/article -o ~/Docs/article.pdf\n"
               "  page2pdf https://example.com -o - > article.pdf\n"
               "  page2pdf https://example.com --no-images --paper a4 --margin 2cm\n"
               "  page2pdf ./saved-page.html --raw",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("url", help="URL (http/https), file:// URL, or local HTML file")
    p.add_argument("-o", "--output", metavar="FILE",
                   help="output PDF (default: derived from the title); '-' for stdout; "
                        "an existing directory puts the derived name inside it")
    p.add_argument("--paper", choices=("letter", "a4", "legal", "a3"), default="letter",
                   help="page size (default: letter)")
    p.add_argument("--margin", type=parse_length, default=parse_length("0.75in"),
                   metavar="LEN", help="page margin, e.g. 0.75in, 2cm, 20mm (default: 0.75in)")
    p.add_argument("--font-size", type=float, default=10.5, metavar="PT",
                   help="body font size in points (default: 10.5)")
    p.add_argument("--no-images", action="store_true",
                   help="do not download or embed images")
    p.add_argument("--raw", action="store_true",
                   help="skip reading-mode scoping; use the whole <body>")
    p.add_argument("--no-footer", action="store_true",
                   help="omit the source URL + page number footer")
    p.add_argument("--timeout", type=float, default=30.0, metavar="SEC",
                   help="network timeout (default: 30)")
    p.add_argument("--user-agent", default=DEFAULT_UA, metavar="UA",
                   help="User-Agent header for the page request")
    p.add_argument("-q", "--quiet", action="store_true", help="don't print the output path")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (6.0 <= args.font_size <= 36.0):
        parser.error("--font-size must be between 6 and 36")
    # requests/urllib3 raise a bare ValueError for <= 0, which leaks a
    # traceback at the user; catch it here like the other bad flags instead.
    if not (args.timeout > 0):
        parser.error("--timeout must be greater than 0")

    page = load_page(args.url, args)
    soup = make_soup(page.html)
    if soup is None:
        _fail("could not parse the page")
        # Meta-refresh stubs are HTML redirects, not HTTP ones; requests won't
        # follow them, so do it here before reading the title or the body.
    page, soup = follow_meta_refresh(page, soup, args)

    title = extract_title(soup)
    derived = derive_output_name(title, args.url)
    out_path = resolve_output_path(args.output, derived)

    # Always render into memory first: an empty page should exit 3 without
    # leaving a blank PDF behind at the output path.
    buf = io.BytesIO()
    stats = build_pdf(soup, page, args, buf)
    if not stats["emitted"]:
        _fail("no readable content found on the page", 3)
    payload = buf.getvalue()

    if out_path is None:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
        if not args.quiet:
            print(f"page2pdf: wrote {stats['pages']} page(s) to stdout", file=sys.stderr)
        return 0

    parent = os.path.dirname(os.path.abspath(out_path))
    if not os.path.isdir(parent):
        _fail(f"output directory does not exist: {parent}")
    try:
        with open(out_path, "wb") as fh:
            fh.write(payload)
    except OSError as exc:
        _fail(f"cannot write {out_path}: {exc}")
    if not args.quiet:
        print(f"wrote {out_path} ({stats['pages']} page"
              f"{'s' if stats['pages'] != 1 else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
