#!/usr/bin/env python3
"""LynxFax weather pages from the Met Office (Weather DataHub, Site-specific
Global Spot forecasts).

Page 800 (--first) is the area: today and tomorrow for every town, one line
each, as rotating subpages, with the towns' pages listed below. Then a page
for each town (801, 802...): the next 24 hours three-hourly, then the next
five days. Run every couple of hours by Lynx-Tx (the LynxFax weather card);
a page is sent only when it has changed.

    python3 ttx_weather.py --post http://127.0.0.1:8080
    python3 ttx_weather.py --out preview/                  # just write the files
    python3 ttx_weather.py --from-dir saved/ --out preview/   # saved <town>_<kind>.json
    python3 ttx_weather.py --save saved/ --town "Dover 51.126 1.313"  # keep the answers

The API key (a free Site-specific plan at datahub.metoffice.gov.uk) goes in
config/metoffice_key, or METOFFICE_KEY; never in the repo. Two calls a town
each run (daily and three-hourly): eight towns every two hours is 192 a day,
inside the free plan's 360. --most-a-day stops it short of the plan.

The Met Office's licence lets its forecasts be published and transmitted;
every page credits them.
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from zoneinfo import ZoneInfo
except ImportError:                     # pragma: no cover
    ZoneInfo = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39
CYCLE_S = 15                           # seconds a subpage shows

API = "https://data.hub.api.metoffice.gov.uk/sitespecific/v0/point/"
AGENT = "LynxFax/1.0 (G8YTZ)"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "..", "config")

# Examples for the card (name, latitude, longitude). Nothing is assumed: a
# Lynx-Tx with no towns gives one page for its own locator (11 Dec 2026, so a
# repeater elsewhere never gets Kent's weather).
EAST_KENT = """Folkestone 51.081 1.166
Dover 51.126 1.313
Deal 51.223 1.402
Ramsgate 51.335 1.420
Margate 51.389 1.386
Canterbury 51.280 1.079
Ashford 51.146 0.875
Maidstone 51.272 0.522"""
MID_KENT = """Maidstone 51.272 0.522
Rochester 51.388 0.506
Gillingham 51.389 0.549
Sittingbourne 51.340 0.733
Faversham 51.316 0.891
Ashford 51.146 0.875
Tonbridge 51.195 0.275
Tunbridge Wells 51.132 0.263"""


def locator_point(loc):
    """The middle of a Maidenhead square (4, 6 or 8 characters): (lat, lon)."""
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

# The Met Office's significant weather codes, in words that fit 13 columns.
WEATHER = {
    -1: "Trace of rain", 0: "Clear", 1: "Sunny", 2: "Partly cloudy", 3: "Partly cloudy",
    4: "Haze", 5: "Mist", 6: "Fog", 7: "Cloudy", 8: "Overcast",
    9: "Light showers", 10: "Light showers", 11: "Drizzle", 12: "Light rain",
    13: "Heavy showers", 14: "Heavy showers", 15: "Heavy rain",
    16: "Sleet showers", 17: "Sleet showers", 18: "Sleet",
    19: "Hail showers", 20: "Hail showers", 21: "Hail",
    22: "Snow showers", 23: "Snow showers", 24: "Light snow",
    25: "Heavy snow shwr", 26: "Heavy snow shwr", 27: "Heavy snow",
    28: "Thundery shwrs", 29: "Thundery shwrs", 30: "Thunder",
}
# Colour for each kind of weather, as Ceefax's maps did.
def weather_colour(code):
    if code is None:
        return WHITE
    if code in (0, 1):
        return YELLOW
    if code in (2, 3, 4, 5, 6, 7, 8):
        return WHITE
    if code in (22, 23, 24, 25, 26, 27, 16, 17, 18, 19, 20, 21):
        return CYAN
    if code in (28, 29, 30):
        return MAGENTA
    return GREEN                       # rain


def words(code):
    if code is None:
        return "?"
    return WEATHER.get(int(code), "?")[:13]


def compass(deg):
    if deg is None:
        return "  "
    pts = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    return pts[int((float(deg) % 360) / 45 + 0.5) % 8]


def mph(ms):
    return None if ms is None else round(float(ms) * 2.23694)


def num(v):
    return None if v is None else round(float(v))


def first(d, *names):
    """The first of these fields the forecast has (the names have varied)."""
    for n in names:
        if d.get(n) is not None:
            return d[n]
    return None


PLACES = "https://api.postcodes.io/places"     # OS Open Names, no key needed


def find_place(name, near=None):
    """(latitude, longitude) of a UK town by name, from postcodes.io (Ordnance
    Survey's open gazetteer). Several of that name (Leeds the city, Leeds by
    Maidstone): the one nearest the repeater's locator; towns before villages."""
    q = urllib.parse.urlencode({"q": name, "limit": 50})
    req = urllib.request.Request(f"{PLACES}?{q}", headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        found = json.loads(r.read().decode("utf-8")).get("result") or []
    want = re.sub(r"[^a-z]", "", name.lower())
    same = [p for p in found if re.sub(r"[^a-z]", "", str(p.get("name_1", "")).lower()) == want]
    places = same or found
    if not places:
        raise ValueError(f"'{name}': no such place found; give its latitude and longitude")
    rank = {"City": 0, "Town": 1, "Suburban Area": 2, "Village": 3}

    def key(p):
        d = 0.0
        if near:
            d = ((p["latitude"] - near[0]) ** 2 + ((p["longitude"] - near[1]) * 0.63) ** 2) ** 0.5
        return (round(d, 1), rank.get(p.get("local_type"), 4)) if near else (rank.get(p.get("local_type"), 4), 0)
    best = min(places, key=key)
    return round(best["latitude"], 3), round(best["longitude"], 3)


def fill_places(text, locator=""):
    """The towns, with a latitude and longitude found for any line that is
    only a name (11 Dec 2026: names are what people type)."""
    near = locator_point(locator) if locator else None
    out = []
    for line in (text or "").splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        if not re.search(r"-?\d+(?:\.\d+)?[\s,]+-?\d+(?:\.\d+)?$", line):
            lat, lon = find_place(line, near)
            line = f"{line} {lat} {lon}"
        out.append(line)
    return "\n".join(out)


def parse_towns(text):
    out = []
    for line in (text or "").splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        m = re.match(r"^(.+?)[\s,]+(-?\d+(?:\.\d+)?)[\s,]+(-?\d+(?:\.\d+)?)$", line)
        if not m:
            raise ValueError(f"'{line}': give a name, or a name, latitude and longitude (Dover 51.126 1.313)")
        name, lat, lon = m.group(1).strip(), float(m.group(2)), float(m.group(3))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"'{line}': latitude and longitude out of range")
        if "paddlesworth" in name.lower():       # the site is never named on air
            raise ValueError(f"'{name}': the repeater site is never named on air")
        out.append((name[:16], lat, lon))
    return out


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "town"


# -- the Met Office -------------------------------------------------------------

def get(kind, lat, lon, key):
    q = urllib.parse.urlencode({"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}",
                                "excludeParameterMetadata": "true",
                                "includeLocationName": "false"})
    req = urllib.request.Request(API + kind + "?" + q,
                                 headers={"apikey": key, "accept": "application/json",
                                          "User-Agent": AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SystemExit(f"the Met Office refused the key (HTTP {e.code}): it needs the "
                             "Site-specific Global Spot plan at datahub.metoffice.gov.uk")
        if e.code == 429:
            raise SystemExit("the Met Office says the day's calls are used up (HTTP 429)")
        raise


def series(doc):
    """(time series, when the model ran) from a GeoJSON answer."""
    f = (doc.get("features") or [{}])[0]
    p = f.get("properties") or {}
    return p.get("timeSeries") or [], p.get("modelRunDate") or ""


def when(s):
    return datetime.datetime.strptime(s[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=datetime.timezone.utc)


# -- the pages ------------------------------------------------------------------

def banner(title, sub):
    top = BLUE + NEWBG + YELLOW + DOUBLE + " " + title[:30]
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + " " + sub[:36], 4: RULE}


def footer(rows, issued, fastext):
    rows[22] = WHITE + " Contains Met Office data"
    rows[23] = WHITE + " (C) Crown copyright" + (f". Issued {issued}" if issued else "")
    rows[24] = fastext
    return rows


def day_line(name, d):
    """Folkestone Sunny          9  3 10%: one town on one day."""
    code = first(d, "daySignificantWeatherCode", "significantWeatherCode")
    hi = num(first(d, "dayMaxScreenTemperature", "dayUpperBoundMaxTemp"))
    lo = num(first(d, "nightMinScreenTemperature", "nightLowerBoundMinTemp"))
    rain = num(first(d, "dayProbabilityOfPrecipitation", "dayProbabilityOfRain"))
    s = (WHITE + f"{name[:10]:<10}" + weather_colour(code) + f"{words(code):<13}"
         + YELLOW + (f"{hi:>3}" if hi is not None else "  -")
         + CYAN + (f"{lo:>3}" if lo is not None else "  -")
         + GREEN + (f"{rain:>3}%" if rain is not None else "   -"))
    return s


def town_hours(name, slots, tz):
    rows = {5: CYAN + "Time Weather       Temp Rain  Wind mph"}
    for i, d in enumerate(slots[:8]):
        t = when(d["time"]).astimezone(tz) if tz else when(d["time"])
        code = first(d, "significantWeatherCode")
        temp = num(first(d, "screenTemperature", "maxScreenAirTemp", "feelsLikeTemp"))
        rain = num(first(d, "probOfPrecipitation", "probOfRain"))
        wind = mph(first(d, "windSpeed10m"))
        gust = mph(first(d, "windGustSpeed10m", "max10mWindGust"))
        wdir = compass(first(d, "windDirectionFrom10m"))
        w = (f"{wdir:>2}{wind:>3}" if wind is not None else "     ")
        g = (f" g{gust}" if gust is not None and wind is not None and gust >= wind + 10 else "")
        rows[6 + i * 2] = (WHITE + t.strftime("%H%M") + weather_colour(code) + f"{words(code):<13}"
                           + YELLOW + (f"{temp:>3}C" if temp is not None else "   -")
                           + GREEN + (f"{rain:>3}%" if rain is not None else "   -")
                           + WHITE + (w + g)[:9])
    return rows


def town_days(slots, tz):
    rows = {5: CYAN + "Day " + f"{'Weather':<13}" + " Max  Min  Rain  Wind"}
    for i, d in enumerate(slots[:6]):
        t = when(d["time"]).astimezone(tz) if tz else when(d["time"])
        code = first(d, "daySignificantWeatherCode")
        hi = num(first(d, "dayMaxScreenTemperature"))
        lo = num(first(d, "nightMinScreenTemperature"))
        rain = num(first(d, "dayProbabilityOfPrecipitation"))
        wind = mph(first(d, "midday10MWindSpeed"))
        wdir = compass(first(d, "midday10MWindDirection"))
        rows[6 + i * 2] = (WHITE + t.strftime("%a") + weather_colour(code) + f"{words(code):<13}"
                           + YELLOW + (f"{hi:>3}" if hi is not None else "  -")
                           + CYAN + (f"{lo:>4}" if lo is not None else "   -")
                           + GREEN + (f"{rain:>4}%" if rain is not None else "    -")
                           + WHITE + (f"{wdir:>3}{wind:>3}" if wind is not None else ""))
    return rows


def today_index(daily, now_local):
    """Which daily entry is today (the series starts the day before)."""
    for i, d in enumerate(daily):
        if when(d["time"]).date() >= now_local.date():
            return i
    return 0


def page_no(first_page, i):
    """800, 801... counted in decimal, so every page can be keyed in."""
    return int(str(int(f"{first_page:X}") + i), 16)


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


def build(towns, data, area, first_page, tz, now=None):
    """{file name: TTI text}. data: {town: (daily series, hourly series, model run)}."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    now_local = now.astimezone(tz) if tz else now
    numbers = [page_no(first_page, i) for i in range(len(towns) + 1)]
    issued = ""
    runs = [when(r) for _, _, r in data.values() if r]
    if runs:
        last = max(runs)
        issued = (last.astimezone(tz) if tz else last).strftime("%H%M %a")
    files = {}

    # The area: today, then tomorrow, one town a line.
    subs = []
    for k, label in ((0, "Today"), (1, "Tomorrow")):
        rows = banner("WEATHER", f"{area}: {label}" if area else label)
        rows[5] = CYAN + f"{'Town':<10} {'Weather':<13} Max Min Rain"
        r = 6
        for name, _, _ in towns:
            daily = data.get(name, ([], [], ""))[0]
            if not daily:
                rows[r] = WHITE + f"{name[:10]:<10}" + WHITE + "no forecast"
            else:
                i = today_index(daily, now_local) + k
                if i < len(daily):
                    rows[r] = day_line(name, daily[i])
            r += 1
            if r > 15:
                break
        r += 1
        for i, (name, _, _) in enumerate(towns):           # the towns' pages, two a line
            if r > 20:
                break
            cell = WHITE + f"{name[:14]:<14}" + YELLOW + f"{numbers[i + 1]:03X} "
            if i % 2 == 0:
                rows[r] = cell
            else:
                rows[r] += cell
                r += 1
        subs.append(footer(rows, issued, RED + "Logbook   " + GREEN + "Watch    "
                           + YELLOW + "Towns     " + CYAN + "Index"))
    files[f"W{numbers[0]:03X}"] = tti(numbers[0], subs,
                                       [0x200, 0x300, numbers[1], 0x100, 0x100, 0x8FF],
                                       f"Weather: {area or 'the area'}")

    # Each town: the next 24 hours, then the next days.
    for i, (name, _, _) in enumerate(towns):
        no = numbers[i + 1]
        nxt = numbers[i + 2] if i + 2 < len(numbers) else numbers[0]
        prev = numbers[i]               # the town before, or the area page for the first
        daily, hourly, _ = data.get(name, ([], [], ""))
        fast = (RED + "Logbook   " + GREEN + "Prev town" + YELLOW + "Next town " + CYAN + "Weather")
        links = [0x200, prev, nxt, numbers[0], 0x100, 0x8FF]
        subs = []
        upcoming = [d for d in hourly if when(d["time"]) >= now - datetime.timedelta(hours=1, minutes=30)]
        if upcoming:
            rows = banner(name.upper(), "Next 24 hours")
            rows.update(town_hours(name, upcoming, tz))
            subs.append(footer(rows, issued, fast))
        if daily:
            rows = banner(name.upper(), "The next few days")
            rows.update(town_days(daily[today_index(daily, now_local):], tz))
            subs.append(footer(rows, issued, fast))
        if not subs:
            rows = banner(name.upper(), "No forecast")
            rows[8] = WHITE + " The Met Office forecast for " + name[:10]
            rows[9] = WHITE + " could not be fetched. Try later."
            subs.append(footer(rows, issued, fast))
        files[f"W{no:03X}"] = tti(no, subs, links, f"Weather: {name}")
    return files


# -- running --------------------------------------------------------------------

def send(base, name, text):
    req = urllib.request.Request(f"{base.rstrip('/')}/api/teletext/page/{name}",
                                 data=None if text is None else text.encode("latin-1"),
                                 method="DELETE" if text is None else "POST",
                                 headers={"Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--town", action="append", default=[],
                    help='"Dover 51.126 1.313" (repeat); none: one page for --locator')
    ap.add_argument("--locator", default="", help="the repeater's locator, used when no towns are given")
    ap.add_argument("--area", default="", help="the area, for page 800")
    ap.add_argument("--first", default="800", help="the area's page; towns follow (801, 802...)")
    ap.add_argument("--tz", default="Europe/London")
    ap.add_argument("--key-file", default=os.path.join(CONFIG, "metoffice_key"))
    ap.add_argument("--most-a-day", type=int, default=330, help="calls a day at most")
    ap.add_argument("--from-dir", help="saved <town>_daily.json and <town>_three-hourly.json")
    ap.add_argument("--save", help="also keep the Met Office's answers here")
    ap.add_argument("--out", help="also write the TTI files here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(CONFIG, "ttx_weather.json"))
    a = ap.parse_args()

    towns = parse_towns("\n".join(a.town))
    if not towns and a.locator:
        lat, lon = locator_point(a.locator)
        towns = [((a.area or "Local")[:16], lat, lon)]
    if not towns:
        raise SystemExit("no towns and no locator: give one or the other")
    if not re.match(r"^[1-8][0-9]{2}$", a.first) or int(a.first) + len(towns) > 899:
        raise SystemExit("the first page is 100 to 899, with room for every town after it")
    first_page = int(a.first, 16)
    tz = ZoneInfo(a.tz) if ZoneInfo and a.tz else None
    try:
        with open(a.state) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("sent", {})
    today = time.strftime("%Y-%m-%d", time.gmtime())
    calls = st.get("calls", {}).get(today, 0)

    key = ""
    if not a.from_dir:
        key = os.environ.get("METOFFICE_KEY", "").strip()
        if not key and os.path.exists(a.key_file):
            key = open(a.key_file).read().strip()
        if not key:
            raise SystemExit(f"no Met Office key: put it in {a.key_file} or METOFFICE_KEY")
        if calls + 2 * len(towns) > a.most_a_day:
            raise SystemExit(f"{calls} Met Office calls today already; waiting for tomorrow "
                             f"(at most {a.most_a_day} a day)")

    data, problems = {}, []
    for name, lat, lon in towns:
        got = []
        for kind in ("daily", "three-hourly"):
            path = os.path.join(a.from_dir or a.save or "", f"{slug(name)}_{kind}.json")
            try:
                if a.from_dir:
                    with open(path) as f:
                        doc = json.load(f)
                else:
                    doc = get(kind, lat, lon, key)
                    calls += 1
                    if a.save:
                        os.makedirs(a.save, exist_ok=True)
                        with open(path, "w") as f:
                            json.dump(doc, f)
            except SystemExit:
                raise
            except Exception as e:                   # one town missing, not all
                problems.append(f"{name} {kind} ({e})")
                doc = {}
            got.append(series(doc))
        (daily, run1), (hourly, run2) = got
        data[name] = (daily, hourly, max(run1, run2))
    st.setdefault("calls", {})
    st["calls"] = {today: calls}
    if not a.from_dir and not problems:
        st["last"] = time.time()            # Lynx-Tx's restarts wait for the next look

    files = build(towns, data, a.area, first_page, tz)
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
        for name in [n for n in had if n not in files]:     # a town taken off the list
            try:
                send(base, name, None)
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
    msg = f"{len(towns)} towns, pages {a.first} to {page_no(first_page, len(towns)):03X}"
    if a.post:
        msg += f", {sent} sent" + (f", {deleted} removed" if deleted else "") if (sent or deleted) else ", no change"
    if not a.from_dir:
        msg += f", {calls} Met Office calls today"
    if problems:
        msg += "; missing: " + ", ".join(problems)[:200]
    print(msg)
    sys.exit(1 if failed or len(problems) == 2 * len(towns) else 0)


if __name__ == "__main__":
    main()
