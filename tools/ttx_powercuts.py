#!/usr/bin/env python3
"""LynxFax power cuts from the electricity network operator: UK Power
Networks (the National Energy Outage API) or National Grid Electricity
Distribution (Live Power Cuts), near real-time, planned and unplanned.
Both follow the Energy Networks Association's national format; only the
portals differ (--operator ukpn or nged).

One page (820 by default, --page): the cuts now in the area (postcode
areas and districts, --postcodes "CT TN23-TN30"; or within --radius km of a
centre, for cuts UKPN give no postcode for), one a line (postcode district and place, customers off, since
when, and when supply is expected back), then the planned work of the next
two days on a subpage of its own. Run every quarter of an hour by Lynx-Tx
(the LynxFax power cuts card): UKPN refresh the data every 15 minutes.
SSEN's PowerTrack feed (--operator ssen) is open and needs no key.

    python3 ttx_powercuts.py --postcodes "CT TN23-TN30" --area "East Kent" --post http://127.0.0.1:8080
    python3 ttx_powercuts.py --centre 51.081 1.166 --out preview/   # just write the page
    python3 ttx_powercuts.py --save saved.json ...                  # keep UKPN's answer
    python3 ttx_powercuts.py --from-file saved.json --out preview/  # build from it
    python3 ttx_powercuts.py --from-file saved.json --fields        # what UKPN sends

The operator's key goes in config/ukpn_key (UKPN_KEY) or config/nged_key
(NGED_KEY); never in the repo. UKPN: free, at ukpowernetworks.opendatasoft.com
(Huwise, formerly Opendatasoft), Portal Settings, API keys. National Grid:
free, at connecteddata.nationalgrid.co.uk, your profile, API Tokens.
Without one, the call is made anyway, for while the data is open to all.

The data is UKPN's under CC BY 4.0: every page credits them. It is not
every cut: UKPN leave out faults of five customers or fewer that they
cannot group, and place each cut from grouped postcodes, not the exact
spot. The page says so, and gives 105, the national power cut number.

The repeater site is never named on air: a place found as Paddlesworth is
shown by its postcode district and council area instead.
"""
import argparse
import datetime
import json
import math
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
import lynxfax_net  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39
CYCLE_S = 15                            # seconds a subpage shows
LINES = 13                              # cuts a subpage (rows 6 to 18)

NGED_API = "https://connecteddata.nationalgrid.co.uk/api/3/action/datastore_search"
NGED_RESOURCE = "a1365982-4e05-463c-8304-8323a2ba0ccd"     # Live Detailed Power Cuts

# The network operators, as the card offers them (15 Dec 2026). The credit
# and the website are on the page; the key file is the operator's own.
OPERATORS = {
    "ukpn": {"name": "UK Power Networks", "short": "UKPN",
             "credit": " UK Power Networks, CC BY 4.0", "web": " ukpowernetworks.co.uk",
             "key_file": "ukpn_key", "env": "UKPN_KEY"},
    "nged": {"name": "National Grid Electricity Distribution", "short": "National Grid",
             "credit": " National Grid Electricity Distribution", "web": " nationalgrid.co.uk",
             "key_file": "nged_key", "env": "NGED_KEY"},
    "ssen": {"name": "SSEN Distribution", "short": "SSEN",
             "credit": " SSEN Distribution, CC BY 4.0", "web": " ssen.co.uk/powertrack",
             "key_file": "ssen_key", "env": "SSEN_KEY"},
    "npg": {"name": "Northern Powergrid", "short": "Northern Powergrid",
            "credit": " Northern Powergrid open data", "web": " northernpowergrid.com",
            "key_file": "npg_key", "env": "NPG_KEY",
            "portal": "https://northernpowergrid.opendatasoft.com", "dataset": "live-power-cuts-data"},
    "spen": {"name": "SP Energy Networks", "short": "SPEN",
             "credit": " SP Energy Networks, CC BY 4.0", "web": " spenergynetworks.co.uk",
             "key_file": "spen_key", "env": "SPEN_KEY",
             "portal": "https://spenergynetworks.opendatasoft.com",
             "dataset": "distribution-network-live-outages"},
    "enwl": {"name": "Electricity North West", "short": "ENWL",
             "credit": " Electricity North West, CC BY 4.0", "web": " enwl.co.uk",
             "key_file": "enwl_key", "env": "ENWL_KEY",
             "portal": "https://electricitynorthwest.opendatasoft.com", "dataset": "live_incidents"},
}
OPERATORS["ukpn"].update(portal="https://ukpowernetworks.opendatasoft.com",
                         dataset="ukpn-national-energy-outage")
SSEN_API = "https://external.distribution.prd.ssen.co.uk/opendataportal-prd/v4/api/getallfaults"
# SSEN's job states seen on cuts still live (A, I, IN, OR); anything else on
# an HV or LV fault is taken as over, not guessed at. PSI is planned work.
SSEN_LIVE = ("A", "I", "IN", "OR")
OP = OPERATORS["ukpn"]
POSTCODES = "https://api.postcodes.io/postcodes"     # reverse lookup, no key needed
AGENT = "LynxFax/1.0 (G8YTZ)"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "..", "config")
NEVER_ON_AIR = ("paddlesworth",)        # the site owners' wish (Dec 2026)

# Examples for the card: the middle of the area and how far out to look.
EXAMPLES = {"East Kent": (51.180, 1.150, 30), "Mid Kent": (51.290, 0.600, 25)}


# -- reading UKPN's records -----------------------------------------------------
# The National Energy Outage fields as UKPN publish them; other names that
# mean the same are tried too, so a renamed field costs nothing.

FIELDS = {
    "id": ("fault_id", "incident_id", "incidentid", "reference", "id"),
    "customers": ("confirmed_off", "customers_affected", "customer_count", "no_of_customers",
                  "number_of_customers", "customers"),
    "predicted": ("predicted_off", "estimated_off"),
    "status": ("status", "incident_status", "job_status"),
    "planned": ("planned", "is_planned", "outage_type", "type", "category"),
    "start": ("outage_start_date", "date_of_reported_fault", "planned_outage_start_date",
              "start_time", "start_date", "loggedtime"),
    "etr": ("etr", "estimated_restoration_time", "estimated_restoration_date",
            "planned_outage_end_date", "estimatedtimetillresolution"),
    "restored": ("date_of_restoration", "restoration_date", "restored_date"),
    "as_at": ("as_at_date", "upload_date", "last_updated", "updated"),
    "area": ("licence_area", "area", "region"),
}
CLOSED = re.compile(r"complete|resolved|restored|closed|cancel", re.I)


def field(rec, what):
    for name in FIELDS[what]:
        v = rec.get(name)
        if v not in (None, ""):
            return v
    return None


OUTCODE = re.compile(r"\b([A-Z]{1,2}[0-9][0-9A-Z]?)(?:\s+[0-9])?\b")


def districts(rec):
    """The postcode districts a cut covers, in UKPN's order, once each. UKPN
    send the sectors as a list in a string: '["CT19 5","CT20 1"]', or
    '["To Be Confirmed"]' while they do not yet know."""
    raw = rec.get("postcode")
    if raw is None:
        raw = next((v for k, v in rec.items() if "postcode" in k.lower()), None)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            pass
    items = raw if isinstance(raw, list) else [raw or ""]
    out = []
    for item in items:
        for m in OUTCODE.finditer(str(item).upper()):
            if m.group(1) not in out:
                out.append(m.group(1))
    return out


def parse_area(spec):
    """'CT TN23-TN30 ME13' to a test for a postcode district: a postcode area
    (CT: every CT district), one district (ME13), or a run of them."""
    rules = []
    for tok in re.split(r"[\s,;]+", (spec or "").upper().strip()):
        if not tok:
            continue
        m = re.match(r"^([A-Z]{1,2})(?:(\d{1,2})([A-Z]?)(?:-\1?(\d{1,2})[A-Z]?)?)?$", tok)
        if not m:
            raise ValueError(f"'{tok}': postcode areas and districts, such as CT, TN23-TN30, ME13")
        area, lo, letter, hi = m.group(1), m.group(2), m.group(3), m.group(4)
        if lo is None:
            rules.append((area, None, None, ""))
        else:
            rules.append((area, int(lo), int(hi) if hi else int(lo), letter if not hi else ""))
    return rules


def in_area(district, rules):
    m = re.match(r"^([A-Z]{1,2})(\d{1,2})([A-Z]?)$", district)
    if not m:
        return False
    area, num, letter = m.group(1), int(m.group(2)), m.group(3)
    for a, lo, hi, want_letter in rules:
        if a != area:
            continue
        if lo is None or (lo <= num <= hi and (not want_letter or want_letter == letter)):
            return True
    return False


def point(rec):
    """(latitude, longitude) of the cut, or None."""
    p = rec.get("geo_point_2d")
    if isinstance(p, dict) and p.get("lat") is not None:
        return float(p["lat"]), float(p["lon"])
    if isinstance(p, (list, tuple)) and len(p) == 2:
        return float(p[0]), float(p[1])
    for la, lo in (("location_latitude", "location_longitude"), ("latitude", "longitude"),
                   ("lat", "lon"), ("lat", "lng")):
        if rec.get(la) not in (None, "") and rec.get(lo) not in (None, ""):
            return float(rec[la]), float(rec[lo])
    return None


def stamp(v):
    """An aware UTC datetime from UKPN's ISO times, or None."""
    if not v:
        return None
    try:
        t = datetime.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:                # no zone given: UK time
        t = t.replace(tzinfo=ZoneInfo("Europe/London") if ZoneInfo else datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc)


def number(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def is_planned(rec):
    v = field(rec, "planned")
    if isinstance(v, bool):
        return v
    v = str(v or "").strip()
    if re.search(r"unplan", v, re.I):
        return False
    return bool(re.search(r"^(true|yes|1)$|plan", v, re.I))


def km(a, b):
    """Great-circle distance between two (lat, lon), in km."""
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(h))


def cuts(records, rules, centre, radius, now):
    """(cuts now, planned work ahead), each a list of dicts, the newest record
    (as_at) of each fault only. A cut is in the area when one of its postcode
    districts is (rules), or, with no districts to go on, when its map point
    is within radius km of the centre."""
    latest, every = {}, {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        fid = str(field(rec, "id") or "")
        if not fid:
            continue
        at = stamp(field(rec, "as_at")) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        if fid not in latest or at >= latest[fid][0]:
            latest[fid] = (at, rec)
        for d in districts(rec):        # a fault on several rows: all its districts
            every.setdefault(fid, [])
            if d not in every[fid]:
                every[fid].append(d)
    now_list, ahead = [], []
    for at, rec in latest.values():
        # The status says when a cut is over: a restoration time alone does
        # not, as UKPN give one for the first customers back while others are
        # still off (Dec 2026: "Awaiting", 30 off, restoration time set).
        status = str(field(rec, "status") or "")
        if CLOSED.search(status):
            continue
        ds = every.get(str(field(rec, "id")), [])
        p = point(rec)
        if rules and ds:
            mine = [d for d in ds if in_area(d, rules)]
            if not mine:
                continue
        elif centre and p is not None and km(centre, p) <= radius:
            mine = ds
        else:
            continue
        n = number(field(rec, "customers"))
        if n is None:
            n = number(field(rec, "predicted"))
        start, etr = stamp(field(rec, "start")), stamp(field(rec, "etr"))
        if is_planned(rec):             # National Grid keep planned times apart
            start = stamp(rec.get("planned_outage_start_date")) or start
            etr = etr or stamp(rec.get("planned_outage_end_date"))
        c = {"id": str(field(rec, "id")), "where": p, "customers": n, "start": start, "etr": etr,
             "planned": is_planned(rec), "districts": mine}
        if start and start > now + datetime.timedelta(minutes=2):
            if c["planned"] and start < now + datetime.timedelta(days=2):
                ahead.append(c)
            continue
        if n is not None and n <= 0:
            continue                    # nobody off now
        now_list.append(c)
    now_list.sort(key=lambda c: (-(c["customers"] or 0), c["id"]))
    ahead.sort(key=lambda c: (c["start"], c["id"]))
    return now_list, ahead


def fetch(key):
    """Every record the chosen operator has now."""
    if OP is OPERATORS["nged"]:
        return fetch_nged(key)
    if OP is OPERATORS["ssen"]:
        return fetch_ssen()
    rows = fetch_huwise(key)
    if OP is OPERATORS["npg"]:
        return [npg_record(r) for r in rows if isinstance(r, dict)]
    if OP is OPERATORS["enwl"]:
        return [enwl_record(r) for r in rows if isinstance(r, dict)]
    return rows


def enwl_record(r):
    """One Electricity North West incident in the national names. ENWL give a
    map point and no postcodes, so their area is a centre and a radius."""
    r = {str(k).lower(): v for k, v in r.items()}
    kind = str(r.get("incident_type") or "")
    planned = bool(re.search(r"plan", kind, re.I)) and not re.search(r"unplan", kind, re.I)
    off = r.get("customers_off_supply")
    return {"fault_id": r.get("incident_num"),
            "confirmed_off": off if off is not None else r.get("customers_affected"),
            "status": r.get("incident_status") or "In Progress",
            "planned": "TRUE" if planned else "FALSE",
            "outage_start_date": r.get("outage_time"),
            "etr": r.get("estimated_restoration_time"),
            "postcode": "[]", "geo_point_2d": r.get("geo_point_2d") or {}}


# Northern Powergrid keep a planned job's status number once it is done, so
# their own message decides (a sample of their feed, Oct 2026: "The
# scheduled work has now been completed" on status 6, as live faults are).
NPG_OVER = re.compile(r"has now been completed|restored power to all|power (has been|is now) restored", re.I)


def npg_record(r):
    """One Northern Powergrid row (a row a postcode) in the national names."""
    planned = bool(re.search(r"planned", str(r.get("natureofoutage") or ""), re.I))
    over = bool(NPG_OVER.search(str(r.get("customerstagesequencemessage") or "")))
    pcs = r.get("postcode")
    return {"fault_id": r.get("incidentid") or r.get("reference"),
            "confirmed_off": r.get("totalconfirmedpowercut"),
            "status": "Complete" if over else ("Awaiting" if planned else "In Progress"),
            "planned": "TRUE" if planned else "FALSE",
            "outage_start_date": r.get("loggedtime"),
            "etr": r.get("estimatedtimetillresolution"),
            "postcode": json.dumps(pcs if isinstance(pcs, list) else [pcs or ""]),
            "geo_point_2d": {"lat": r.get("lat"), "lon": r.get("lng")} if r.get("lat") is not None else {},
            "as_at_date": r.get("updatedate") or r.get("insertdate")}


def fetch_ssen():
    """SSEN's PowerTrack feed (open, no key), each fault put into the
    national field names the rest of this script reads."""
    req = urllib.request.Request(SSEN_API, headers={"User-Agent": AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            doc = json.loads(lynxfax_net.read(r).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise SystemExit("SSEN: too many calls (HTTP 429); try less often")
        raise SystemExit(f"SSEN refused the call (HTTP {e.code}); has the PowerTrack API moved?")
    faults = (doc or {}).get("faults")
    if not isinstance(faults, list):
        raise SystemExit("SSEN sent something that is not a list of faults")
    return [ssen_record(f, doc.get("timestampUtc")) for f in faults if isinstance(f, dict)]


def ssen_record(f, as_at):
    """One SSEN fault in the national field names."""
    kind = str(f.get("type") or "").upper()
    job = str(f.get("jobStatus") or "").upper()
    planned = kind == "PSI"
    live = planned or (kind in ("HV", "LV") and job in SSEN_LIVE)
    if f.get("mergedTo"):
        live = False                    # folded into another fault, listed there
    loc = f.get("location") or {}
    return {"fault_id": f.get("reference"), "confirmed_off": f.get("customerCount"),
            "status": ("Awaiting" if planned else "In Progress") if live else "Complete",
            "planned": "TRUE" if planned else "FALSE",
            "outage_start_date": f.get("loggedAtUtc"),
            "etr": f.get("estimatedRestorationTimeUtc"),
            "postcode": json.dumps(f.get("affectedAreas") or []),
            "geo_point_2d": {"lat": loc.get("latitude"), "lon": loc.get("longitude")}
            if loc.get("latitude") is not None else {},
            "as_at_date": as_at, "voltage": kind, "ssen_job": job}


def fetch_nged(key):
    """National Grid's Live Detailed Power Cuts table (a CKAN portal), a
    thousand rows a call. The token goes in Authorization on its own."""
    headers = {"User-Agent": AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = key
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"resource_id": NGED_RESOURCE, "limit": 1000, "offset": offset})
        req = urllib.request.Request(f"{NGED_API}?{q}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(lynxfax_net.read(r).decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SystemExit(f"National Grid refused the call (HTTP {e.code}): it needs a token "
                                 "from connecteddata.nationalgrid.co.uk (your profile, API Tokens)")
            if e.code == 404:
                raise SystemExit("National Grid: no such table (HTTP 404); has it been renamed?")
            if e.code == 429:
                raise SystemExit("National Grid: too many calls (HTTP 429); try less often")
            raise
        result = (data or {}).get("result") or {}
        if not data.get("success") or not isinstance(result.get("records"), list):
            raise SystemExit("National Grid sent something that is not a table of records")
        rows = result["records"]
        out += rows
        offset += len(rows)
        if not rows or offset >= int(result.get("total") or 0) or offset > 20000:
            return out


def fetch_huwise(key):
    """Every record the operator's Huwise (formerly Opendatasoft) portal has
    now, in one call (the JSON export): UKPN, Northern Powergrid, SPEN."""
    who = OP["short"]
    url = (f"{OP['portal']}/api/explore/v2.1/catalog/datasets/{OP['dataset']}/exports/json?"
           + urllib.parse.urlencode({"timezone": "UTC"}))
    headers = {"User-Agent": AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Apikey {key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(lynxfax_net.read(r).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SystemExit(f"{who} refused the call (HTTP {e.code}): it needs a key from "
                             f"{OP['portal'].split('//')[1]} (Portal Settings, API keys)")
        if e.code == 404:
            raise SystemExit(f"{who}: no such dataset (HTTP 404); has it been renamed?")
        if e.code == 429:
            raise SystemExit(f"{who}: too many calls (HTTP 429); try less often")
        raise
    if isinstance(data, dict):
        data = data.get("results") or data.get("records") or []
    if not isinstance(data, list):
        raise SystemExit(f"{who} sent something that is not a list of records")
    return data


# -- naming the places ----------------------------------------------------------

def place_label(r):
    """'CT19 Cheriton' from a postcodes.io answer; never the repeater site."""
    if not r:
        return None
    outcode = r.get("outcode") or ""
    parish = r.get("parish") or ""
    if not parish or "unparished" in parish.lower():
        parish = r.get("admin_ward") or ""
    parish = re.sub(r"\s*\(.*?\)\s*", "", parish)          # "Folkestone (Harbour)" and the like
    name = parish or r.get("admin_district") or ""
    if any(w in name.lower() for w in NEVER_ON_AIR):
        # The council area instead, its first town only ("Folkestone and Hythe": Folkestone).
        name = re.split(r" and | & |, ", r.get("admin_district") or "")[0]
        if any(w in name.lower() for w in NEVER_ON_AIR):
            name = ""
    return f"{outcode} {name}".strip() or None


def town(r):
    """The first town of a council area: 'Folkestone and Hythe' to Folkestone."""
    for name in (r or {}).get("admin_district") or []:
        name = re.split(r" and | & |, ", name or "")[0].strip()
        if name and not any(w in name.lower() for w in NEVER_ON_AIR):
            return name
    return ""


def name_places(found, cache, lookup=True):
    """A label for every cut: its first postcode district and that district's
    town (postcodes.io, kept in the cache), '+2' for two more districts.
    A cut with no districts: named from its map point."""
    for c in found:
        for d in c.get("districts") or []:
            k = "D:" + d
            if k in cache or not lookup:
                continue
            req = urllib.request.Request(f"https://api.postcodes.io/outcodes/{d}",
                                         headers={"User-Agent": AGENT})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    cache[k] = town(json.loads(lynxfax_net.read(r).decode("utf-8")).get("result"))
            except urllib.error.HTTPError as e:
                cache[k] = "" if e.code == 404 else None
            except Exception as e:
                print(f"postcodes.io: {e}", file=sys.stderr)
                lookup = False                  # names are a nicety: carry on without
            if cache.get(k) is None:
                cache.pop(k, None)
    for c in found:
        ds = c.get("districts") or []
        if ds:
            more = f" +{len(ds) - 1}" if len(ds) > 1 else ""
            place = cache.get("D:" + ds[0]) or ""
            if len(f"{ds[0]} {place}{more}") > 20:      # Bracknell Forest: Bracknell
                place = place.split(" ")[0]
            c["label"] = (f"{ds[0]} {place}"[:20 - len(more)] + more).strip()
    rest = [c for c in found if not c.get("districts") and c.get("where")]

    def key(p):
        return f"{p[0]:.3f},{p[1]:.3f}"
    todo = [c for c in rest if key(c["where"]) not in cache]
    if todo and lookup:
        for i in range(0, len(todo), 100):
            batch = todo[i:i + 100]
            body = json.dumps({"geolocations": [
                {"latitude": c["where"][0], "longitude": c["where"][1], "radius": 2000, "limit": 1}
                for c in batch]}).encode()
            req = urllib.request.Request(POSTCODES, data=body, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": AGENT})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    answers = json.loads(lynxfax_net.read(r).decode("utf-8")).get("result") or []
            except Exception as e:              # names are a nicety: carry on without
                print(f"postcodes.io: {e}", file=sys.stderr)
                break
            for c, a in zip(batch, answers):
                got = (a or {}).get("result") or []
                cache[key(c["where"])] = place_label(got[0] if got else None) or ""
    for c in rest:
        label = cache.get(key(c["where"])) or ""
        c["label"] = label or f"{c['where'][0]:.2f}N {abs(c['where'][1]):.2f}{'E' if c['where'][1] >= 0 else 'W'}"
    for c in found:
        c.setdefault("label", "Not yet known")


# -- the page -------------------------------------------------------------------

def banner(sub, updated):
    top = BLUE + NEWBG + YELLOW + DOUBLE + " POWER CUTS"
    right = f"Updated {updated} " if updated else ""
    room = 37 - len(right)                  # 40, less the three colour codes
    line3 = (" " + sub)[:room]
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + f"{line3:<{room}}" + right, 4: RULE}


def footer(rows, fast):
    rows[21] = CYAN + " Not every cut is listed. Power cut?"
    rows[22] = CYAN + " Call 105, free, any time." + WHITE + " Data:"
    rows[23] = WHITE + OP["credit"]
    rows[24] = fast
    return rows


def hhmm(t, tz):
    return (t.astimezone(tz) if tz else t).strftime("%H%M") if t else "  - "


def now_line(c, tz, now):
    """CT19 Cheriton      120 1432 1830: one cut now."""
    n = c["customers"]
    since = hhmm(c["start"], tz)
    if c["start"]:                      # before today: the day, as 2306 reads as tonight
        start_l = c["start"].astimezone(tz) if tz else c["start"]
        now_l = now.astimezone(tz) if tz else now
        if start_l.date() != now_l.date():
            since = start_l.strftime("%a")
    back = hhmm(c["etr"], tz) if c["etr"] and c["etr"] > now - datetime.timedelta(minutes=30) else "  ? "
    colour = CYAN if c["planned"] else WHITE
    return (colour + f"{c['label'][:20]:<20}" + YELLOW + (f"{n:>5}" if n is not None else "    ?")
            + GREEN + f"{since:>4}" + WHITE + " " + f"{back:>4}")


def ahead_line(c, tz):
    """CT20 Folkestone  Wed 0900-1500   40: planned work."""
    s = c["start"].astimezone(tz) if tz else c["start"]
    e = (c["etr"].astimezone(tz) if tz else c["etr"]) if c["etr"] else None
    when = s.strftime("%a %H%M") + ("-" + e.strftime("%H%M") if e else "     ")
    n = c["customers"]
    return (WHITE + f"{c['label'][:17]:<17}" + CYAN + f"{when:<14}" + YELLOW
            + (f"{n:>5}" if n is not None else ""))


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


def build(now_cuts, ahead, area, page, tz, updated, fast, links, unavailable=False):
    """The page's TTI text."""
    where = area or "the area"
    subs = []
    if unavailable:
        rows = banner(where, "")
        rows[7] = WHITE + " Power cut information is not"
        rows[8] = WHITE + " available at the moment."
        rows[10] = WHITE + " For the latest, call 105 or see"
        rows[11] = WHITE + OP["web"]
        subs.append(footer(rows, fast))
    else:
        total = sum(c["customers"] or 0 for c in now_cuts)
        chunks = [now_cuts[i:i + LINES] for i in range(0, len(now_cuts), LINES)] or [[]]
        for k, chunk in enumerate(chunks):
            rows = banner(where + (f"  {k + 1}/{len(chunks)}" if len(chunks) > 1 else ""), updated)
            if not now_cuts:
                rows[7] = GREEN + " No power cuts reported in"
                rows[8] = GREEN + " " + where[:36] + "."
                if ahead:
                    rows[10] = WHITE + " Planned work in the next two days"
                    rows[11] = WHITE + " follows on the next subpage."
            else:
                rows[5] = CYAN + f"{'Area':<20} {'Cust':>5} {'Off':>4}  {'Back':>4}"
                for i, c in enumerate(chunk):
                    rows[6 + i] = now_line(c, tz, now_utc())
                rows[19] = (WHITE + f" {len(now_cuts)} cut{'s' if len(now_cuts) != 1 else ''}, "
                            + YELLOW + f"{total}" + WHITE + " customers off")
            subs.append(footer(rows, fast))
        for k in range(0, len(ahead), LINES):
            chunk = ahead[k:k + LINES]
            rows = banner("Planned: next 2 days", updated)
            rows[5] = CYAN + f"{'Area':<17} {'When':<14} {'Cust':>5}"
            for i, c in enumerate(chunk):
                rows[6 + i] = ahead_line(c, tz)
            subs.append(footer(rows, fast))
    return tti(page, subs, links, f"Index: Power cuts: {where}")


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
    """(previous, next) page on air either side of this one, going round at
    the ends, from Lynx-Tx's own list; None if no Lynx-Tx answered."""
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


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--page", default="820", help="the page (100 to 8FF)")
    ap.add_argument("--area", default="", help="the area's name on the page (East Kent)")
    ap.add_argument("--postcodes", default="",
                    help="the area as postcode areas and districts: \"CT TN23-TN30\"")
    ap.add_argument("--centre", nargs=2, type=float, metavar=("LAT", "LON"),
                    help="the middle of the area, for cuts with no postcode")
    ap.add_argument("--locator", default="", help="or the repeater's locator, as the middle")
    ap.add_argument("--radius", type=float, default=30, help="km from the middle")
    ap.add_argument("--weather", default="", help="the weather's page, for the yellow key")
    ap.add_argument("--tz", default="Europe/London")
    ap.add_argument("--operator", default="ukpn", choices=sorted(OPERATORS),
                    help="ukpn: UK Power Networks; nged: National Grid Electricity Distribution")
    ap.add_argument("--key-file", default="", help="the operator's key (config/ukpn_key or nged_key)")
    ap.add_argument("--stale-min", type=int, default=60,
                    help="minutes without fresh data before the page says it has none")
    ap.add_argument("--no-names", action="store_true", help="no postcodes.io lookups")
    ap.add_argument("--from-file", help="UKPN's answer, saved by --save")
    ap.add_argument("--save", help="also keep UKPN's answer here")
    ap.add_argument("--fields", action="store_true", help="list the fields UKPN send, and stop")
    ap.add_argument("--out", help="also write the TTI file here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    ap.add_argument("--state", default=os.path.join(CONFIG, "ttx_powercuts.json"))
    a = ap.parse_args()

    global OP
    OP = OPERATORS[a.operator]
    if not re.match(r"^[1-8][0-9A-Fa-f]{2}$", a.page):
        raise SystemExit("the page is 100 to 8FF")
    page = int(a.page, 16)
    try:
        rules = parse_area(a.postcodes)
    except ValueError as e:
        raise SystemExit(str(e))
    centre = None
    if a.centre:
        centre = tuple(a.centre)
    elif a.locator:
        centre = locator_point(a.locator)
    if not rules and not centre:
        raise SystemExit("give the area: --postcodes \"CT TN23-TN30\", or --centre LAT LON / --locator")
    tz = ZoneInfo(a.tz) if ZoneInfo and a.tz else None
    try:
        with open(a.state) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("names", {})
    st.setdefault("sent", {})

    problem = ""
    records = None
    try:
        if a.from_file:
            with open(a.from_file) as f:
                records = json.load(f)
            if isinstance(records, dict):
                records = records.get("results") or records.get("records") or []
        else:
            key = os.environ.get(OP["env"], "").strip()
            key_file = a.key_file or os.path.join(CONFIG, OP["key_file"])
            if not key and os.path.exists(key_file):
                key = open(key_file).read().strip()
            records = fetch(key)
            if a.save:
                with open(a.save, "w") as f:
                    json.dump(records, f)
    except SystemExit as e:
        problem = str(e)
    except Exception as e:
        problem = f"{OP['short']}: {e}"

    if a.fields:
        if problem:
            raise SystemExit(problem)
        keys = {}
        for rec in records or []:
            for k, v in rec.items():
                keys.setdefault(k, v)
        print(f"{len(records or [])} records; fields:")
        for k, v in sorted(keys.items()):
            print(f"  {k}: {json.dumps(v)[:60]}")
        return

    now = now_utc()
    if records is not None:
        recognised = sum(1 for r in records if isinstance(r, dict) and field(r, "id"))
        if records and not recognised:
            problem = f"{OP['short']}'s records have no fault id this script knows: run with --fields"
            records = None
    # Green the page before, yellow the page after (Justin, 15 Dec 2026), as
    # the pages on air stand; with no Lynx-Tx to ask, the weather and the index.
    near = neighbours(a.post, page)
    if near is None:
        w = int(a.weather, 16) if re.match(r"^[1-8][0-9A-Fa-f]{2}$", a.weather or "") else 0x100
        near = (w, 0x100)
    fast = teletext.fastext("Logbook", "Previous", "Next", "Index")
    links = [0x200, near[0], near[1], 0x100, 0x100, 0x8FF]

    if records is not None:
        now_cuts, ahead = cuts(records, rules, centre, a.radius, now)
        name_places(now_cuts + ahead, st["names"], lookup=not (a.no_names or a.from_file))
        if len(st["names"]) > 2000:                 # keep the cache small
            st["names"] = dict(list(st["names"].items())[-1000:])
        ats = [stamp(field(r, "as_at")) for r in records if isinstance(r, dict)]
        ats = [t for t in ats if t]
        fresh = max(ats) if ats else now
        updated = (fresh.astimezone(tz) if tz else fresh).strftime("%H%M")
        text = build(now_cuts, ahead, a.area, page, tz, updated, fast, links)
        if not a.from_file:
            st["last_ok"] = time.time()
        summary = (f"{len(now_cuts)} cut{'s' if len(now_cuts) != 1 else ''} now "
                   f"({sum(c['customers'] or 0 for c in now_cuts)} customers), "
                   f"{len(ahead)} planned, of {len(records)} {OP['short']} records")
    else:
        age = time.time() - float(st.get("last_ok") or 0)
        if age < a.stale_min * 60 and not a.out:
            print(f"{problem}; the page on air is {int(age // 60)} min old, kept for now")
            sys.exit(1)
        text = build([], [], a.area, page, tz, "", fast, links, unavailable=True)
        summary = f"{problem}; page shows no information"

    name = f"PC{page:03X}"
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
    sys.exit(1 if failed or problem else 0)


if __name__ == "__main__":
    main()
