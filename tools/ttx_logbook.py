#!/usr/bin/env python3
"""Teletext page 200: the latest stations in the GB3OO logbook.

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
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NEWBG = "\x0d", "\x1d"
RULE = "\x14" + "," * 39
LINKS = [0x200, 0x300, 0x100, 0x100, 0x100, 0x8FF]
FASTEXT = (RED + "Logbook   " + GREEN + "Watch    " + YELLOW + "         "
           + CYAN + "Index")
ROWS = 15                                    # stations on the page


def pick(row, *names):
    for n in names:
        for k in row:
            if k.lower() == n:
                return row[k]
    return None


def as_date(v):
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime("%d %b")
    s = str(v or "")
    if len(s) == 8 and s.isdigit():               # ADIF: YYYYMMDD
        return datetime.date(int(s[:4]), int(s[4:6]), int(s[6:])).strftime("%d %b")
    return s[:6]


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


def demo():
    today = datetime.date.today()
    calls = [("G4XAT", "England"), ("ON4VVV", "Belgium"), ("F4ABC", "France"),
             ("G8YTZ", "England"), ("M0XYZ", "England")]
    rows = [{"call": c, "qso_date": today - datetime.timedelta(days=i),
             "time_on": datetime.timedelta(hours=19, minutes=5 * i), "country": k}
            for i, (c, k) in enumerate(calls)]
    return rows, 400, 120


def page(rows, total, stations):
    p = {1: BLUE + NEWBG + YELLOW + DOUBLE + " LOGBOOK",
         3: BLUE + NEWBG + WHITE + f" {total} contacts, {stations} stations",
         4: RULE,
         5: CYAN + "Date   UTC   Callsign   Country"}
    p[2] = p[1]
    for i, r in enumerate(rows[:ROWS]):
        call = str(pick(r, "call", "callsign") or "")[:10]
        country = str(pick(r, "country", "dxcc_country", "name") or "")[:14]
        p[6 + i] = (WHITE + f"{as_date(pick(r, 'qso_date', 'date')):<6} "
                    + f"{as_time(pick(r, 'time_on', 'time')):<4} "
                    + YELLOW + f"{call:<10}" + GREEN + country)
    p[22] = WHITE + " Full log: gb3oo.co.uk/logbook"
    p[24] = FASTEXT
    return p


def main():
    ap = argparse.ArgumentParser(description="GB3OO logbook as teletext page 200")
    ap.add_argument("--db-socket", default="/run/mysqld/mysqld10.sock")
    ap.add_argument("--db-user", default="gb3oo_user")
    ap.add_argument("--db-name", default="gb3oo_logbook")
    ap.add_argument("--table", default="qsos")
    ap.add_argument("--out", default="P200.tti", help="where to write the page")
    ap.add_argument("--post", action="append", default=[],
                    help="a Lynx-Tx to send it to, http://host:8080 (more than one is fine)")
    ap.add_argument("--demo", action="store_true", help="made-up rows, no database")
    a = ap.parse_args()

    rows, total, stations = demo() if a.demo else fetch(a)
    teletext.write_tti(a.out, 0x200, page(rows, total, stations), LINKS, "GB3OO logbook")
    print(f"wrote {a.out}: {len(rows[:ROWS])} stations")
    body = open(a.out, "rb").read()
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
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
