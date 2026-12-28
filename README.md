# page2pdf

Download an HTML page and write a clean PDF of its content — title, headings,
paragraphs, lists, blockquotes, code blocks, tables, images, clickable links.
No browser, no chromium, no JavaScript, no ads, no cookie banners.

```
$ page2pdf https://example.com/article
wrote example-article.pdf (2 pages)
```

## Why

Browser print drags in nav bars, sidebars and ads, and turns a two-paragraph
article into forty pages. `page2pdf` pulls the actual content out of the page
and lays it out itself with [reportlab](https://www.reportlab.com/).

## Install

```bash
./install.sh          # symlinks into ~/.local/bin/page2pdf
# or
pipx install .        # console script from pyproject.toml
```

Dependencies: Python 3.9+, `requests`, `beautifulsoup4`, `reportlab`, and
`lxml` (optional but preferred parser; falls back to `html.parser`).

On Arch: `pacman -S python-requests python-beautifulsoup4 python-reportlab python-lxml`

## Usage

```
page2pdf [options] URL

URL can be http(s), a file:// URL, or a local .html path.

-o, --output FILE     output PDF; '-' for stdout; a directory gets the
                      derived name inside it
                      (default: derived from the page title)
    --paper SIZE      letter | a4 | legal | a3          (default: letter)
    --margin LEN      0.75in, 2cm, 20mm, 72pt, 96px      (default: 0.75in)
    --font-size PT    body font size                     (default: 10.5)
    --no-images       don't download or embed images
    --raw             skip reading-mode scoping; use the whole <body>
    --no-footer       omit the source URL + page number footer
    --timeout SEC     network timeout                    (default: 30)
    --user-agent UA   User-Agent for requests
-q, --quiet           don't print the output path
    --version
    --help
```

Exit codes: `0` ok · `1` fetch/parse/write failure · `2` bad usage ·
`3` page had nothing extractable (no output file is written).

### Examples

```bash
page2pdf https://en.wikipedia.org/wiki/Arch_Linux -o ~/Docs/arch.pdf
page2pdf https://docs.python.org/3/library/pathlib.html --paper a4 --margin 2cm
page2pdf https://example.com -o - > article.pdf      # pipe it anywhere
page2pdf https://example.com --no-images --no-footer
page2pdf ./saved-page.html --raw                     # offline, whole body
```

## How it works

1. **Fetch** — `requests` with a timeout and User-Agent. Follows HTTP
   redirects (relative links/images resolve against the final URL), then
   follows HTML `<meta http-equiv="refresh">` stubs with a delay up to 10 s,
   at most 5 hops, loop-guarded (a refresh to itself counts as a reload, not a
   redirect; a loop exits 1). Fixes `requests`' ISO-8859-1 fallback via the
   page's real charset so non-ASCII text survives.
2. **Pick the title** — `<title>`, else first `<h1>`, else the URL. A trailing
   site name on a long title (`Article — Site`) is dropped only when the head
   looks like a title and the tail is short.
3. **Strip the chrome** — script, style, nav, aside, form, iframe, svg, video,
   hidden (`display:none`, `hidden`) elements. `<header>`/`<footer>` are dropped
   at page level but kept inside an `<article>` where the headline often lives.
4. **Pick the content root** — `<main>`, `[role=main]`, a single `<article>`,
   else `<body>`. `--raw` pins it to `<body>`.
5. **Walk the DOM** in document order and emit reportlab flowables: headings,
   paragraphs with inline bold/italic/code/sup/sub/strike, clickable links,
   nested ordered/unordered lists, blockquotes, highlighted `pre` blocks,
   tables (colspan/rowspan, header rows, column widths weighted by content),
   rules, figures with captions, and downloaded images scaled into the frame
   (never upscaled; alt text as fallback if the image can't be fetched).
6. **Header block** — page title + source URL + rule, unless the page already
   has an `<h1>` saying the same thing. **Footer** — source URL and
   `Page X of Y`. PDF metadata carries the title and URL.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

38 tests, all offline (fixture HTML, `data:` images, and a throwaway HTTP
server on 127.0.0.1 for redirects). Cover: conversion of every supported
element, chrome stripping, `--raw`, special characters and escaped tags,
clickable link annotations, image embedding and `--no-images`, footer, output
naming, stdout mode, paper/margin/font-size, malformed HTML, exit codes,
HTTP redirects (301/302 chains, relative links/images resolved against the
final URL, redirect loop and 404 failures), meta-refresh redirects (followed,
relative targets, into an HTTP chain, loop → exit 1, self-refresh and long
delays left alone), and the title/ref/meta-refresh-parser units.

## Not in scope

- JavaScript-rendered pages — those need a browser (Acreetion Surf).
- Original CSS fidelity — this is a reading copy, not a screenshot.
- Rewriting non-image assets or relative links on local files without a base URL.
- `Refresh:` HTTP response headers (rare; requests doesn't follow them) and
  meta-refresh on local files (no session to fetch the next hop).

## License

GPL-3.0-or-later. See `LICENSE`.
