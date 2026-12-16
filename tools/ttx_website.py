#!/usr/bin/env python3
"""LynxFax pages from a repeater's website (WordPress).

Reads chosen pages through WordPress's own API (wp-json, the text without
the site's look, so a new theme does not break it), keeps the English,
fits it to teletext's 40 columns, and writes TTI pages: each website page
becomes one teletext page, or a run of them (500, 501, 502...) when it is
long, each section starting a new one, with rotating subpages where a
section is longer than a screen. Runs where the logbook runs (Lewiston),
hourly; a page is written and sent only when it has changed.

    python3 ttx_website.py --post http://192.168.40.100:8080
    python3 ttx_website.py --out preview/        # just write the files
    python3 ttx_website.py --from-dir wp/ --out preview/   # saved wp_<id>.json
    python3 ttx_website.py --map "500 1805 Technical" --map "600 8996 Lynx apps" ...

A LynxFax block on a website page decides what goes on air: a <div
class="lynxfax" style="display:none"> (hidden from visitors) holding <h2>
(each starts a new screen, its text on the banner), <h3>, <p> and <ul>. A
page with one goes on one teletext page, its screens as rotating subpages;
a page without one is converted whole. Pages that need a log-in are never
sent. Lynx-Tx runs this every few minutes (the LynxFax website card); it
asks WordPress only when each page was last changed, and fetches a page
only when that has moved.

Words in NEVER (the site's location) are never put on air: a block that
names one is left out (10 Dec 2026: the index must not name the site).
"""
import argparse
import html
import html.parser
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402
import lynxfax_net  # noqa: E402

SITE = "https://gb3oo.co.uk"
HOST = "gb3oo.co.uk"          # shown on the pages: set from --site
STATION = "GB3OO"             # --station

# Teletext page -> (WordPress page id, title); a page without a LynxFax
# block may run on to the next numbers (500, 501...), MOST at most.
PAGES = {
    0x110: (6, "About GB3OO"),
    0x400: (2066, "Watch on line"),
    0x500: (1805, "Technical"),
    0x600: (8996, "Lynx apps"),
    0x700: (5324, "Panels for sale"),
}
MOST = 4
MAX_SUBPAGES = 9

# Paddlesworth only (Justin, 11 Dec 2026): the site owners asked that the
# site is never named, so no one turns up and bothers the farmer. Folkestone,
# the town, is fine (the weather has a page for it).
NEVER = ("paddlesworth",)

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39

BODY_FIRST, BODY_LAST = 6, 21       # rows for the text
WIDTH = 38                          # colour code, space, 38 characters
CYCLE_S = 20                        # seconds a subpage shows

BLOCK = {"p", "div", "section", "li", "h1", "h2", "h3", "h4", "h5", "h6",
         "td", "th", "tr", "ul", "ol", "table", "blockquote", "figcaption"}
DROP_TAGS = {"style", "script", "link", "noscript", "svg", "iframe", "button",
             "figure", "img", "form", "select", "input"}
# Classes whose whole element is not for teletext: the French, the icons,
# "Skip to" links, buttons and step numbers.
DROP_CLASS = re.compile(r"(^|[\s-])(fr|fr-tag|fr-hero|fr-main|rx-fr|icon|glyph|"
                        r"skip-link|hero-cta|register-btn|btn|jump|back|"
                        r"step-num|part-num|arrow|dot|ghost|pill)($|\s)")


class Blocks(html.parser.HTMLParser):
    """HTML to [(kind, text)]: kind h (big heading), s (small heading),
    l (list item) or p, with any bold lead-in marked by \\x00."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.text = []
        self.kind = "p"
        self.drop = 0               # depth inside something dropped
        self.stack = []

    def flush(self):
        t = re.sub(r"\s+", " ", "".join(self.text)).strip()
        self.text = []
        if t:
            self.out.append((self.kind, t))
        self.kind = "p"

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "hr", "img", "link", "input", "meta"):
            if tag in ("br", "hr") and not self.drop:
                self.flush()
            return
        a = dict(attrs)
        dropped = (tag in DROP_TAGS or DROP_CLASS.search(a.get("class") or "")
                   or a.get("aria-hidden") == "true")
        self.stack.append((tag, bool(dropped)))
        if dropped:
            self.drop += 1
            return
        if self.drop:
            return
        if tag in BLOCK:
            self.flush()
            if tag in ("h1", "h2"):
                self.kind = "h"
            elif tag in ("h3", "h4", "h5", "h6"):
                self.kind = "s"
            elif tag == "li":
                self.kind = "l"
        elif tag in ("strong", "b") and not "".join(self.text).strip():
            self.text.append("\x00")          # a bold lead-in

    def handle_endtag(self, tag):
        while self.stack:
            t, dropped = self.stack.pop()
            if dropped:
                self.drop -= 1
            elif not self.drop and t in BLOCK:
                self.flush()
            elif not self.drop and t in ("strong", "b") and "\x00" in "".join(self.text):
                self.text.append("\x01")
            if t == tag:
                break

    def handle_data(self, data):
        if not self.drop:
            self.text.append(data)

    def close(self):
        super().close()
        self.flush()


def plain(s):
    """Website text to what teletext's English set can show."""
    s = (s.replace("’", "'").replace("‘", "'").replace("“", '"')
         .replace("”", '"').replace(" ", " ").replace("…", "...")
         .replace("·", "-").replace("×", "x").replace("–", "-")
         .replace("−", "-").replace("°", " deg").replace("™", ""))
    s = re.sub(r"\s*—\s*", ", ", s)                    # no long dashes
    s = re.sub(r"\s*[→←↗➜]\s*$", "", s)   # trailing arrows
    s = s.replace("→", "to")
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        if ch == "£" or 0x20 <= ord(ch) < 0x7F or ch in "\x00\x01":
            out.append(ch)
        elif unicodedata.combining(ch):
            continue
    return re.sub(r" {2,}", " ", "".join(out)).strip()


def clean(blocks):
    """English only, no location, nothing empty, no doubles."""
    out = []
    for kind, t in blocks:
        t = plain(t)
        bare = t.replace("\x00", "").replace("\x01", "").strip()
        if not bare or re.match(r"^(FR\b|Skip to\b)", bare):
            continue
        if any(w in bare.lower() for w in NEVER):
            continue
        if " " not in bare and len(bare) < 6:       # "MAP", "New": buttons, badges
            continue
        # "Technical / Technique": keep the English half
        if (kind in ("h", "s") or len(bare) < 60) and " / " in bare:
            t = bare = bare.split(" / ")[0]
        if out and out[-1][1].replace("\x00", "").replace("\x01", "") == bare:
            continue
        out.append((kind, t))
    return out


def wrap(text, width=WIDTH):
    words, lines, line = text.split(" "), [], ""
    for w in words:
        while len(w) > width:
            if line:
                lines.append(line)
                line = ""
            lines.append(w[:width])
            w = w[width:]
        if not line:
            line = w
        elif len(line) + 1 + len(w) <= width:
            line += " " + w
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    return lines


def lines_for(kind, t):
    """A block as teletext rows: [(row text, rows it takes)]."""
    if kind == "h":
        return [(YELLOW + DOUBLE + " " + l.upper() if len(l) <= 20 else
                 YELLOW + " " + l.upper(), 2 if len(l) <= 20 else 1)
                for l in wrap(t.replace("\x00", "").replace("\x01", ""), 37)]
    if kind == "s":
        return [(CYAN + " " + l, 1) for l in wrap(t.replace("\x00", "").replace("\x01", ""))]
    lead = ""
    if t.startswith("\x00") and "\x01" in t:
        lead, t = t[1:].split("\x01", 1)
        lead, t = lead.strip(), t.strip()
        if t and not lead.endswith((":", ".", "?", "!")):
            lead += ":"
    t = t.replace("\x00", "").replace("\x01", "")
    full = (lead + " " + t).strip() if lead else t
    # A list item: "- " then the text, its later lines indented to match.
    pre, width = ("- ", WIDTH - 2) if kind == "l" else ("", WIDTH)
    rows = []
    for i, l in enumerate(wrap(full, width)):
        p = pre if i == 0 else " " * len(pre)
        if i == 0 and lead and len(lead) < len(l):
            rows.append((GREEN + " " + p + l[:len(lead)] + WHITE + l[len(lead) + 1:], 1))
        elif lead and len(" ".join(wrap(full, width)[:i + 1])) <= len(lead):
            rows.append((GREEN + " " + p + l, 1))
        else:
            rows.append((WHITE + " " + p + l, 1))
    return rows


def sections(blocks):
    """Split at each big heading: [(heading or None, blocks)]."""
    out = [(None, [])]
    for kind, t in blocks:
        if kind == "h":
            out.append((t, []))
        else:
            out[-1][1].append((kind, t))
    return [(h, b) for h, b in out if b]


def screens(blocks):
    """Blocks to screens of rows (each a {row: text}), a blank row between
    blocks, never a heading as a screen's last line."""
    pages, rows, r = [], {}, BODY_FIRST
    for i, (kind, t) in enumerate(blocks):
        ls = lines_for(kind, t)
        need = sum(n for _, n in ls) + (1 if kind in ("h", "s") else 0)
        if kind in ("h", "s") and i + 1 < len(blocks):
            # and what follows, as it moves whole when it fits a screen:
            # never a heading alone at the foot of a screen
            nxt_rows = sum(n for _, n in lines_for(*blocks[i + 1]))
            need += 1 + (nxt_rows if nxt_rows <= BODY_LAST - BODY_FIRST + 1 else 1)
        if r > BODY_FIRST and r + need - 1 > BODY_LAST and (kind in ("h", "s") or
                                                            need <= BODY_LAST - BODY_FIRST + 1):
            pages.append(rows)
            rows, r = {}, BODY_FIRST
        for text, n in ls:
            if r + n - 1 > BODY_LAST:
                pages.append(rows)
                rows, r = {}, BODY_FIRST
            rows[r] = text
            if n == 2:
                rows[r + 1] = text
            r += n
        nxt = blocks[i + 1][0] if i + 1 < len(blocks) else None
        if not (kind == "l" and nxt == "l"):       # a list stays together
            r += 1
    if rows:
        pages.append(rows)
    return pages


def banner(title, sub):
    top = BLUE + NEWBG + YELLOW + DOUBLE + " " + title[:30]
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + " " + sub[:36], 4: RULE}


FASTEXT = teletext.fastext("Logbook", "Previous", "Next", "Index")
# Bumped when the page layout or the Fastext links change, so pages built
# before are rebuilt rather than sent again from the saved state.
FORMAT = 3


class _Find(html.parser.HTMLParser):
    """Where the LynxFax block starts and ends in the page."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.start = self.end = None

    def handle_starttag(self, tag, attrs):
        if self.end is not None:
            return
        if self.depth:
            if tag == "div":
                self.depth += 1
        elif tag == "div" and "lynxfax" in (dict(attrs).get("class") or "").split():
            self.depth = 1
            self.start = self._pos() + len(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.depth and tag == "div":
            self.depth -= 1
            if not self.depth:
                self.end = self._pos()

    def _pos(self):
        line, col = self.getpos()
        return self.offsets[line - 1] + col


def lynxfax_block(page_html):
    f = _Find()
    f.offsets, n = [], 0
    for line in page_html.splitlines(True):
        f.offsets.append(n)
        n += len(line)
    f.feed(page_html)
    if f.start is None or f.end is None:
        return None
    return page_html[f.start:f.end]


def _bare(t):
    return t.replace("\x00", "").replace("\x01", "")


def _subpages(title, parts):
    """[(banner subtitle, rows)] to subpages, numbered 1/n at the foot."""
    parts = parts[:MAX_SUBPAGES]
    subs = []
    for j, (sub, rows) in enumerate(parts, 1):
        page = banner(title.upper(), sub or ("From " + HOST)[:36])
        page.update(rows)
        more = f"{j}/{len(parts)}" if len(parts) > 1 else ""
        page[22] = RULE
        foot = (" More at " + HOST)[:33]
        page[23] = WHITE + foot + " " * (38 - len(foot) - len(more)) + YELLOW + more
        page[24] = FASTEXT
        subs.append(page)
    return subs


def build(no, title, page_html):
    """One website page to {teletext page number: [subpage rows]}."""
    block = lynxfax_block(page_html)
    p = Blocks()
    p.feed(block if block is not None else page_html)
    p.close()
    blocks = clean(p.out)
    if block is not None:
        # One teletext page: each <h2> starts a screen and names it.
        parts = []
        for h, b in sections(blocks):
            for rows in screens(b):
                parts.append((_bare(h or ""), rows))
        return {no: _subpages(title, parts)}
    secs = sections(blocks)
    merged = []
    for h, b in secs:          # small sections together, not mostly one-liners
        if merged and (len(b) < 3 or len(merged[-1][1]) < 3) and \
                len(merged[-1][1]) + len(b) < 12:
            merged[-1] = (merged[-1][0], merged[-1][1] + ([("s", h)] if h else []) + b)
        else:
            merged.append((h, b))
    out = {}
    for i, (h, b) in enumerate(merged[:MOST]):
        out[no + i] = _subpages(title, [(_bare(h or ""), rows) for rows in screens(b)[:6]])
    return out


def links_for(no, numbers):
    """Fastext: red logbook, green the page before (else the index), yellow
    the next page (else the index), cyan the index. Green and yellow step
    back and forth through the pages (Justin, 11 Dec 2026)."""
    later = [n for n in numbers if n > no]
    earlier = [n for n in numbers if n < no]
    return [0x200, earlier[-1] if earlier else 0x100, later[0] if later else 0x100,
            0x100, 0x100, 0x8FF]


def write_page(no, subs, numbers, description):
    """Several subpages in one TTI file, each starting at its own PN."""
    lines = [f"DE,{description}", f"CT,{CYCLE_S},T"]
    many = len(subs) > 1
    for j, rows in enumerate(subs, 1):
        lines += [f"PN,{no:03X}{j if many else 0:02X}", f"SC,{j if many else 0:04X}", "PS,8000"]
        for r in sorted(rows):
            codes = teletext.from_text(rows[r])[:40]
            text = "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c) for c in codes)
            lines.append(f"OL,{r},{text}")
        lines.append("FL," + ",".join(f"{p:03X}" for p in links_for(no, numbers)))
    return "\r\n".join(lines) + "\r\n"


def key_label(title):
    """A coloured key's label: nine characters, so the title if it fits,
    else its first word ("Lynx family" -> "Lynx")."""
    title = title.strip()
    return title if len(title) <= 9 else title.split()[0][:9]


def index_page(entries, green=None, yellow=None):
    """Page 100 from what is on air: the logbook, how to watch, then the
    website's pages and the others (weather, wiki). entries: [(page number,
    title)]. Twelve lines a screen; a longer index runs on to rotating
    subpages (1/2, 2/2...), so nothing is cut off. Its coloured keys are
    shortcuts, as Ceefax's index was (Justin, 11 Dec 2026): green and yellow
    are (page, label) given by Lynx-Tx, the wiki and the weather, else How
    to watch and the first page listed."""
    green = green or (0x300, "Watch")
    yellow = yellow or ((entries[0][0], "Next") if entries else (0x100, ""))
    lines = sorted([(0x200, "Logbook: stations worked"), (0x300, f"How to watch {STATION}")] + entries)
    per = 12                                    # rows 9 to 20
    chunks = [lines[i:i + per] for i in range(0, len(lines), per)][:MAX_SUBPAGES] or [[]]
    many = len(chunks) > 1
    out = ["DE,LynxFax index", f"CT,{CYCLE_S},T"]
    for j, chunk in enumerate(chunks, 1):
        rows = banner("LynxFax", f"The {STATION} pages")
        rows[6] = YELLOW + f" Welcome to LynxFax on {STATION}"
        rows[8] = CYAN + " INDEX"
        for r, (no, t) in enumerate(chunk, 9):
            t = t[:30]
            rows[r] = WHITE + " " + t + " " + "." * (33 - len(t)) + YELLOW + f"{no:03X}"
        more = f"{j}/{len(chunks)}" if many else ""
        rows[22] = WHITE + " Press the" + RED + "red" + WHITE + "button for the logbook."
        if more:
            rows[23] = " " * (38 - len(more)) + YELLOW + more
        rows[24] = teletext.fastext("Logbook", green[1], yellow[1], "Index")
        out += [f"PN,100{j if many else 0:02X}", f"SC,{j if many else 0:04X}", "PS,8000"]
        out += ["OL,%d,%s" % (n, "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c)
                                         for c in teletext.from_text(rows[n])[:40]))
                for n in sorted(rows)]
        out.append("FL,200,%03X,%03X,100,100,8FF" % (green[0], yellow[0]))
    return "\r\n".join(out) + "\r\n"


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "LynxFax/1.0 (G8YTZ)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(lynxfax_net.read(r).decode("utf-8"))


def modified_dates(site, from_dir=None):
    """{WordPress id: when last changed}, one request for every page."""
    if from_dir:
        out = {}
        for n in os.listdir(from_dir):
            m = re.match(r"wp_(\d+)\.json$", n)
            if m:
                out[int(m.group(1))] = str(os.path.getmtime(os.path.join(from_dir, n)))
        return out
    pages = _get(f"{site}/wp-json/wp/v2/pages?per_page=100&_fields=id,modified")
    return {int(p["id"]): p["modified"] for p in pages}


def fetch(site, wp_id, from_dir=None):
    """The page's HTML, or None when it needs a log-in."""
    if from_dir:
        with open(os.path.join(from_dir, f"wp_{wp_id}.json"), encoding="utf-8") as f:
            d = json.load(f)
    else:
        d = _get(f"{site}/wp-json/wp/v2/pages/{wp_id}?_fields=id,title,content")
    title = html.unescape((d.get("title") or {}).get("rendered", ""))
    content = d.get("content") or {}
    if content.get("protected") or title.strip().lower() == "restricted content":
        return None
    return content.get("rendered", "")


def send(base, name, text):
    req = urllib.request.Request(f"{base.rstrip('/')}/api/teletext/page/{name}",
                                 data=None if text is None else text.encode("latin-1"),
                                 method="DELETE" if text is None else "POST",
                                 headers={"Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def map_lines(items):
    """The map as [(teletext page or None, website page, title or None)]:
    a line is "500 1805 Technical", or the page's address with or without a
    page number and title ("https://gb3jt.co.uk/1805-2/", "500 /1805-2/
    Technical"). A page given no number gets the next free one from 400."""
    out = []
    for it in items:
        for line in it.splitlines():
            parts = line.replace(",", " ").split(None, 2)
            if not parts or parts[0].startswith("#"):
                continue
            no = None
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", parts[0]) and len(parts) > 1:
                no = teletext.parse_page_no(parts[0])
                parts = parts[1:] if len(parts) == 2 else [parts[1]] + parts[2].split(None, 1)
            ref, title = parts[0], (" ".join(parts[1:]).strip() or None)
            if not (ref.isdigit() or "/" in ref or "." in ref):
                raise SystemExit(f"map line {line.strip()!r}: a website page id or address")
            out.append((no, int(ref) if ref.isdigit() else ref, title))
    return out


def resolve(site, ref, cache):
    """A page address to (WordPress id, title). The site's home page is
    found from its own HTML (WordPress marks the page id on <body>)."""
    if isinstance(ref, int):
        return ref, None
    if ref in cache:
        return tuple(cache[ref])
    path = urllib.parse.urlparse(ref if "://" in ref else site + "/" + ref.lstrip("/")).path
    slug = [x for x in path.split("/") if x][-1:] or [""]
    if not slug[0]:
        req = urllib.request.Request(site + "/", headers={"User-Agent": "LynxFax/1.0 (G8YTZ)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            m = re.search(r'<body[^>]*\bpage-id-(\d+)', lynxfax_net.read(r).decode("utf-8", "replace"))
        if not m:
            raise RuntimeError("the home page is not a WordPress page")
        wp_id = int(m.group(1))
        found = _get(f"{site}/wp-json/wp/v2/pages/{wp_id}?_fields=id,title")
    else:
        got = _get(f"{site}/wp-json/wp/v2/pages?slug={urllib.parse.quote(slug[0])}&_fields=id,title")
        if not got:
            raise RuntimeError(f"no page {slug[0]} on the website")
        found = got[0]
    out = (int(found["id"]), html.unescape(found["title"]["rendered"]))
    cache[ref] = out
    return out


def extras(items):
    """Pages made by other tools (the weather), for the index: "800 Weather"."""
    out = []
    for item in items:
        no, _, title = item.strip().partition(" ")
        try:
            out.append((teletext.parse_page_no(no), title.strip() or f"Page {no}"))
        except ValueError:
            pass
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default=SITE, help="the website, https://gb3jt.co.uk")
    ap.add_argument("--station", default="", help="the repeater, for the index (from the site)")
    ap.add_argument("--map", action="append", default=[],
                    help='"500 1805 Technical": teletext page, WordPress page id, title (repeat)')
    ap.add_argument("--index", action="store_true", help="also write page 100, the index")
    ap.add_argument("--extra", action="append", default=[],
                    help='"800 Weather" : another page on air, for the index (repeat)')
    ap.add_argument("--index-green", default="", help='"610 Lynx family": the index\'s green key')
    ap.add_argument("--index-yellow", default="", help='"800 Weather": the index\'s yellow key')
    ap.add_argument("--from-dir", help="saved wp_<id>.json files instead of the site")
    ap.add_argument("--out", help="also write the TTI files here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "..", "config", "ttx_website.json"),
                    help="what was fetched and sent last")
    a = ap.parse_args()
    global HOST, STATION
    a.site = a.site.rstrip("/")
    if "://" not in a.site:
        a.site = "https://" + a.site
    HOST = re.sub(r"^www\.", "", urllib.parse.urlparse(a.site).netloc) or HOST
    STATION = (a.station or HOST.split(".")[0]).upper()
    if a.map:
        st_cache = {}
        try:
            with open(a.state) as f:
                st_cache = json.load(f).get("addresses", {})
        except (OSError, ValueError):
            pass
        pages, problems, wanted = {}, [], map_lines(a.map)
        used = {n for n, _, _ in wanted if n} | {e for e, _ in extras(a.extra)}
        for no, ref, title in wanted:
            try:
                wp_id, wp_title = resolve(a.site, ref, st_cache)
            except Exception as e:
                problems.append(f"{ref} ({e})")
                continue
            if no is None:
                no = 0x400
                while no in used or no in (0x100, 0x200, 0x300):
                    no += 0x100
                if no > 0x800:
                    problems.append(f"{ref} (no page number free)")
                    continue
            used.add(no)
            pages[no] = (wp_id, title or wp_title or f"Page {no:03X}")
    else:
        pages, problems, st_cache = PAGES, [], {}
    try:
        with open(a.state) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("pages", {})        # wp id -> {"modified", "made": {name: text}}
    st.setdefault("sent", {})         # Lynx-Tx -> {name: text}
    st["addresses"] = st_cache        # page address -> (id, title)
    try:
        dates = modified_dates(a.site, a.from_dir)
    except Exception as e:
        raise SystemExit(f"website not reached: {e}")
    made, numbers, fetched, skipped = {}, [], 0, list(problems)
    for no, (wp_id, title) in sorted(pages.items()):
        key = str(wp_id)
        old = st["pages"].get(key)
        if wp_id not in dates:
            skipped.append(f"{no:03X} (no website page {wp_id})")
            continue
        if old and old.get("modified") == dates[wp_id] and old.get("no") == no \
                and old.get("title") == title and old.get("format") == FORMAT:
            built = {int(k, 16): v for k, v in old["built"].items()}
        else:
            try:
                page_html = fetch(a.site, wp_id, a.from_dir)
            except Exception as e:                  # one bad page, not all
                skipped.append(f"{no:03X} ({e})")
                continue
            fetched += 1
            if page_html is None:
                skipped.append(f"{no:03X} (needs a log-in)")
                st["pages"].pop(key, None)
                continue
            built = build(no, title, page_html)
            st["pages"][key] = {"modified": dates[wp_id], "no": no, "title": title, "format": FORMAT,
                                "built": {f"{k:03X}": v for k, v in built.items()}}
        for pno, subs in built.items():
            numbers.append(pno)
        made.update({pno: (subs, f"{title} ({HOST} page {wp_id})") for pno, subs in built.items()})
    numbers.sort()
    files = {f"P{pno:03X}": write_page(pno, subs, numbers, de) for pno, (subs, de) in made.items()}
    if a.index:
        keys = [(e[0][0], key_label(e[0][1])) if e else None
                for e in (extras([a.index_green]), extras([a.index_yellow]))]
        files["P100"] = index_page([(no, t) for no, (w, t) in sorted(pages.items())
                                    if no in made] + extras(a.extra), *keys)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        for name, text in files.items():
            with open(os.path.join(a.out, name + ".tti"), "w", encoding="latin-1", newline="") as f:
                f.write(text)
    sent = deleted = failed = 0
    for base in a.post:
        had = st["sent"].setdefault(base, {})
        for name, text in files.items():
            if had.get(name) == text:
                continue
            try:
                send(base, name, text)
                had[name] = text
                sent += 1
            except Exception as e:
                print(f"{base}: {name} not sent: {e}", file=sys.stderr)
                failed += 1
        for name in [n for n in had if n not in files]:     # pages no longer made
            try:
                send(base, name, None)
                deleted += 1
            except Exception as e:
                if "404" not in str(e):
                    print(f"{base}: {name} not removed: {e}", file=sys.stderr)
                    failed += 1
                    continue
            had.pop(name, None)
    if True:                                       # always keep what was fetched
        os.makedirs(os.path.dirname(os.path.abspath(a.state)), exist_ok=True)
        tmp = a.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, a.state)
    msg = f"{len(files)} pages ({' '.join(sorted(files))[:60]})"
    if a.post:
        msg += f", {sent} sent, {deleted} removed" if (sent or deleted) else ", no change"
    if fetched:
        msg += f", {fetched} fetched"
    if skipped:
        msg += "; left out: " + ", ".join(skipped)
    print(msg)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
