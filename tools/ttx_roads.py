#!/usr/bin/env python3
"""LynxFax road closures from National Highways (England's motorways and
major A roads, the Dartford Crossing and both Severn bridges included).

One page (830 by default, --page): the closures and lane closures in the
area now and in the next day (--hours), within --radius km of a centre
(--centre LAT LON or --locator), or only on chosen roads (--roads "M20 M2
A2 A20"). Full closures (carriageways, slip and link roads, tunnels) first,
in red; lane closures after, unless --closures-only. Two rows an entry:
road, direction and when; then what, in National Highways' own words.

    python3 ttx_roads.py --locator JO01HC --radius 50 --area "Kent" --post http://127.0.0.1:8080
    python3 ttx_roads.py --centre 51.180 1.150 --out preview/     # just write the page
    python3 ttx_roads.py --save saved/ ...                         # keep NH's answer
    python3 ttx_roads.py --from-file saved/page1.xml saved/page2.xml --out preview/

The feed: Road and Lane Closures v2.0, DATEX II 3.4 as XML, the whole of
England in pages of about 10 MB (the x-next header gives the next page;
18 MB in all on 16 Dec 2026, 0.8 MB gzipped, so it is asked for gzipped).
It cannot be asked for one area and is not sent compressed, so it is
downloaded only every --fetch-min minutes (240): the area's records are kept
in the state file, and the runs in between (every 15 minutes) rebuild the
page from them, so "Now" and "Tonight" stay true. About 108 MB a day.
A failed download is tried again after half an hour, not every run.
Ten calls a minute at most per key, so seven seconds between pages. The key
(free, developer.data.nationalhighways.co.uk, Road and Lane Closures v2.0)
goes in config/nh_key or NH_KEY; never in the repo.

The licence (National Highways' Transport Data Feeds, from OGL 2.0) asks
for "Powered by National Highways' Transport Data Feeds" with the data:
every page carries it. Closures change as plans do: the page says to check
before travelling.

The repeater site is never named on air.
"""
import argparse
import datetime
import gzip
import io
import json
import math
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

try:
    from zoneinfo import ZoneInfo
except ImportError:                     # pragma: no cover
    ZoneInfo = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402
import lynxfax_net  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39
CYCLE_S = 15                            # seconds a subpage shows
FIRST, LAST = 5, 19                     # the rows the entries may use
API = "https://api.data.nationalhighways.co.uk/roads/v2.0/closures"
PAGE_GAP_S = 7                          # ten calls a minute at most
AGENT = "LynxFax/1.0 (G8YTZ)"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "..", "config")
NEVER_ON_AIR = ("paddlesworth",)        # the site owners' wish (Dec 2026)

DIRS = {"northbound": "N", "southbound": "S", "eastbound": "E", "westbound": "W",
        "clockwise": "CW", "anticlockwise": "ACW", "bothways": "both", "both": "both"}
ROAD_AT_START = re.compile(r"^\s*(A\d+\(M\)|M\d+|A\d+)\b", re.I)
DIR_WORD = re.compile(r"\b(north|south|east|west)\s*-?\s*bound\b|\banti[\s-]?clockwise\b|\bclockwise\b"
                      r"|\b(north|south|east|west)\s*-?\s*bound and (north|south|east|west)\s*-?\s*bound\b",
                      re.I)
MARKER_POSTS = re.compile(r"\(\s*(MP\s*)?[\d/A-Za-z.]+\s*(to|-)\s*[\d/A-Za-z. ]+\)", re.I)
HARD_SHOULDER_ONLY = re.compile(r"hard\s*shoulder", re.I)


# -- reading the feed -----------------------------------------------------------

def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(e, path):
    """The text at a path of local names below e, or None."""
    for name in path.split("/"):
        e = next((c for c in e if local(c.tag) == name), None)
        if e is None:
            return None
    return (e.text or "").strip() or None


def stamp(v):
    if not v:
        return None
    try:
        return datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def records_from(stream):
    """Every situation record in one page of the feed, as plain dicts."""
    out = []
    for _, e in ET.iterparse(stream, events=("end",)):
        if local(e.tag) != "situation":
            continue
        sid = child_text(e, "idG")
        for rec in (x for x in e if local(x.tag) == "situationRecord"):
            for r in rec:                            # the one record type inside
                roads, dirs, points, places = [], [], [], []
                for x in r.iter():
                    n = local(x.tag)
                    if n == "roadName" and x.text:
                        roads.append(x.text.strip())
                    elif n == "directionOnLinearSection" and x.text:
                        dirs.append(x.text.strip())
                    elif n == "posList" and x.text:
                        v = x.text.split()
                        try:
                            points += [(float(v[i]), float(v[i + 1])) for i in range(0, len(v) - 1, 2)]
                        except ValueError:
                            pass
                    elif n == "locationDescription" and x.text:
                        places.append(x.text.strip())
                out.append({
                    "situation": sid, "id": child_text(r, "idG"),
                    "status": child_text(r, "validity/validityStatus"),
                    "start": child_text(r, "validity/validityTimeSpecification/overallStartTime"),
                    "end": child_text(r, "validity/validityTimeSpecification/overallEndTime"),
                    "type": child_text(r, "roadOrCarriagewayOrLaneManagementType/value"),
                    "source": child_text(r, "source/sourceIdentification"),
                    "cause": child_text(r, "cause/causeType"),
                    "comment": child_text(r, "generalPublicComment/comment") or "",
                    "roads": roads, "dirs": dirs, "places": places, "unplanned": False,
                    "points": points[::4] + points[-1:],   # every fourth point is plenty
                })
        e.clear()
    return out


class Unreadable(Exception):
    pass


def fetch(key, save_dir=None, kbps=None, kind="planned"):
    """Every record of one closure type (planned: roadworks, the 18 MB list;
    unplanned: closures set on the signs now, a few kB), following the pages.
    A plain request brings the planned only (16 Dec 2026), so both are asked
    for by name."""
    if not key:
        raise SystemExit("no National Highways key: put it in config/nh_key")
    url, n, records = f"{API}?closureType={kind}", 0, []
    while url and n < 20:
        n += 1
        if n > 1:
            time.sleep(PAGE_GAP_S)
        req = urllib.request.Request(url, headers={"Ocp-Apim-Subscription-Key": key,
                                                   "Accept-Encoding": "gzip", "User-Agent": AGENT})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                body = lynxfax_net.read(r, kbps)   # never a burst on the repeater's line
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    body = gzip.decompress(body)
                nxt = r.headers.get("x-next")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SystemExit(f"National Highways refused the key (HTTP {e.code}): check it, "
                                 "and that it is subscribed to Road and Lane Closures v2.0")
            if e.code == 429:
                raise SystemExit("National Highways: too many calls (HTTP 429); try less often")
            raise SystemExit(f"National Highways: HTTP {e.code}")
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                raise SystemExit("National Highways' certificate is not trusted here: this "
                                 "machine's list is too old (sudo apt install --only-upgrade ca-certificates)")
            raise SystemExit(f"National Highways: {e.reason}")
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)
            with open(os.path.join(save_dir, f"{kind}{n}.xml"), "wb") as f:
                f.write(body)
        try:
            records += records_from(io.BytesIO(body))
        except ET.ParseError as e:
            raise Unreadable(f"page {n} is not DATEX II XML: {e}")
        url = nxt if nxt and nxt.startswith("https://api.data.nationalhighways.co.uk/") else None
    return records


# -- choosing and wording -------------------------------------------------------

def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(h))


def road_of(r):
    m = ROAD_AT_START.match(r["comment"])
    if m:
        return m.group(1).upper()
    return (r["roads"] or ["?"])[0].upper()


def direction_of(r):
    """The first direction the description names (a closure of the M25
    anticlockwise and the M26 eastbound is the M25's), else the feed's."""
    c = r["comment"].lower()
    if re.search(r"(north|south|east|west)\s*-?\s*bound and (north|south|east|west)\s*-?\s*bound"
                 r"|both directions|both ways", c):
        return "both"
    m = DIR_WORD.search(c)
    if m:
        w = re.sub(r"[\s-]", "", m.group(0))
        return "ACW" if w.startswith("anti") else "CW" if w == "clockwise" else DIRS.get(w, "")
    d = (r["dirs"] or [""])[0].lower()
    return DIRS.get(d, "")


def wording(r, road):
    """National Highways' description, less what the first row already says."""
    t = r["comment"]
    t = re.sub(r"^\s*" + re.escape(road) + r"\b[\s,]*", "", t, flags=re.I)
    t = DIR_WORD.sub("", t, count=1)
    t = MARKER_POSTS.sub("", t)
    t = re.sub(r"\bJunction\b|\bJct\.?", "J", t, flags=re.I)
    t = re.sub(r"\bJ\s+(\d)", r"J\1", t)
    t = re.sub(r"\s*,\s*$|^\s*[,:-]\s*", "", t)
    t = re.sub(r"\s+", " ", t).strip(" ,")
    for word in NEVER_ON_AIR:
        t = re.sub(word, "Folkestone area", t, flags=re.I)
    return (t[:1].upper() + t[1:]) if t else "Closure"


FULL_TYPES = ("carriagewayClosures", "roadClosed", "closedPermanentlyForTheWinter")


def is_full(r):
    return (r["type"] or "") in FULL_TYPES


def unplanned_wording(r, road):
    """Closures set on the signs carry no words of their own (the comment is
    just "laneClosures"): the place, less the road and direction."""
    place = (r["places"] or [""])[0]
    t = re.sub(r"^\s*" + re.escape(road) + r"\b\s*", "", place, flags=re.I)
    t = DIR_WORD.sub("", t, count=1)
    t = re.sub(r"\bJunction\b|\bJct\.?", "J", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" ,")
    for word in NEVER_ON_AIR:
        t = re.sub(word, "Folkestone area", t, flags=re.I)
    what = ("Road closed" if is_full(r) else "Lanes closed") + " on the signs"
    return f"{what}: {t[:1].lower() + t[1:]}" if t else what


def in_area(r, centre, radius, roads):
    want = {x.upper() for x in roads}
    if want and road_of(r) not in want and not want & {x.upper() for x in r["roads"]}:
        return False
    if centre and (not r["points"] or min(km(centre, p) for p in r["points"]) > radius):
        return False
    return True


def chosen(records, centre, radius, roads, now, hours, closures_only):
    """The entries for the page, in order: on now first, then by start."""
    until = now + datetime.timedelta(hours=hours)
    seen, out = {}, []
    for r in records:
        if (r["status"] or "").lower() not in ("active", "planned"):
            continue                              # suspended: not happening
        start, end = stamp(r["start"]), stamp(r["end"])
        unplanned = bool(r.get("unplanned"))
        if unplanned:
            start, end = min(start or now, now), None    # their end rolls on 15 minutes at a time
        if not start or (end and end <= now) or start > until:
            continue
        full = is_full(r)
        if closures_only and not full:
            continue
        if not full and HARD_SHOULDER_ONLY.search(r["comment"]) and not re.search(r"\blane", r["comment"], re.I):
            continue                              # a hard shoulder alone: no news to a driver
        if not in_area(r, centre, radius, roads):
            continue
        road = road_of(r)
        e = {"road": road, "dir": direction_of(r), "full": full, "unplanned": unplanned,
             "what": unplanned_wording(r, road) if unplanned else wording(r, road),
             "start": start, "end": end, "now": start <= now, "id": r["id"]}
        k = (road, e["dir"], e["what"].lower())
        if k in seen:                             # the same work, booked twice or planned and active
            was = seen[k]
            was["now"] = was["now"] or e["now"]
            was["start"] = min(was["start"], start)
            if end and was["end"]:
                was["end"] = max(was["end"], end)
            was["full"] = was["full"] or full
            continue
        seen[k] = e
        out.append(e)
    out.sort(key=lambda e: (not e["unplanned"], not e["now"], not e["full"], e["start"], e["road"]))
    return out


def when(e, tz, now):
    """When, in 18 characters at most: Now-0530, Tonight 2200-0530, Thu 2000-0600,
    until 23 Dec."""
    s = e["start"].astimezone(tz) if tz else e["start"]
    t = e["end"].astimezone(tz) if (tz and e["end"]) else e["end"]
    n = now.astimezone(tz) if tz else now
    long_run = t is not None and t - s > datetime.timedelta(days=2)
    if e.get("unplanned"):
        return "Now, unplanned"
    if e["now"]:
        if t is None:
            return "Now"
        if long_run or t.date() > (n + datetime.timedelta(days=1)).date():
            return "Now, until " + t.strftime("%-d %b")
        return "Now until " + t.strftime("%H%M")
    if long_run:
        return s.strftime("%a %H%M") + ", to " + t.strftime("%-d %b")
    day = ("Tonight" if s.date() == n.date() and s.hour >= 18 else
           "Today" if s.date() == n.date() else s.strftime("%a"))
    return f"{day} {s.strftime('%H%M')}" + (f"-{t.strftime('%H%M')}" if t else "")


def wrap(text, width, lines):
    words, out, line = text.split(), [], ""
    for w in words:
        if len(line) + len(w) + (1 if line else 0) <= width:
            line = (line + " " + w) if line else w
        else:
            out.append(line)
            line = w[:width]
            if len(out) == lines:
                break
    if line and len(out) < lines:
        out.append(line)
    if len(out) == lines and len(" ".join(out)) < len(" ".join(words)):
        out[-1] = out[-1][:width - 3].rstrip() + "..."
    return out


def entry_rows(e, tz, now):
    head = (YELLOW + f"{e['road'][:6]:<6}" + WHITE + f"{e['dir'][:4]:<4}"
            + (RED + "CLOSED " if e["full"] else CYAN + "Lanes  ")
            + GREEN + when(e, tz, now)[:18])
    body = [WHITE + " " + line for line in wrap(e["what"], 37, 2)]
    return [head] + body


# -- the page -------------------------------------------------------------------

def banner(sub, updated):
    top = BLUE + NEWBG + YELLOW + DOUBLE + " ROAD CLOSURES"
    right = f"Updated {updated} " if updated else ""
    room = 37 - len(right)
    line3 = (" " + sub)[:room]
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + f"{line3:<{room}}" + right, 4: RULE}


def footer(rows, fast):
    rows[21] = CYAN + " Plans change: check before you travel."
    rows[22] = WHITE + " Powered by National Highways'"
    rows[23] = WHITE + " Transport Data Feeds"
    rows[24] = fast
    return rows


def tti(no, subs, links, description):
    lines = [f"DE,{description}", f"CT,{CYCLE_S},T"]
    many = len(subs) > 1
    for j, rows in enumerate(subs, 1):
        lines += [f"PN,{no:03X}{j if many else 0:02X}", f"SC,{j if many else 0:04X}", "PS,8000"]
        for r in sorted(rows):
            codes = teletext.from_text(rows[r])[:40]
            lines.append(f"OL,{r}," + "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c)
                                              for c in codes))
        lines.append("FL," + ",".join(f"{p:03X}" for p in links))
    return "\r\n".join(lines) + "\r\n"


def build(entries, area, page, tz, updated, fast, links, hours, now, unavailable=False):
    where = area or "the area"
    subs = []
    if unavailable:
        rows = banner(where, "")
        rows[7] = WHITE + " Road information is not available"
        rows[8] = WHITE + " at the moment. For the latest, see"
        rows[9] = WHITE + " nationalhighways.co.uk"
        subs.append(footer(rows, fast))
        return tti(page, subs, links, f"Index: Roads: {where}")
    blocks = [entry_rows(e, tz, now) for e in entries]
    pages, cur, row = [], [], FIRST
    for b in blocks:
        if row + len(b) > LAST + 1 and cur:
            pages.append(cur)
            cur, row = [], FIRST
        cur.append(b)
        row += len(b)
    if cur:
        pages.append(cur)
    if not pages:
        rows = banner(where, updated)
        rows[7] = GREEN + " No closures on National Highways"
        rows[8] = GREEN + f" roads in {where[:24]} now or in"
        rows[9] = GREEN + f" the next {hours} hours."
        rows[11] = WHITE + " Local roads are not included."
        subs.append(footer(rows, fast))
    for k, chunk in enumerate(pages):
        rows = banner(where + (f"  {k + 1}/{len(pages)}" if len(pages) > 1 else ""), updated)
        r = FIRST
        for b in chunk:
            for line in b:
                rows[r] = line
                r += 1
        subs.append(footer(rows, fast))
    return tti(page, subs, links, f"Index: Roads: {where}")


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


# -- running --------------------------------------------------------------------

def send(base, name, text):
    req = urllib.request.Request(f"{base.rstrip('/')}/api/teletext/page/{name}",
                                 data=None if text is None else text.encode("latin-1"),
                                 method="DELETE" if text is None else "POST",
                                 headers={"Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def neighbours(bases, page):
    """(previous, next) page on air either side of this one, going round."""
    for base in bases:
        try:
            req = urllib.request.Request(f"{base.rstrip('/')}/api/teletext",
                                         headers={"User-Agent": AGENT})
            with urllib.request.urlopen(req, timeout=10) as r:
                pages = json.loads(r.read().decode("utf-8")).get("pages") or []
        except Exception:
            continue
        nos = sorted({int(x["page"], 16) for x in pages
                      if re.match(r"^[1-8][0-9A-F]{2}$", str(x.get("page", "")))} - {page})
        if not nos:
            return None
        before = [n for n in nos if n < page]
        after = [n for n in nos if n > page]
        return (before[-1] if before else nos[-1]), (after[0] if after else nos[0])
    return None


def locator_point(loc):
    loc = re.sub(r"[^A-Za-z0-9]", "", loc or "").upper()
    if not re.match(r"^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$", loc):
        raise ValueError(f"'{loc}' is not a locator (JO01, JO01HB)")
    lon = (ord(loc[0]) - 65) * 20 - 180 + int(loc[2]) * 2
    lat = (ord(loc[1]) - 65) * 10 - 90 + int(loc[3])
    w, h = 2.0, 1.0
    if len(loc) >= 6:
        w, h = w / 24, h / 24
        lon += (ord(loc[4]) - 65) * w
        lat += (ord(loc[5]) - 65) * h
    if len(loc) == 8:
        w, h = w / 10, h / 10
        lon += int(loc[6]) * w
        lat += int(loc[7]) * h
    return round(lat + h / 2, 4), round(lon + w / 2, 4)


def parse_roads(spec):
    roads = [x.upper() for x in re.split(r"[\s,]+", spec or "") if x]
    for x in roads:
        if not re.match(r"^(M\d{1,3}|A\d{1,4}(\(M\))?)$", x):
            raise ValueError(f"'{x}' is not a road number (M20, A2, A1(M))")
    return roads


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--page", default="830", help="the page (100 to 8FF)")
    ap.add_argument("--area", default="", help="the area's name on the page (Kent)")
    ap.add_argument("--centre", nargs=2, type=float, metavar=("LAT", "LON"))
    ap.add_argument("--locator", default="", help="or the repeater's locator, as the middle")
    ap.add_argument("--radius", type=float, default=50, help="km from the middle")
    ap.add_argument("--roads", default="", help="only these roads: \"M20 M2 A2 A20\"")
    ap.add_argument("--hours", type=int, default=24, help="how far ahead to look")
    ap.add_argument("--closures-only", action="store_true", help="leave out lane closures")
    ap.add_argument("--tz", default="Europe/London")
    ap.add_argument("--key-file", default=os.path.join(CONFIG, "nh_key"))
    ap.add_argument("--fetch-min", type=int, default=240,
                    help="download the feed at most this often (it is 18 MB); rebuild from the kept area in between")
    ap.add_argument("--rate", type=float, default=None,
                    help="download at no more than this many kB/s (0: no limit; default LYNXFAX_KBPS or 250)")
    ap.add_argument("--stale-min", type=int, default=600,
                    help="minutes without fresh data before the page says it has none")
    ap.add_argument("--from-file", nargs="+", help="planned pages saved by --save")
    ap.add_argument("--from-unplanned", help="an unplanned page saved by --save")
    ap.add_argument("--no-unplanned", action="store_true", help="leave out the closures set on the signs")
    ap.add_argument("--save", help="also keep the feed's pages in this folder")
    ap.add_argument("--out", help="also write the TTI file here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(CONFIG, "ttx_roads.json"))
    a = ap.parse_args()

    if not re.match(r"^[1-8][0-9A-Fa-f]{2}$", a.page):
        raise SystemExit("the page is 100 to 8FF")
    page = int(a.page, 16)
    try:
        roads = parse_roads(a.roads)
    except ValueError as e:
        raise SystemExit(str(e))
    centre = tuple(a.centre) if a.centre else (locator_point(a.locator) if a.locator else None)
    if not roads and not centre:
        raise SystemExit("give the area: --centre LAT LON or --locator, and/or --roads")
    tz = ZoneInfo(a.tz) if ZoneInfo and a.tz else None
    try:
        with open(a.state) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("sent", {})

    problem, records, kept, total = "", None, False, None
    key = os.environ.get("NH_KEY", "").strip()
    if not key and os.path.exists(a.key_file):
        key = open(a.key_file).read().strip()
    area_key = [centre, a.radius, roads]
    area_key = json.loads(json.dumps(area_key))     # as it reads back from the state file
    try:
        if a.from_file:
            records = []
            for path in a.from_file:
                with open(path, "rb") as f:
                    records += records_from(f)
        elif (st.get("area") == area_key and isinstance(st.get("records"), list)
              and (time.time() - float(st.get("fetched") or 0) < a.fetch_min * 60
                   or time.time() - float(st.get("tried") or 0) < 30 * 60)):
            records, kept = st["records"], True     # rebuilt from the area kept last time
        else:
            st["tried"] = time.time()             # a failure waits half an hour, not a run
            every = fetch(key, a.save, a.rate, "planned")
            records = [r for r in every if in_area(r, centre, a.radius, roads)]
            total = len(every)
            st.update(fetched=time.time(), area=area_key, records=records, total=total)
            time.sleep(PAGE_GAP_S)                # before the unplanned call: ten a minute at most
    except SystemExit as e:
        problem = str(e)
    except Exception as e:
        problem = f"National Highways: {e}"

    if (records is None and isinstance(st.get("records"), list) and st.get("area") == area_key
            and time.time() - float(st.get("fetched") or 0) < a.stale_min * 60):
        records, kept = st["records"], True         # the feed failed: the last good one, as it stands

    # Unplanned closures, the ones set on the signs now (an accident, a
    # breakdown, debris): every run, a few kB (16 Dec 2026: 6 in England, 48 kB).
    unplanned, u_problem = [], ""
    try:
        if a.from_unplanned:
            with open(a.from_unplanned, "rb") as f:
                got = records_from(f)
        elif a.from_file or a.no_unplanned:
            got = None
        else:
            got = fetch(key, a.save, a.rate, "unplanned")
        if got is not None:
            for r in got:
                r["unplanned"] = True
            unplanned = [r for r in got if in_area(r, centre, a.radius, roads)]
            if not a.from_unplanned:
                st.update(unplanned=unplanned, unplanned_at=time.time())
    except (SystemExit, Exception) as e:
        u_problem = f"unplanned: {e}"
        if time.time() - float(st.get("unplanned_at") or 0) < 30 * 60:
            unplanned = st.get("unplanned") or []   # signs change: nothing older than half an hour
    if records is not None:
        records = records + unplanned

    now = now_utc()
    near = neighbours(a.post, page) or (0x100, 0x100)
    fast = teletext.fastext("Logbook", "Previous", "Next", "Index")
    links = [0x200, near[0], near[1], 0x100, 0x100, 0x8FF]

    if records is not None:
        entries = chosen(records, centre, a.radius, roads, now, a.hours, a.closures_only)
        got = datetime.datetime.fromtimestamp(st["fetched"], datetime.timezone.utc) \
            if (kept and st.get("fetched")) else now
        updated = (got.astimezone(tz) if tz else got).strftime("%H%M")
        text = build(entries, a.area, page, tz, updated, fast, links, a.hours, now)
        full = sum(1 for e in entries if e["full"])
        signs = sum(1 for e in entries if e["unplanned"])
        summary = (f"{problem}; " if problem else "") + (f"{u_problem}; " if u_problem else "") + (
            f"{signs} unplanned now, " if signs else "") + (f"{full} closure{'s' if full != 1 else ''} and {len(entries) - full} lane "
                   f"closure{'s' if len(entries) - full != 1 else ''} in the area"
                   + (f", from the feed kept {int((time.time() - st['fetched']) // 60)} min ago" if kept
                      else f", of {total or len(records)} National Highways records"))
    else:
        text = build([], a.area, page, tz, "", fast, links, a.hours, now, unavailable=True)
        summary = f"{problem}; page shows no information"

    name = f"RD{page:03X}"
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, name + ".tti"), "w", encoding="latin-1", newline="") as f:
            f.write(text)
    sent = failed = 0
    for base in a.post:
        had = st["sent"].setdefault(base, {})
        for old in [n for n in had if n != name]:   # the page moved
            try:
                send(base, old, None)
            except Exception:
                pass
            had.pop(old, None)
        if had.get(name) == text:
            continue
        try:
            send(base, name, text)
            had[name] = text
            sent += 1
        except Exception as e:
            print(f"{base}: {name} not sent: {e}", file=sys.stderr)
            failed += 1
    if not a.from_file:
        os.makedirs(os.path.dirname(os.path.abspath(a.state)), exist_ok=True)
        tmp = a.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, a.state)
    if a.post:
        summary += ", sent" if sent else ", no change"
    print(f"Page {page:03X}: {summary}")
    sys.exit(1 if failed or problem or u_problem else 0)


if __name__ == "__main__":
    main()
