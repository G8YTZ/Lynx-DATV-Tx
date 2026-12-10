#!/usr/bin/env python3
"""LynxFax pages from the GB3OO website.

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
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

SITE = "https://gb3oo.co.uk"

# Teletext page -> (WordPress page id, title on the banner, most pages).
PAGES = {
    0x110: (6, "ABOUT GB3OO", 2),
    0x400: (2066, "WATCH ON LINE", 2),
    0x500: (1805, "TECHNICAL", 8),
    0x600: (8996, "LYNX APPS", 4),
    0x700: (5324, "PANELS FOR SALE", 2),
}

NEVER = ("folkestone", "paddlesworth")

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
    first = "- " if kind == "l" else ""
    rows = []
    # The lead-in in green, then the rest in white, wrapped as one.
    full = (lead + " " + t).strip() if lead else t
    for i, l in enumerate(wrap(first + full, WIDTH)):
        if i == 0 and lead:
            if len(lead) < len(l):
                rows.append((GREEN + " " + l[:len(lead)] + WHITE + l[len(lead) + 1:], 1))
            else:
                rows.append((GREEN + " " + l, 1))
        elif i and lead and len(lead) > WIDTH and wrap(first + full)[0] in lead:
            rows.append((GREEN + " " + l, 1))
        else:
            rows.append((WHITE + " " + ("  " + l if kind == "l" and i else l), 1))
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
    for kind, t in blocks:
        ls = lines_for(kind, t)
        need = sum(n for _, n in ls) + (1 if kind in ("h", "s") else 0)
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
        r += 1
    if rows:
        pages.append(rows)
    return pages


def banner(title, sub):
    top = BLUE + NEWBG + YELLOW + DOUBLE + " " + title[:30]
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + " " + sub[:36], 4: RULE}


FASTEXT = RED + "Logbook   " + GREEN + "Watch    " + YELLOW + "Next      " + CYAN + "Index"


def build(no, wp_id, title, most, page_html):
    """One website page to {teletext page: [subpage rows]} (at most `most`
    teletext pages; anything past them is left for the website)."""
    p = Blocks()
    p.feed(page_html)
    p.close()
    secs = sections(clean(p.out))
    # Merge small sections so a run of pages is not mostly one-liners.
    merged = []
    for h, b in secs:
        if merged and (len(b) < 3 or len(merged[-1][1]) < 3) and \
                len(merged[-1][1]) + len(b) < 12:
            merged[-1] = (merged[-1][0], merged[-1][1] + ([("s", h)] if h else []) + b)
        else:
            merged.append((h, b))
    out = {}
    numbers = [no + i for i in range(most)]
    for i, (h, b) in enumerate(merged[:most]):
        pno = numbers[i]
        scr = screens(b)[:6]
        subs = []
        for j, rows in enumerate(scr, 1):
            page = banner(title, (h or "").replace("\x00", "").replace("\x01", "") or "From gb3oo.co.uk")
            page.update(rows)
            more = f"{j}/{len(scr)}" if len(scr) > 1 else ""
            nxt = numbers[i + 1] if i + 1 < min(most, len(merged)) else no
            page[22] = RULE
            page[23] = WHITE + " More at gb3oo.co.uk" + " " * (14 - len(more)) + YELLOW + more
            page[24] = FASTEXT
            subs.append((page, [0x200, 0x300, nxt, 0x100, 0x100, 0x8FF]))
        out[pno] = subs
    return out


def write_page(path, no, subs, description):
    """Several subpages in one TTI file, each starting at its own PN."""
    lines = [f"DE,{description}", f"CT,{CYCLE_S},T"]
    for j, (rows, links) in enumerate(subs, 1):
        lines += [f"PN,{no:03X}{j if len(subs) > 1 else 0:02X}",
                  f"SC,{j if len(subs) > 1 else 0:04X}", "PS,8000"]
        for r in sorted(rows):
            codes = teletext.from_text(rows[r])[:40]
            text = "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c) for c in codes)
            lines.append(f"OL,{r},{text}")
        lines.append("FL," + ",".join(f"{p:03X}" for p in links))
    return "\r\n".join(lines) + "\r\n"


def fetch(site, wp_id, from_dir=None):
    if from_dir:
        with open(os.path.join(from_dir, f"wp_{wp_id}.json"), encoding="utf-8") as f:
            return json.load(f)["content"]["rendered"]
    url = f"{site}/wp-json/wp/v2/pages/{wp_id}?_fields=id,content"
    req = urllib.request.Request(url, headers={"User-Agent": "LynxFax/1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))["content"]["rendered"]


def post(base, name, text):
    name = name.rsplit(".", 1)[0]               # the API takes P500, not P500.tti
    req = urllib.request.Request(f"{base.rstrip('/')}/api/teletext/page/{name}",
                                 data=text.encode("latin-1"), method="POST",
                                 headers={"Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default=SITE)
    ap.add_argument("--from-dir", help="saved wp_<id>.json files instead of the site")
    ap.add_argument("--out", help="also write the TTI files here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    ".ttx_website.json"),
                    help="what was sent last, so unchanged pages are not sent again")
    a = ap.parse_args()
    try:
        with open(a.state) as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = {}
    made = {}
    for no, (wp_id, title, most) in sorted(PAGES.items()):
        try:
            built = build(no, wp_id, title, most, fetch(a.site, wp_id, a.from_dir))
        except Exception as e:                      # one bad page, not all
            print(f"page {no:03X} (website {wp_id}): {e}", file=sys.stderr)
            continue
        for pno, subs in built.items():
            made[f"P{pno:03X}.tti"] = write_page(None, pno, subs, f"gb3oo.co.uk page {wp_id}")
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        for name, text in made.items():
            with open(os.path.join(a.out, name), "w", encoding="latin-1", newline="") as f:
                f.write(text)
    for base in a.post:
        for name, text in made.items():
            if last.get(base, {}).get(name) == text:
                continue
            try:
                post(base, name, text)
                last.setdefault(base, {})[name] = text
                print(f"{base}: sent {name}")
            except Exception as e:
                print(f"{base}: {name} not sent: {e}", file=sys.stderr)
    if a.post:
        with open(a.state, "w") as f:
            json.dump(last, f)
    print(f"{len(made)} pages: " + " ".join(n[1:4] for n in sorted(made)))


if __name__ == "__main__":
    main()
