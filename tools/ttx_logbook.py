#!/usr/bin/env python3
"""Teletext page 200: the latest stations in a repeater's logbook.

From QRZ (--qrz), as fresh as QRZ's own logbook page: run every 5 minutes
on the repeater's ROCK, it asks QRZ only for the QSOs logged since its last
look, keeps them in a small file, and sends the page to Lynx-Tx only when it
has changed. The logbook's API key (QRZ, Logbook, Settings) goes in
config/qrz_logbook_key, or QRZ_LOGBOOK_KEY; never in the repo.

    */5 * * * *  cd ~/lynx-tx && python3 tools/ttx_logbook.py --qrz --station GB3JT \
                 --post http://127.0.0.1:8080 >> /tmp/ttx_logbook.log 2>&1

Or from the GB3OO logbook database on Lewiston:

Runs where the logbook lives (the Lewiston NAS, after run_all.py), reads
the newest QSOs from MariaDB, makes the page, and sends it to each
Lynx-Tx, which puts it on air within a couple of seconds. Copy this file
and teletext.py into the logbook folder; only pymysql is needed, which
the logbook already uses.

    LOGBOOK_DB_PASSWORD=... python3 ttx_logbook.py \\
        --post http://192.168.60.20:8080 --post http://192.168.61.20:8080

    python3 ttx_logbook.py --out P200.tti       # just write the file
    python3 ttx_logbook.py --demo --out P200.tti  # made-up rows, no database

The columns are found by name, so the usual ADIF names work: call,
qso_date, time_on, country (or dxcc_country, name).
"""
import argparse
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402
import lynxfax_net  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39
LINKS = [0x200, 0x300, 0x100, 0x100, 0x100, 0x8FF]
FASTEXT = teletext.fastext("Logbook", "Watch", "", "Index")
ROWS = 15                                    # stations on the page


def pick(row, *names):
    for n in names:
        for k in row:
            if k.lower() == n:
                return row[k]
    return None


def as_date(v):
    """10/12: day and month."""
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime("%d/%m")
    s = str(v or "")
    if len(s) == 8 and s.isdigit():               # ADIF: YYYYMMDD
        return f"{s[6:8]}/{s[4:6]}"
    return s[:5]


def first_name(v):
    n = (str(v or "").strip().split() or [""])[0]
    if n.isupper() or n.islower():               # JUSTIN, justin: Justin; Pierre-Antoine as it is
        n = n.title()
    return n


def grid(v):
    """JO01aj, however it was logged."""
    g = str(v or "").strip()[:6]
    return g[:2].upper() + g[2:4] + g[4:6].lower()


def as_time(v):
    if isinstance(v, datetime.timedelta):          # MariaDB TIME
        m = int(v.total_seconds()) // 60
        return f"{m // 60 % 24:02d}{m % 60:02d}"
    if isinstance(v, (datetime.time, datetime.datetime)):
        return v.strftime("%H%M")
    return str(v or "").replace(":", "")[:4]


def fetch(a):
    import pymysql
    db = pymysql.connect(unix_socket=a.db_socket, user=a.db_user,
                         password=os.environ.get("LOGBOOK_DB_PASSWORD", ""),
                         database=a.db_name, cursorclass=pymysql.cursors.DictCursor)
    with db.cursor() as c:
        c.execute(f"SELECT * FROM {a.table} ORDER BY qso_date DESC, time_on DESC LIMIT %s",
                  (ROWS,))
        rows = c.fetchall()
        c.execute(f"SELECT COUNT(*) AS n, COUNT(DISTINCT `call`) AS s FROM {a.table}")
        totals = c.fetchone()
    db.close()
    return rows, totals["n"], totals["s"]


# -- QRZ ----------------------------------------------------------------------

QRZ_API = "https://logbook.qrz.com/api"
QRZ_AGENT = "LynxFax/1.0 (G8YTZ)"          # QRZ asks programs to say who they are
QRZ_PAGE = 250                             # QSOs a request
FULL_EVERY_S = 3600                        # a whole fresh copy each hour (edits)


def adif_records(text):
    """ADIF to [{field: value}], field names lower case."""
    recs, cur = [], {}
    for m in re.finditer(r"<([A-Za-z0-9_]+)(?::(\d+)(?::[A-Za-z])?)?>", text):
        name = m.group(1).lower()
        if name == "eor":
            if cur:
                recs.append(cur)
            cur = {}
        elif name == "eoh":
            cur = {}
        elif m.group(2):
            n = int(m.group(2))
            cur[name] = text[m.end():m.end() + n]
    return recs


def qrz_status(key):
    """(QSOs the logbook holds now, its callsign), from ACTION=STATUS;
    None for either it does not give."""
    body = urllib.parse.urlencode({"KEY": key, "ACTION": "STATUS"}).encode()
    req = urllib.request.Request(QRZ_API, data=body, headers={"User-Agent": QRZ_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = urllib.parse.unquote_plus(lynxfax_net.read(r).decode("utf-8", "replace"))
    except Exception:
        return None, None
    m = re.search(r"(?:^|[&\s=])COUNT=(\d+)", raw)
    c = re.search(r"(?:^|[&\s=])CALLSIGN=([A-Za-z0-9/]+)", raw)
    return (int(m.group(1)) if m else None), (c.group(1).upper() if c else None)


def qrz_count(key):
    return qrz_status(key)[0]


def qrz_request(key, option):
    body = urllib.parse.urlencode({"KEY": key, "ACTION": "FETCH", "OPTION": option}).encode()
    req = urllib.request.Request(QRZ_API, data=body, headers={"User-Agent": QRZ_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = lynxfax_net.read(r).decode("utf-8", "replace")
    # name=value pairs; the ADIF inside is HTML-escaped, so split only where
    # the next upper-case NAME= starts.
    fields = {}
    for part in re.split(r"&(?=[A-Z_]+=)", raw):
        k, _, v = part.partition("=")
        fields[k] = v
    result = fields.get("RESULT", "")
    if result != "OK":
        reason = urllib.parse.unquote_plus(fields.get("REASON", raw[:200]))
        if fields.get("COUNT", "") == "0" or "no log entries" in reason.lower():
            return []
        raise RuntimeError(f"QRZ: {result} {reason}")
    return adif_records(html.unescape(urllib.parse.unquote_plus(fields.get("ADIF", ""))))


def qrz_fetch(a):
    key = os.environ.get("QRZ_LOGBOOK_KEY", "").strip()
    if not key and os.path.exists(a.key_file):
        key = open(a.key_file).read().strip()
    if not key:
        raise SystemExit(f"no QRZ logbook key: put it in {a.key_file} or QRZ_LOGBOOK_KEY")
    try:
        state = json.load(open(a.state))
    except (OSError, ValueError):
        state = {}
    qsos = state.get("qsos", {})
    if state.get("v") != 4:                      # kept fields changed (frequencies)
        state["full"], state["v"] = 0, 4
    if time.time() - state.get("full", 0) > FULL_EVERY_S:
        qsos, state["full"] = {}, time.time()
    # The key decides the logbook, not the callsign on the card: a key
    # from another repeater's book put GB3JT's log on GB3OO (10 Dec 2026).
    n, book = qrz_status(key)
    want = a.station.upper()
    if book and want and book != want:
        raise SystemExit(f"this key opens {book}'s logbook, not {want}'s: "
                         f"use {want}'s own key (QRZ, Logbook, Settings)")
    qsos = _fetch_after(key, qsos)
    seen = {str(r.get("station_callsign", "")).upper() for r in qsos.values()} - {""}
    if not book and want and seen and want not in seen:
        raise SystemExit(f"this key opens {'/'.join(sorted(seen))}'s logbook, not {want}'s: "
                         f"use {want}'s own key (QRZ, Logbook, Settings)")
    # Deleted QSOs: QRZ's count is below what is kept, so start again.
    if n is not None and n != len(qsos):
        qsos, state["full"] = _fetch_after(key, {}), time.time()
    state["qsos"] = qsos
    rows = sorted(qsos.values(), key=lambda r: (r["qso_date"], r["time_on"]), reverse=True)
    return rows, len(rows), len({r["call"].upper() for r in rows}), state


def _fetch_after(key, qsos):
    """Adds the QSOs logged after the newest one kept."""
    qsos = dict(qsos)
    after = max((int(k) for k in qsos), default=0)
    for _ in range(200):                         # 50,000 QSOs at most
        got = qrz_request(key, f"MAX:{QRZ_PAGE},AFTERLOGID:{after}")
        for r in got:
            lid = r.get("app_qrzlog_logid")
            if lid and lid.isdigit():
                qsos[lid] = {k: r.get(k, "") for k in
                             ("call", "qso_date", "time_on", "name", "gridsquare", "country",
                              "band", "mode", "station_callsign", "freq", "freq_rx")}
        ids = [int(r["app_qrzlog_logid"]) for r in got
               if r.get("app_qrzlog_logid", "").isdigit()]
        if len(got) < QRZ_PAGE or not ids or max(ids) <= after:
            break
        after = max(ids)
    return qsos


def demo():
    today = datetime.date.today()
    calls = [("G4XAT", "England"), ("ON4VVV", "Belgium"), ("F4ABC", "France"),
             ("G8YTZ", "England"), ("M0XYZ", "England")]
    rows = [{"call": c, "qso_date": today - datetime.timedelta(days=i),
             "time_on": datetime.timedelta(hours=19, minutes=5 * i), "country": k,
             "name": n, "gridsquare": g}
            for i, ((c, k), n, g) in enumerate(zip(calls, ("Gareth", "Frans", "Pierre", "Justin", "Sam"),
                                                   ("JO01lc", "JO10fx", "JN19ab", "JO01aj", "IO91wm")))]
    return rows, 400, 120


def page(rows, total, stations, footer=" Full log: gb3oo.co.uk/logbook", station="GB3OO"):
    p = {1: BLUE + NEWBG + YELLOW + DOUBLE + f" {station.upper()} LOGBOOK"[:30],
         3: BLUE + NEWBG + WHITE + f" {total} contacts, {stations} stations",
         4: RULE,
         5: CYAN + "Date  UTC  Name          Call   Grid"}
    p[2] = p[1]
    # 10/12 0737 Christopher  G8YTZ  JO01aj: the colour codes are the gaps (39 columns)
    for i, r in enumerate(rows[:ROWS]):
        call = str(pick(r, "call", "callsign") or "")[:6]
        name = first_name(pick(r, "name", "first_name"))[:13]
        p[6 + i] = (WHITE + f"{as_date(pick(r, 'qso_date', 'date')):<5} "
                    + f"{as_time(pick(r, 'time_on', 'time')):<4}"
                    + CYAN + f"{name:<13}" + YELLOW + f"{call:<6}"
                    + GREEN + grid(pick(r, "gridsquare", "grid", "locator")))
    p[22] = WHITE + footer[:39]
    p[24] = FASTEXT
    return p


def main():
    ap = argparse.ArgumentParser(description="GB3OO logbook as teletext page 200")
    ap.add_argument("--db-socket", default="/run/mysqld/mysqld10.sock")
    ap.add_argument("--db-user", default="gb3oo_user")
    ap.add_argument("--db-name", default="gb3oo_logbook")
    ap.add_argument("--table", default="qsos")
    ap.add_argument("--out", help="where to write the page (P200.tti; with --qrz, beside --state)")
    ap.add_argument("--post", action="append", default=[],
                    help="a Lynx-Tx to send it to, http://host:8080 (more than one is fine)")
    ap.add_argument("--demo", action="store_true", help="made-up rows, no database")
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config")
    ap.add_argument("--qrz", action="store_true", help="from the QRZ logbook, not the database")
    ap.add_argument("--station", default="GB3OO", help="whose logbook (for the page)")
    ap.add_argument("--key-file", default=os.path.join(here, "qrz_logbook_key"))
    ap.add_argument("--state", default=os.path.join(here, "qrz_logbook.json"),
                    help="the QSOs seen so far, and the page last sent")
    a = ap.parse_args()

    state = None
    footer = " Full log: gb3oo.co.uk/logbook"
    if a.demo:
        rows, total, stations = demo()
    elif a.qrz:
        rows, total, stations, state = qrz_fetch(a)
        footer = f" Full log: logbook.qrz.com/lbstat/{a.station.upper()}/"
        if len(footer) > 39:
            footer = f" Full log: QRZ.com, {a.station.upper()}"
    else:
        rows, total, stations = fetch(a)
    if not a.out:
        a.out = os.path.join(os.path.dirname(a.state), "qrz_P200.tti") if a.qrz else "P200.tti"
    teletext.write_tti(a.out, 0x200, page(rows, total, stations, footer, a.station), LINKS,
                       f"{a.station} logbook")
    body = open(a.out, "rb").read()
    text = body.decode("latin-1")

    def save(sent):
        if state is None:
            return
        if sent:
            state["sent"] = text
        tmp = a.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, a.state)

    if state is not None and a.post and state.get("sent") == text:
        save(False)
        print(f"{time.strftime('%H:%M')} {total} QSOs, no change")
        return
    print(f"wrote {a.out}: {len(rows[:ROWS])} stations")
    failed = 0
    for url in a.post:
        try:
            req = urllib.request.Request(url.rstrip("/") + "/api/teletext/page/P200",
                                         data=body, method="POST",
                                         headers={"Content-Type": "text/plain"})
            urllib.request.urlopen(req, timeout=10).read()
            print(f"sent to {url}")
        except Exception as e:                    # one ROCK off must not stop the rest
            print(f"{url}: {e}", file=sys.stderr)
            failed += 1
    # Only a page that went to a Lynx-Tx counts as sent: a run with no
    # --post (TropoSpot's look at the logbook) must not stop the next run
    # that does post from sending it (GB3OO, 21 Dec 2026).
    save(bool(a.post) and not failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
