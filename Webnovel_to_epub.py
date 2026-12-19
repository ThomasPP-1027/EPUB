#!/usr/bin/env python3
# Example usage: python webnovel_to_epub.py --start-url "https://novelping.com/book/slime-evolution/chapter-1-01-world-without-hope" --chapters 10 --title "Slime Evolution" --author "NunuXD" --output "epub\Slime Evolution.epub"
# Example usage update: python webnovel_to_epub.py --update --chapters 10 --output "Slime\Slime Evolution.epub"
# Example usage autosave every 25 chapters: python webnovel_to_epub.py --update --output "Slime Evolution.epub" --save-every 25
# Example usage Delay: python webnovel_to_epub.py --update --output "Slime Evolution.epub" --delay 0.5 --settle-timeout 3
r"""
webnovel_to_epub.py

Scrapes a web novel one chapter-page at a time, starting from a given
chapter URL, and assembles the results into a single .epub file.

WHY PLAYWRIGHT (not just requests+BeautifulSoup):
Many web-novel reader sites (novelping.com included) render the actual
chapter text with client-side JavaScript after the initial page load.
A plain HTTP GET only returns an empty shell with metadata. Playwright
drives a real (headless) Chromium browser so the page executes its JS
before we read the HTML, same as a normal reader would see it.

TWO WAYS TO WALK THROUGH THE BOOK:

  1) "next-link" mode (default) - on each chapter page, the script looks
     for a "Next Chapter" link and follows it. This matches "go to the
     next webpage" behavior directly.

  2) "toc" mode (--toc-url) - the script instead reads an index/table-
     of-contents page once, collects the chapters in order, and walks
     that list starting at --start-url. Use this if a site's next-chapter
     link is unreliable (icon-only, JS onclick with no href, etc.) but it
     has a normal table-of-contents page. For novelping.com, the TOC
     page for this book is:
         https://novelping.com/novel/slime-evolution

INSTALL (run once):
    pip install playwright ebooklib beautifulsoup4
    playwright install chromium

BASIC USAGE:
    python webnovel_to_epub.py ^
        --start-url "https://novelping.com/chapter/slime-evolution/chapter-1-01-world-without-hope" ^
        --chapters 20 ^
        --title "Slime Evolution" ^
        --author "NunuXD"

    (use \ instead of ^ for line continuation on macOS/Linux)

RECOMMENDED FIRST RUN - use --inspect to sanity check extraction before
scraping the whole book:
    python webnovel_to_epub.py --start-url "<first chapter url>" --chapters 1 --inspect ^
        --title "Slime Evolution" --author "NunuXD"

If the detected title/content/next-link look wrong, override detection
with --title-selector / --content-selector / --next-selector (CSS
selectors), or switch to --toc-url mode.

--chapters IS OPTIONAL: omit it to fetch every available chapter (the
script follows next-links, or walks the whole TOC, until none remain).

UPDATING A BOOK LATER (site published new chapters since your last run):
    python webnovel_to_epub.py --update --output "Slime Evolution.epub"

--update reads the last-saved chapter's URL back out of the epub itself
(it's stashed inside as hidden metadata - no need to repeat --start-url/
--title/--author/--toc-url, though passing them again is harmless) and
fetches only what's new, appending to the existing file. Add --chapters N
to cap how many new chapters get added in one run. This only works on an
epub this script wrote; older/foreign epubs don't have that metadata.
"""

import argparse
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlparse

import ebooklib
from bs4 import BeautifulSoup, Comment
from ebooklib import epub
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# A non-spine item (never shown as a page) stashed inside every epub this
# script writes, recording enough state to resume with --update later:
# start_url, toc_url, last_chapter_url, title, author. See --update's
# handling in main() for how it's read back.
META_ITEM_ID = "webnovel_meta"
META_FILENAME = "webnovel_meta.json"

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

# Tried in order against the rendered page for the chapter body container.
# First one that matches AND contains a reasonable amount of paragraph text
# wins. Add site-specific guesses here; the heuristic fallback below still
# runs if none of these match.
CONTENT_SELECTOR_CANDIDATES = [
    "#chapter-content",
    ".chapter-content",
    ".chapter-content-inner",
    ".reading-content",
    ".entry-content",
    ".post-content",
    ".prose",
    "article .content",
    "article",
    "#content",
    ".content",
]

# Link text / aria-label patterns that indicate a "next chapter" link.
NEXT_TEXT_PATTERNS = [
    r"^next\s*chapter$",
    r"^next$",
    r"^\s*next\s*[»›>]\s*$",
    r"^[»›>]\s*$",
    r"^continue\s*reading$",
]

MIN_PARAGRAPH_CHARS_FOR_CONTENT = 200  # sanity floor so we don't grab a stub

# The site the books are read from. If the site moves to a new address
# again, change this one line (or pass --site for a single run) and add the
# old address to old_sites below.
site = "https://novelping.com"

# Previous addresses of the same site. Any chapter URL on one of these -
# including the "last chapter" saved inside older epubs, used by --update -
# is switched over to `site` automatically. novelarrow.com also used
# /chapter/<book>/... where novelping.com uses /book/<book>/..., so that path
# prefix is rewritten too (see SITE_PATH_REWRITES).
old_sites = ["https://novelarrow.com"]
SITE_PATH_REWRITES = [("/chapter/", "/book/")]

# CSS selectors that are known to work for a given site, used whenever the
# matching --next-selector / --content-selector / --title-selector isn't
# passed. Keyed by host name (without "www.").
SITE_DEFAULT_SELECTORS = {
    "novelping.com": {
        "next": "a[data-chapter-nav=next]",
        "content": "#chr-content",
        "title": ".chr-text",
    },
}

# Default for --save-every: save the epub to disk after this many
# successfully fetched chapters, so a crash, network error or Ctrl+C partway
# through a long run doesn't throw away everything collected so far. The
# epub is always saved once more at the end of the run. 0 = only save at the
# end. Override per run with --save-every N.
update = 10

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Many modern sites (this one included) render two versions of the same text
# for responsive layouts - e.g. a mobile-abbreviated chapter title span and a
# full-text span - and use CSS to show/hide one depending on viewport/container
# size. Both end up in the HTML at once, so a naive .get_text() concatenates
# both ("C1 - World Without HopeChapter 1 - World Without Hope"). Before we
# read the page, we strip every element the browser has actually computed as
# display:none, so BeautifulSoup only sees what a reader would actually see.
#
# This MUST be done in two passes (collect all display:none elements first,
# then remove them) rather than one pass. Some sites key their responsive
# classes off a container's size (CSS container queries), not just the
# viewport; removing elements one at a time as you go shrinks/grows
# containers mid-loop and can flip later elements' computed display, causing
# the wrong span to survive. Collecting first avoids that.
PRUNE_HIDDEN_JS = """
() => {
    // Scoped to document.body ONLY. <head> children (title, meta, link,
    // script, style) are non-visual and report display:none from
    // getComputedStyle even though they're perfectly normal - pruning the
    // whole document would delete <title> itself (breaking document.title/
    // page.title()) along with meta tags, styles, etc.
    if (!document.body) return 0;
    const all = Array.from(document.body.querySelectorAll('*'));
    const toRemove = [];
    for (const el of all) {
        try {
            if (window.getComputedStyle(el).display === 'none') toRemove.push(el);
        } catch (e) { /* ignore */ }
    }
    for (const el of toRemove) el.remove();
    return toRemove.length;
}
"""


def prune_hidden_elements(page):
    try:
        page.evaluate(PRUNE_HIDDEN_JS)
    except Exception as e:
        log(f"  ! could not prune hidden elements ({e}); continuing anyway")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log(msg):
    print(msg, file=sys.stderr, flush=True)


def sanitize_filename(name):
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    name = re.sub(r"[^\w\s-]", "", name).strip()
    name = re.sub(r"[-\s]+", "_", name)
    return name or "book"


def _host(url):
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def migrate_url(url, new_site):
    """Point a URL from one of the site's old addresses (old_sites) at its
    current address, e.g.
        https://novelarrow.com/chapter/slime-evolution/chapter-1
     -> https://novelping.com/book/slime-evolution/chapter-1
    URLs on any other site are returned unchanged."""
    if not url or not new_site:
        return url
    old_hosts = {_host(s) for s in old_sites}
    if _host(url) not in old_hosts or _host(url) == _host(new_site):
        return url
    parsed = urlparse(url)
    path = parsed.path
    for old_prefix, new_prefix in SITE_PATH_REWRITES:
        if path.startswith(old_prefix):
            path = new_prefix + path[len(old_prefix):]
            break
    new = urlparse(new_site.rstrip("/"))
    return parsed._replace(scheme=new.scheme or "https", netloc=new.netloc, path=path).geturl()


def strip_site_suffix(title, extra_junk=None):
    """Clean a <title> tag value like 'Chapter 1 - Slime Evolution | NovelArrow'."""
    junk = ["novelarrow", "novel arrow", "novelping", "novel ping", "read on"]
    if extra_junk:
        junk.extend(j.lower() for j in extra_junk)
    for sep in (" | ", " / ", " - ", " – ", " — "):
        if sep in title:
            parts = [p.strip() for p in title.split(sep)]
            # drop any segment that's clearly site branding, not the substring
            parts = [p for p in parts if not any(j in p.lower() for j in junk)]
            if parts:
                title = sep.join(parts) if len(parts) > 1 else parts[0]
    return title.strip()


def find_title(soup, content_el=None, override_selector=None):
    if override_selector:
        el = soup.select_one(override_selector)
        if el and el.get_text(strip=True):
            return el.get_text(strip=True)

    # A heading INSIDE the already-located content container is the most
    # reliable source: it's the title as shown in the reading pane itself,
    # not mixed with book title / site name the way <title> often is.
    if content_el is not None:
        heading = content_el.find(["h1", "h2", "h3"])
        if heading and heading.get_text(strip=True):
            return heading.get_text(strip=True)

    for sel in ("h1", ".chapter-title", ".entry-title", "header h1"):
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return el.get_text(strip=True)

    if soup.title and soup.title.get_text(strip=True):
        return strip_site_suffix(soup.title.get_text(strip=True))

    return "Untitled Chapter"


def _clean_container(el):
    """Remove obvious non-content junk from a candidate container (in place, on a copy)."""
    for tag in el.select("script, style, iframe, ins, .ad, .ads, .advertisement, nav, header, footer"):
        tag.decompose()
    for c in el.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    return el


# Tags an e-reader knows what to do with. Everything else found inside the
# chapter body is a layout/utility wrapper (div, span, etc.) from the site's
# own CSS framework and gets unwrapped (kept, but the wrapper tag itself is
# dropped) so it doesn't carry the site's font/color/size choices into the
# epub - readers should render chapter text with their own font settings.
CONTENT_TAGS_TO_KEEP = {
    "p", "br", "em", "i", "strong", "b", "u", "blockquote", "hr",
    "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "a", "img", "sub", "sup",
}
ATTRS_TO_KEEP = {"a": ["href"], "img": ["src", "alt"]}


def sanitize_content(content_el):
    """Strip presentational attrs/wrappers so the epub just has clean text markup."""
    for tag in content_el.find_all(True):
        allowed_attrs = ATTRS_TO_KEEP.get(tag.name, [])
        for attr in list(tag.attrs):
            if attr not in allowed_attrs:
                del tag[attr]
    for tag in content_el.find_all(True):
        if tag.name not in CONTENT_TAGS_TO_KEEP:
            tag.unwrap()
    return content_el


def find_content(soup, override_selector=None):
    """Return (container_element, paragraph_text_len) for the chapter body."""
    if override_selector:
        el = soup.select_one(override_selector)
        if el:
            el = _clean_container(el)
            text_len = sum(len(p.get_text(strip=True)) for p in el.find_all("p"))
            return el, text_len
        log(f"  ! --content-selector '{override_selector}' matched nothing, falling back to auto-detect")

    # 1) Try known-good selector candidates.
    for sel in CONTENT_SELECTOR_CANDIDATES:
        el = soup.select_one(sel)
        if not el:
            continue
        el = _clean_container(el)
        text_len = sum(len(p.get_text(strip=True)) for p in el.find_all("p"))
        if text_len >= MIN_PARAGRAPH_CHARS_FOR_CONTENT:
            return el, text_len

    # 2) Heuristic fallback: the element whose DIRECT <p> children hold the
    #    most text is almost always the real chapter body, because reader
    #    layouts put all the story paragraphs as siblings inside one wrapper.
    best_el, best_len = None, 0
    for el in soup.find_all(["div", "article", "section", "main"]):
        direct_p = el.find_all("p", recursive=False)
        if len(direct_p) < 2:
            continue
        text_len = sum(len(p.get_text(strip=True)) for p in direct_p)
        if text_len > best_len:
            best_el, best_len = el, text_len

    if best_el is not None:
        return _clean_container(best_el), best_len

    return None, 0


def is_navigable_url(url):
    """True only for real http(s) page addresses.

    Sites often leave a 'Next' button in place on the newest chapter but
    point it at "javascript:void(0)" or "#" (a disabled/placeholder link).
    Playwright can't navigate to those and raises net::ERR_ABORTED, so they
    must be treated the same as "there is no next chapter yet".
    """
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _resolve_next_href(current_url, el):
    """Absolute URL for a candidate next-link element, or None if it isn't a
    real link to another page (missing href, javascript:, a bare '#' anchor,
    or a link back to the current page)."""
    if el is None:
        return None
    href = (el.get("href") or "").strip()
    if not href or href.startswith("#") or href.lower().startswith("javascript:"):
        return None
    url = urljoin(current_url, href)
    if not is_navigable_url(url):
        return None
    if url.split("#")[0].rstrip("/") == current_url.split("#")[0].rstrip("/"):
        return None
    return url


def find_next_link(soup, current_url, override_selector=None):
    if override_selector:
        url = _resolve_next_href(current_url, soup.select_one(override_selector))
        if url:
            return url
        log(f"  ! --next-selector '{override_selector}' matched no usable href, falling back to auto-detect")

    # rel="next" is the cleanest signal when present.
    for el in soup.select('a[rel~="next"]'):
        url = _resolve_next_href(current_url, el)
        if url:
            return url

    # Text/aria-label heuristics.
    for a in soup.find_all("a", href=True):
        label = " ".join(filter(None, [a.get_text(strip=True), a.get("aria-label", "")])).strip()
        if not label:
            continue
        for pat in NEXT_TEXT_PATTERNS:
            if re.match(pat, label, re.IGNORECASE):
                url = _resolve_next_href(current_url, a)
                if url:
                    return url
                break

    # class/id containing "next" as a last resort.
    for el in soup.select('a[class*="next" i], a[id*="next" i]'):
        url = _resolve_next_href(current_url, el)
        if url:
            return url

    return None


def build_chapter_html(title, content_el):
    # NOTE: deliberately no leading <?xml ...?> declaration here - ebooklib's
    # internal nav-page generator parses this string with lxml.html, which
    # rejects a `str` containing an encoding declaration ("Unicode strings
    # with encoding declaration are not supported"). ebooklib adds the real
    # XML declaration itself when it serializes the final file.
    body_html = content_el.decode_contents()
    return f"""<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>{title}</title></head>
<body>
<h1>{title}</h1>
{body_html}
</body>
</html>"""


def strip_xml_declaration(html_str):
    """Drop a leading <?xml ...?> declaration, if present.

    Needed whenever HTML we already wrote out (or that ebooklib serialized)
    gets fed back in as the `.content` of a NEW EpubHtml item: ebooklib's
    internal nav-page generator parses `.content` with lxml.html, which
    rejects a `str` containing an encoding declaration.
    """
    return re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", html_str)


def extract_chapter_title_from_html(html_str, fallback):
    """Recover a chapter's title from its own <h1> (see build_chapter_html)."""
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html_str, re.S)
    if m:
        text = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if text:
            return text
    return fallback


# ---------------------------------------------------------------------------
# --update: resuming an existing epub
# ---------------------------------------------------------------------------

def load_existing_epub_state(out_path):
    """Read back an epub this script previously wrote: its chapters (in
    order, with titles recovered) and its stashed resume metadata."""
    existing_book = epub.read_epub(str(out_path))

    meta_item = existing_book.get_item_with_id(META_ITEM_ID)
    if meta_item is None:
        log(f"ERROR: {out_path} doesn't contain the resume metadata this script needs for --update.")
        log("       It may predate the --update feature, or wasn't created by this script.")
        log("       Delete/rename it and run once WITHOUT --update to rebuild from scratch.")
        sys.exit(1)
    meta = json.loads(meta_item.get_content().decode("utf-8"))

    chapter_items = sorted(
        (i for i in existing_book.get_items_of_type(ebooklib.ITEM_DOCUMENT) if i.get_name().startswith("chap_")),
        key=lambda i: i.get_name(),
    )
    chapters = []
    for item in chapter_items:
        content = strip_xml_declaration(item.get_content().decode("utf-8"))
        title = extract_chapter_title_from_html(content, fallback=item.get_name())
        chapters.append({"file_name": item.get_name(), "title": title, "content": content})

    return chapters, meta


def discover_next_url(browser, url, next_selector):
    """Fetch a single page (fresh, isolated context) purely to read off its
    'next chapter' link - used by --update to find where to resume without
    re-saving the already-collected last chapter."""
    context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
    page = context.new_page()
    try:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except PlaywrightTimeoutError:
            log("  ! page load timed out while checking for new chapters, continuing with whatever loaded")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            pass
        prune_hidden_elements(page)
        html = page.content()
    finally:
        context.close()
    soup = BeautifulSoup(html, "html.parser")
    return find_next_link(soup, url, next_selector)


# ---------------------------------------------------------------------------
# TOC mode
# ---------------------------------------------------------------------------

def load_toc_chapter_urls(browser, toc_url, start_url):
    log(f"Loading table of contents: {toc_url}")
    # Fresh, storage-free context - see the big comment in main() about why
    # every page load in this script gets its own isolated context.
    context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
    page = context.new_page()
    page.goto(toc_url, wait_until="networkidle", timeout=45000)
    prune_hidden_elements(page)
    soup = BeautifulSoup(page.content(), "html.parser")
    context.close()

    start_path = urlparse(start_url).path.rstrip("/")
    same_book_prefix = "/".join(start_path.split("/")[:-1])  # e.g. /chapter/slime-evolution

    urls, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(toc_url, a["href"])
        path = urlparse(href).path.rstrip("/")
        if path.startswith(same_book_prefix) and path != same_book_prefix and href not in seen:
            urls.append(href)
            seen.add(href)

    if start_path not in [urlparse(u).path.rstrip("/") for u in urls]:
        log("ERROR: --start-url was not found among the links on the TOC page.")
        log("       Check that --start-url exactly matches a chapter link on --toc-url.")
        sys.exit(1)

    start_index = [urlparse(u).path.rstrip("/") for u in urls].index(start_path)
    return urls[start_index:]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Scrape a web novel chapter-by-chapter into an EPUB.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--start-url", help="URL of the first chapter to scrape (required unless --update)")
    p.add_argument("--chapters", type=int, default=None,
                    help="How many chapters (webpages) to fetch. Omit to fetch ALL available - "
                         "follows next-links (or walks the TOC) until none remain. With --update, "
                         "this caps how many newly published chapters get added.")
    p.add_argument("--title", help="Book title (required unless --update, where it's read back from the epub)")
    p.add_argument("--author", help="Author name (required unless --update, where it's read back from the epub)")
    p.add_argument("--output", help="Output .epub path (default: <title>.epub). Required with --update.")
    p.add_argument("--toc-url", help="Table-of-contents page URL; if set, walk chapters via the TOC instead of following in-page 'next' links")
    p.add_argument("--delay", type=float, default=1.5, help="Seconds to wait between chapter requests (default: 1.5). Lower this to go faster.")
    p.add_argument("--settle-timeout", type=float, default=8.0,
                    help="Max seconds to wait for the network to go idle after each page loads, as a "
                         "best-effort buffer for late-loading content (default: 8.0). This is the "
                         "biggest hidden time cost on sites with ads/analytics that never truly go "
                         "idle, since it then waits the FULL timeout on every chapter. Safe to lower "
                         "(try 2-3) - the title-change check and duplicate-content detection are what "
                         "actually guard against stale content, and will retry automatically if a "
                         "chapter didn't finish loading in time.")
    p.add_argument("--title-wait-timeout", type=float, default=15.0,
                    help="Max seconds to wait for the browser tab title to change after navigating "
                         "(default: 15.0). Usually resolves almost instantly once the new page loads, "
                         "so this rarely matters for speed - it's a ceiling, not a fixed wait.")
    p.add_argument("--site", default=site,
                    help=f"Current address of the novel site (default: {site}). Chapter links on an old "
                         f"address ({', '.join(old_sites)}) are switched to this one automatically.")
    p.add_argument("--save-every", type=int, default=update, metavar="N",
                    help=f"Save the epub after every N new chapters so progress isn't lost if the "
                         f"run crashes or is stopped (default: {update}). 0 = only save at the end.")
    p.add_argument("--title-selector", help="CSS selector override for the per-chapter title")
    p.add_argument("--content-selector", help="CSS selector override for the chapter body container")
    p.add_argument("--next-selector", help="CSS selector override for the 'next chapter' link")
    p.add_argument("--strip-phrase", action="append", default=[], help="Text (exact paragraph match) to drop, e.g. a site watermark. Repeatable.")
    p.add_argument("--inspect", action="store_true", help="Fetch chapters and print what was detected WITHOUT writing an epub")
    p.add_argument("--headful", action="store_true", help="Show the browser window (useful for debugging)")
    p.add_argument("--update", action="store_true",
                    help="Add newly published chapters to the existing epub at --output instead of "
                         "rebuilding from scratch. Resumes automatically from the last chapter saved "
                         "(recorded in the epub's own metadata by a previous run of this script).")
    return p.parse_args()


def save_epub(out_path, title, author, chapters, meta_out):
    """Write every chapter collected so far to out_path.

    Builds a brand-new EpubBook on each call (rather than re-writing one
    book object) so it can safely be called many times in one run - once
    every --save-every chapters, and once at the end. Writes to a temporary file
    first and then swaps it in, so a crash DURING a save can't leave a
    half-written, unreadable epub where the good one used to be.
    """
    book = epub.EpubBook()
    book.set_identifier(f"webnovel-{sanitize_filename(title)}")
    book.set_title(title)
    book.set_language("en")
    book.add_author(author)

    spine = ["nav"]
    toc_entries = []
    for ch in chapters:
        c = epub.EpubHtml(title=ch["title"], file_name=ch["file_name"], lang="en")
        c.content = ch["content"]
        book.add_item(c)
        spine.append(c)
        toc_entries.append(c)

    book.toc = tuple(toc_entries)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine

    book.add_item(epub.EpubItem(
        uid=META_ITEM_ID, file_name=META_FILENAME,
        media_type="application/json",
        content=json.dumps(meta_out).encode("utf-8"),
    ))

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    epub.write_epub(str(tmp_path), book)
    tmp_path.replace(out_path)


def main():
    args = parse_args()

    existing_chapters = []
    meta = {}

    if args.update:
        if not args.output:
            log("ERROR: --update requires --output pointing at the existing .epub file to update.")
            sys.exit(1)
        out_path = Path(args.output)
        if not out_path.exists():
            log(f"ERROR: --update was given but no file exists at {out_path}.")
            log("       Run the script once WITHOUT --update first to create it.")
            sys.exit(1)
        existing_chapters, meta = load_existing_epub_state(out_path)
        log(f"--update: {out_path} currently has {len(existing_chapters)} chapter(s); "
            f"last saved chapter was {meta.get('last_chapter_url')}")
    else:
        missing = [flag for flag, val in
                   (("--start-url", args.start_url), ("--title", args.title), ("--author", args.author))
                   if not val]
        if missing:
            log(f"ERROR: {', '.join(missing)} required (unless using --update).")
            sys.exit(1)
        out_path = Path(args.output) if args.output else Path(f"{sanitize_filename(args.title)}.epub")

    title = args.title or meta.get("title")
    author = args.author or meta.get("author")
    toc_url = args.toc_url or meta.get("toc_url")
    if not title or not author:
        log("ERROR: could not determine book title/author - pass --title/--author.")
        sys.exit(1)

    # Switch any links on the site's old address over to its current one
    # (see `site` / old_sites at the top of the file).
    args.start_url = migrate_url(args.start_url, args.site)
    toc_url = migrate_url(toc_url, args.site)
    for key in ("start_url", "last_chapter_url"):
        if meta.get(key):
            new_url = migrate_url(meta[key], args.site)
            if new_url != meta[key]:
                log(f"Site moved: {meta[key]}\n         -> {new_url}")
                meta[key] = new_url

    # Fill in the known-good selectors for this site for any not given.
    first_url = meta.get("last_chapter_url") if args.update else args.start_url
    defaults = SITE_DEFAULT_SELECTORS.get(_host(first_url or ""), {})
    if args.next_selector is None:
        args.next_selector = defaults.get("next")
    if args.content_selector is None:
        args.content_selector = defaults.get("content")
    if args.title_selector is None:
        args.title_selector = defaults.get("title")

    existing_count = len(existing_chapters)

    # Every chapter that belongs in the epub: those already in it (--update)
    # plus each new one as it's fetched. save_epub() writes this whole list.
    all_chapters = list(existing_chapters)
    collected = 0
    last_saved_url = meta.get("last_chapter_url") if args.update else None
    saved_count = 0  # how many new chapters are already safely on disk

    def build_meta():
        return {
            "schema": 1,
            "start_url": meta.get("start_url") if args.update else args.start_url,
            "toc_url": toc_url,
            "last_chapter_url": last_saved_url,
            "title": title,
            "author": author,
            "chapter_count": existing_count + collected,
        }

    def checkpoint(reason):
        nonlocal saved_count
        if args.inspect or collected == 0 or collected == saved_count:
            return
        save_epub(out_path, title, author, all_chapters, build_meta())
        saved_count = collected
        log(f"  saved {out_path} ({existing_count + collected} chapters total) - {reason}")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not args.headful)

            # ---- Work out what needs fetching this run ----
            chapter_urls = None     # a predetermined list = TOC mode; None = discover via next-link
            start_fetch_url = None

            if args.update:
                resume_from_url = meta["last_chapter_url"]
                if toc_url:
                    full_list = load_toc_chapter_urls(browser, toc_url, resume_from_url)
                    chapter_urls = full_list[1:]  # [0] is the already-saved last chapter
                    if args.chapters is not None:
                        chapter_urls = chapter_urls[: args.chapters]
                    if not chapter_urls:
                        log("Already up to date - no new chapters found on the table of contents.")
                        browser.close()
                        return
                else:
                    next_url = discover_next_url(browser, resume_from_url, args.next_selector)
                    if next_url is None:
                        log("Already up to date - no new 'next chapter' link found.")
                        browser.close()
                        return
                    start_fetch_url = next_url
            elif toc_url:
                chapter_urls = load_toc_chapter_urls(browser, toc_url, args.start_url)
                if args.chapters is not None:
                    chapter_urls = chapter_urls[: args.chapters]
            else:
                start_fetch_url = args.start_url

            using_toc_list = chapter_urls is not None

            current_url = start_fetch_url
            # Tracks the previous chapter's <title> and a content snippet. Used
            # below to actively confirm the browser has actually rendered a NEW
            # page before we read it - see the big comment at the goto call.
            previous_title = None
            previous_signature = None

            chapter_index = 0
            while True:
                if args.chapters is not None and chapter_index >= args.chapters:
                    break
                if using_toc_list:
                    if chapter_index >= len(chapter_urls):
                        break
                    url = chapter_urls[chapter_index]
                else:
                    url = current_url
                    if not url:
                        hint = ""
                        if args.chapters is not None and chapter_index < args.chapters:
                            hint = (" If the site has one but it wasn't detected, pass --next-selector, "
                                    "or use --toc-url instead.")
                        log(f"Stopped: no more chapters found after {collected} new chapter(s).{hint}")
                        break

                overall_num = existing_count + chapter_index + 1
                label = f"{overall_num}/{existing_count + args.chapters}" if args.chapters is not None else str(overall_num)
                log(f"[{label}] Fetching {url}")

                # Some JS-heavy sites (this one included) apparently cache
                # per-chapter "reading content" client-side (localStorage/
                # IndexedDB-style caching is common with React Query/SWR) keyed
                # in a way that doesn't get invalidated on a plain reload - the
                # page shell and <title> update correctly per URL, but the
                # article body itself stays stuck on whatever was cached first.
                # That cache lives in browser storage, which persists across
                # page.reload() within the same context. To defeat it, EVERY
                # attempt below runs in a brand-new, storage-free browser
                # context (no cookies, no localStorage, no IndexedDB, no
                # Service Worker registrations carried over) - as close to a
                # fresh incognito tab as possible - so there's nothing left for
                # a stale client-side cache to read from.
                max_attempts = 3
                content_el = text_len = soup = chapter_title = signature = None
                for attempt in range(1, max_attempts + 1):
                    if attempt > 1:
                        log(f"  retry {attempt}/{max_attempts}: {url} (fresh browser session)")

                    context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
                    page = context.new_page()
                    try:
                        try:
                            # domcontentloaded (not networkidle) as the primary
                            # gate: on sites with analytics beacons, ads, or
                            # long-lived connections, "networkidle" can time out
                            # on every single navigation. The checks below are
                            # the real safeguard against reading stale content;
                            # this goto just needs to get the navigation started.
                            page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        except PlaywrightTimeoutError:
                            log("  ! page load timed out, continuing with whatever loaded")

                        if previous_title is not None:
                            try:
                                page.wait_for_function(
                                    "(prev) => document.title !== prev",
                                    arg=previous_title,
                                    timeout=args.title_wait_timeout * 1000 * attempt,
                                )
                            except PlaywrightTimeoutError:
                                log("  ! page title didn't change after navigating - the new chapter may not "
                                    "have finished loading; content below could be stale/duplicated")

                        # Best-effort extra settle time for any late-loading content.
                        # Not fatal if this times out - the checks above and below
                        # are what actually guard against stale content.
                        try:
                            page.wait_for_load_state("networkidle", timeout=args.settle_timeout * 1000 * attempt)
                        except PlaywrightTimeoutError:
                            pass

                        prune_hidden_elements(page)
                        html = page.content()
                        page_title_now = page.title()
                    finally:
                        context.close()

                    soup = BeautifulSoup(html, "html.parser")
                    content_el, text_len = find_content(soup, args.content_selector)

                    if content_el is None or text_len < MIN_PARAGRAPH_CHARS_FOR_CONTENT:
                        log(f"  ! Could not find chapter body text on {url} (best guess had {text_len} "
                            f"chars). Browser tab title right now: {page_title_now!r}")
                        content_el = None
                        if attempt < max_attempts:
                            time.sleep(2 * attempt)
                            continue
                        break

                    signature = content_el.get_text(" ", strip=True)[:300]
                    log(f"  tab title: {page_title_now!r} | content: {text_len} chars")

                    if previous_signature is not None and signature == previous_signature:
                        log(f"  ! Content is identical to the previous chapter (attempt {attempt}/{max_attempts}).")
                        content_el = None
                        if attempt < max_attempts:
                            time.sleep(2 * attempt)
                            continue
                        log("  ! Gave up after retries - stopping here rather than writing duplicate "
                            "chapters. This site may need longer waits than the script allows for; "
                            "try again later, or ask for the timeouts to be tuned further with this log "
                            "output.")
                        break

                    break  # got distinct, real content - stop retrying

                if content_el is None:
                    break

                content_el = sanitize_content(content_el)
                chapter_title = find_title(soup, content_el, args.title_selector)

                for p_tag in content_el.find_all("p"):
                    if p_tag.get_text(strip=True) in args.strip_phrase:
                        p_tag.decompose()

                # Many sites repeat the chapter title as a heading inside the
                # content container itself; drop it so we don't end up with the
                # title twice (once from find_title/our own <h1>, once from theirs).
                def _norm(s):
                    return re.sub(r"\s+", " ", s).strip().lower()

                for heading in content_el.find_all(["h1", "h2", "h3"]):
                    h_text = _norm(heading.get_text())
                    if h_text and (h_text in _norm(chapter_title) or _norm(chapter_title) in h_text):
                        heading.decompose()

                if not using_toc_list:
                    next_url = find_next_link(soup, url, args.next_selector)

                if args.inspect:
                    snippet = content_el.get_text(" ", strip=True)[:400]
                    print("=" * 70)
                    print(f"URL:      {url}")
                    print(f"Title:    {chapter_title}")
                    print(f"Content:  {text_len} chars of paragraph text. First 400 chars:")
                    print(f"          {snippet}")
                    if not using_toc_list:
                        print(f"Next URL: {next_url}")
                    print("=" * 70)
                else:
                    chap_id = f"chap_{existing_count + chapter_index + 1:04d}"
                    all_chapters.append({
                        "file_name": f"{chap_id}.xhtml",
                        "title": chapter_title,
                        "content": build_chapter_html(chapter_title, content_el),
                    })

                collected += 1
                last_saved_url = url
                previous_title = page_title_now
                previous_signature = signature
                chapter_index += 1

                if args.save_every and collected % args.save_every == 0:
                    checkpoint(f"autosave every {args.save_every} chapters")

                if not using_toc_list:
                    current_url = next_url

                time.sleep(args.delay)

            browser.close()
    except BaseException:
        # Crash, network error or Ctrl+C: keep whatever was fetched so far.
        try:
            checkpoint("saved before exiting on error")
        except Exception as save_err:
            log(f"  ! could not save progress before exiting: {save_err}")
        raise

    if args.inspect:
        log(f"Inspect mode: no epub written. Reviewed {collected} new chapter(s).")
        return

    if collected == 0:
        if args.update:
            log("No new chapters were collected; leaving the existing epub untouched.")
        else:
            log("No chapters were collected; nothing to write.")
        sys.exit(1)

    checkpoint("finished")
    if args.update:
        log(f"Added {collected} new chapter(s) - {out_path} now has {existing_count + collected} total.")
    else:
        log(f"Wrote {collected} chapter(s) to {out_path}")


if __name__ == "__main__":
    main()