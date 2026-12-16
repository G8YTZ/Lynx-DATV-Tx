#!/usr/bin/env python3
"""LynxFax pages from sections of a wiki page (MediaWiki).

Each Lynx-Tx owner points this at their own wiki page, on the BATC wiki or
any other MediaWiki wiki, and chooses which sections go on air: each chosen
section becomes one teletext page, its sub-sections starting new screens
(rotating subpages 1/3, 2/3...). Reads the page through the wiki's own API
(the text without the wiki's menus, so a new skin does not break it), asks
only for the page's revision number each time, and rebuilds only when the
page has been edited. Tables become lists; diagrams in <pre> are left out,
as teletext cannot draw them.

    python3 ttx_wiki.py --page https://wiki.batc.org.uk/Lynx_RPi5_Dual_RX --list
    python3 ttx_wiki.py --page https://wiki.batc.org.uk/Lynx_RPi5_Dual_RX \\
        --map "610 How it all fits together" --map "611 Watch it now" --out preview/
    python3 ttx_wiki.py --page ... --map ... --post http://127.0.0.1:8080

A map line is a teletext page number and a section heading as it is on the
wiki (any case): "612 Lynx-Tx". The heading may be followed by " = " and a
shorter title for the banner: "613 Lynx for Apple TV, iPhone and iPad = Apple TV".
"""
import argparse
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402
import lynxfax_net  # noqa: E402
import ttx_website as web  # noqa: E402

UA = {"User-Agent": "LynxFax/1.0 (G8YTZ; Lynx-Tx teletext)"}
OWN = (0x100, 0x200, 0x300)      # index, logbook, how to watch


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return json.loads(lynxfax_net.read(r).decode("utf-8"))


def page_ref(page):
    """A wiki page's address to (wiki's origin, its likely api.php
    addresses, page title). Takes /Title, /wiki/Title and
    index.php?title=Title forms."""
    page = page.strip()
    if "://" not in page:
        page = "https://" + page
    u = urllib.parse.urlparse(page)
    if not u.netloc:
        raise ValueError("give the wiki page's address, such as https://wiki.batc.org.uk/My_Page")
    origin = f"{u.scheme}://{u.netloc}"
    q = urllib.parse.parse_qs(u.query)
    path = urllib.parse.unquote(u.path)
    apis = []
    if "title" in q:
        title = q["title"][0]
        base = path.rsplit("/", 1)[0]
        apis.append(origin + base + "/api.php")
    elif "/wiki/" in path:                      # Wikipedia style: /wiki/Title, /w/api.php
        pre, title = path.split("/wiki/", 1)
        apis.append(origin + pre + "/w/api.php")
    else:                                       # short URLs: /Title, /api.php
        title = path.lstrip("/")
    apis += [origin + "/api.php", origin + "/w/api.php"]
    title = title.replace("_", " ").strip()
    if not title:
        raise ValueError("that address has no page title in it")
    return origin, list(dict.fromkeys(apis)), title


def find_api(apis, title, known=None):
    """The api.php that answers, and the page's revision number."""
    for api in ([known] if known else []) + [a for a in apis if a != known]:
        try:
            d = _get(api + "?" + urllib.parse.urlencode({
                "action": "query", "prop": "revisions", "rvprop": "ids", "titles": title,
                "redirects": 1, "format": "json", "formatversion": 2}))
        except Exception:
            continue
        pages = (d.get("query") or {}).get("pages") or []
        if not pages:
            continue
        p = pages[0]
        if p.get("missing") or p.get("invalid"):
            raise RuntimeError(f"no page '{title}' on the wiki")
        return api, int(p["revisions"][0]["revid"])
    raise RuntimeError("the wiki's API was not found (tried " + ", ".join(apis) + ")")


def fetch_html(api, title):
    d = _get(api + "?" + urllib.parse.urlencode({
        "action": "parse", "page": title, "prop": "text", "redirects": 1,
        "disableeditsection": 1, "disabletoc": 1, "format": "json", "formatversion": 2}))
    if "error" in d:
        raise RuntimeError(d["error"].get("info", "the wiki would not give the page"))
    return d["parse"]["text"]


def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def key(heading):
    """A heading compared loosely: case, punctuation and spacing ignored."""
    return re.sub(r"[^a-z0-9]+", " ", heading.lower()).strip()


HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.S | re.I)


def split_sections(page_html):
    """[(level, heading, html)], each with everything up to the next heading
    of the same or a higher level (its own sub-sections included)."""
    marks = [(m.start(), m.end(), int(m.group(1)), _text(m.group(2)))
             for m in HEADING.finditer(page_html)]
    out = []
    for i, (s, e, lvl, h) in enumerate(marks):
        end = len(page_html)
        for s2, _, lvl2, _ in marks[i + 1:]:
            if lvl2 <= lvl:
                end = s2
                break
        # MediaWiki 1.43 wraps headings in <div class="mw-heading">: start after it
        body = page_html[e:end]
        body = re.sub(r"^\s*</div>", "", body)
        out.append((lvl, h, body))
    return out


def _cell_text_only_link(cell):
    """A cell that is nothing but one link (the GitHub, Download page column)."""
    inner = re.sub(r"^\s*<t[dh][^>]*>|</t[dh]>\s*$", "", cell.strip(), flags=re.S | re.I)
    inner = re.sub(r"</?(p|span|div)\b[^>]*>", "", inner, flags=re.I).strip()
    return bool(re.fullmatch(r"<a\b[^>]*>[^<]*</a>", inner, re.S | re.I))


def flatten_tables(body):
    """Each table row as a list item: its first cell in bold, then the rest.
    Header rows and cells that are only a link are left out."""
    def table(m):
        items = []
        for row in re.findall(r"<tr\b.*?</tr>", m.group(0), re.S | re.I):
            cells = re.findall(r"<t([dh])\b[^>]*>(.*?)</t[dh]>", row, re.S | re.I)
            if not cells or all(k.lower() == "h" for k, _ in cells):
                continue
            raw = re.findall(r"<t[dh]\b.*?</t[dh]>", row, re.S | re.I)
            parts = [_text(c) for (_, c), r in zip(cells, raw) if not _cell_text_only_link(r)]
            parts = [p for p in parts if p]
            if not parts:
                continue
            first, rest = parts[0], parts[1:]
            items.append("<li><b>" + html.escape(first) + "</b> " +
                         html.escape(". ".join(p.rstrip(".") for p in rest)) + "</li>")
        return "<ul>" + "".join(items) + "</ul>" if items else ""
    return re.sub(r"<table\b.*?</table>", table, body, flags=re.S | re.I)


def prepare(body):
    """A section's HTML ready for the website tool's reader."""
    # Diagrams, with the line that introduces one ("The signal flows like this:")
    body = re.sub(r"<p\b[^>]*>(?:(?!</p>).)*:\s*</p>\s*(?=<pre\b)", "", body, flags=re.S | re.I)
    body = re.sub(r"<pre\b.*?</pre>", "", body, flags=re.S | re.I)
    body = re.sub(r"<(sup|span)\b[^>]*class=\"[^\"]*(reference|mw-editsection)[^\"]*\"[^>]*>.*?</\1>",
                  "", body, flags=re.S | re.I)
    body = flatten_tables(body)
    # Sub-section headings start a new screen and name it, as <h2> does in a
    # LynxFax block on a website page.
    body = re.sub(r"<h[3-6]\b[^>]*>(.*?)</h[3-6]>", r"<h2>\1</h2>", body, flags=re.S | re.I)
    # A paragraph that is only a bold label ("Revolutionary features:") is a
    # small heading, so it is never left alone at the foot of a screen.
    body = re.sub(r"<p\b[^>]*>\s*<(b|strong)>([^<]{1,60}:)</\1>\s*</p>", r"<h3>\2</h3>",
                  body, flags=re.I)
    return body


def build(no, title, body):
    """One wiki section to its teletext subpages, and how many screens did
    not fit (a page has at most MAX_SUBPAGES)."""
    p = web.Blocks()
    p.feed(prepare(body))
    p.close()
    blocks = web.clean(p.out)
    parts = []
    for h, b in web.sections(blocks):
        for rows in web.screens(b):
            parts.append((web._bare(h or title), rows))
    return web._subpages(title, parts), max(0, len(parts) - web.MAX_SUBPAGES)


def map_lines(items):
    """[(page number, heading, banner title)] from "612 Lynx-Tx = Transmitter"."""
    out = []
    for it in items:
        for line in it.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^([1-8][0-9A-Fa-f]{2})\s+(.+)$", line)
            if not m:
                raise SystemExit(f"map line {line!r}: a page number and a section heading, such as 610 Watch it now")
            no = teletext.parse_page_no(m.group(1))
            if no in OWN:
                raise SystemExit(f"page {m.group(1)} is LynxFax's own (index, logbook, how to watch)")
            heading, _, short = m.group(2).partition(" = ")
            out.append((no, heading.strip(), (short or heading).strip()))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--page", required=True, help="the wiki page's address")
    ap.add_argument("--map", action="append", default=[],
                    help='"610 Watch it now": teletext page and section heading (repeat)')
    ap.add_argument("--list", action="store_true", help="list the page's sections and stop")
    ap.add_argument("--from-file", help="the page's HTML from a file, instead of the wiki (testing)")
    ap.add_argument("--out", help="also write the TTI files here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "..", "config", "ttx_wiki.json"),
                    help="what was fetched and sent last")
    a = ap.parse_args()

    try:
        origin, apis, title = page_ref(a.page)
    except ValueError as e:
        raise SystemExit(str(e))
    web.HOST = re.sub(r"^www\.", "", urllib.parse.urlparse(origin).netloc)

    try:
        with open(a.state) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("sent", {})

    if a.from_file:
        with open(a.from_file, encoding="utf-8") as f:
            page_html, api, revid = f.read(), None, os.path.getmtime(a.from_file)
    else:
        try:
            api, revid = find_api(apis, title, st.get("api") if st.get("page") == a.page else None)
        except Exception as e:
            raise SystemExit(f"wiki not reached: {e}")
        page_html = None

    if a.list:
        if page_html is None:
            page_html = fetch_html(api, title)
        for lvl, h, _ in split_sections(page_html):
            print("  " * max(0, lvl - 2) + h)
        return

    wanted = map_lines(a.map)
    if not wanted:
        raise SystemExit("choose at least one section (--map \"610 Watch it now\"); --list shows them")
    same = (st.get("page") == a.page and st.get("revid") == revid
            and st.get("map") == [list(w) for w in wanted] and st.get("built")
            and st.get("format") == web.FORMAT)
    fetched, skipped = 0, []
    if same:
        built = {int(k, 16): v for k, v in st["built"].items()}
    else:
        if page_html is None:
            page_html = fetch_html(api, title)
            fetched = 1
        secs = {}
        for lvl, h, body in split_sections(page_html):
            secs.setdefault(key(h), body)          # the first of a name wins
        chosen = {key(h) for _, h, _ in wanted}
        built = {}
        for no, heading, short in wanted:
            body = secs.get(key(heading))
            if body is None:
                skipped.append(f"{no:03X} (no section '{heading}')")
                continue
            # A sub-section chosen for a page of its own is left out of its parent's.
            for sub in chosen - {key(heading)}:
                sb = secs.get(sub)
                if sb and sb in body:
                    m = None
                    for m in HEADING.finditer(body[:body.index(sb)]):
                        pass
                    if m and key(_text(m.group(2))) == sub:
                        cut = body.rfind("<div", 0, m.start())
                        cut = cut if cut != -1 and "mw-heading" in body[cut:m.start()] else m.start()
                        body = body[:cut] + body[body.index(sb) + len(sb):]
            subs, cut_screens = build(no, short, body)
            if cut_screens:
                skipped.append(f"{no:03X} (last {cut_screens} screens: too long for one page)")
            if subs:
                built[no] = subs
        st.update(page=a.page, api=api, revid=revid, format=web.FORMAT, map=[list(w) for w in wanted],
                  built={f"{k:03X}": v for k, v in built.items()}, skipped=skipped)
    skipped = skipped or st.get("skipped", [])

    numbers = sorted(built)
    names = {no: short for no, _, short in wanted}
    files = {f"P{no:03X}": web.write_page(no, subs, numbers, f"{names.get(no, '')} ({web.HOST} wiki)")
             for no, subs in built.items()}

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
                web.send(base, name, text)
                had[name] = text
                sent += 1
            except Exception as e:
                print(f"{base}: {name} not sent: {e}", file=sys.stderr)
                failed += 1
        for name in [n for n in had if n not in files]:     # sections no longer chosen
            try:
                web.send(base, name, None)
                deleted += 1
            except Exception as e:
                if "404" not in str(e):
                    print(f"{base}: {name} not removed: {e}", file=sys.stderr)
                    failed += 1
                    continue
            had.pop(name, None)

    os.makedirs(os.path.dirname(os.path.abspath(a.state)), exist_ok=True)
    tmp = a.state + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, a.state)

    msg = f"{len(files)} pages ({' '.join(sorted(files))[:60]})"
    if a.post:
        msg += f", {sent} sent, {deleted} removed" if (sent or deleted) else ", no change"
    if fetched:
        msg += ", page fetched"
    if skipped:
        msg += "; left out: " + ", ".join(skipped)
    print(msg)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
