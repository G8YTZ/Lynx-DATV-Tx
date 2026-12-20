#!/usr/bin/env python3
"""Puts a repeater's new QRZ logbook contacts on TropoSpot's live map.

TropoSpot (tropospot.m0cke.co.uk, by M0CKE) shows VHF/UHF/microwave and
ATV activity on a map. This reads the QSOs that ttx_logbook.py --qrz has
already fetched from QRZ (config/qrz_logbook.json), so QRZ is asked only
once, and reports each new one to TropoSpot under the repeater's own
TropoSpot account. A contact is sent once: the log ids sent are kept in
config/tropospot.json.

It runs on its own from cron, never inside Lynx-Tx, so if the internet
or TropoSpot is down nothing on air changes: this run prints why and
exits, and the next run sends what was missed (if still recent).

The account's password goes in config/tropospot_password (or
TROPOSPOT_PASSWORD), never in the repo. The account must be approved.

    */5 * * * *  cd ~/lynx-tx && python3 tools/ttx_logbook.py --qrz --station GB3OO \\
                 --post http://127.0.0.1:8080 >> /tmp/ttx_logbook.log 2>&1; \\
                 python3 tools/tropospot.py --call GB3OO >> /tmp/tropospot.log 2>&1

    python3 tools/tropospot.py --call GB3OO --dry-run   # show what would be sent
"""
import argparse
import datetime
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

SITE = "https://tropospot.m0cke.co.uk"
TIMEOUT_S = 10
AGENT = "LynxTx-TropoSpot/1.0 (G8YTZ)"

# TropoSpot's bands, keyed by the ADIF band names QRZ gives.
BANDS = {"6m": "50 MHz", "4m": "70 MHz", "2m": "144 MHz", "70cm": "432 MHz",
         "23cm": "1296 MHz", "13cm": "2320 MHz", "9cm": "3400 MHz", "6cm": "5760 MHz",
         "3cm": "10 GHz", "1.25cm": "24 GHz", "6mm": "47 GHz", "4mm": "76 GHz"}
MODES = ("DATV", "ATV", "SSB", "CW", "FM", "FT8", "Q65", "Other")
KINDS = ("QSO", "Reception", "Beacon")
# A real callsign: prefix, a digit, a suffix ending in a letter, maybe /P.
# Keeps out test entries such as SERVICE01 and MYCALL.
CALLSIGN = re.compile(r"^([A-Z0-9]{1,4}/)?[A-Z0-9]{1,3}[0-9][A-Z0-9]{0,3}[A-Z](/[A-Z0-9]{1,4})?$")


def mode_of(adif_mode):
    m = str(adif_mode or "").upper()
    if m in MODES:
        return m
    if "DVB" in m or "DATV" in m or m in ("DTV", "DIGITALVOICE") or not m:
        return "DATV"
    return "Other"


def when(r):
    """The QSO's start as a UTC timestamp, or None."""
    try:
        d, t = str(r.get("qso_date", "")), str(r.get("time_on", "")).ljust(4, "0")
        dt = datetime.datetime.strptime(d + t[:4], "%Y%m%d%H%M")
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


class TropoSpot:
    def __init__(self, site):
        self.site = site.rstrip("/")
        self.web = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def api(self, path, data=None):
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(f"{self.site}/api/{path}", data=body,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": AGENT})
        try:
            with self.web.open(req, timeout=TIMEOUT_S) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:      # the site says why in "error"
            try:
                why = json.loads(e.read()).get("error")
            except ValueError:
                why = None
            raise RuntimeError(f"{path}: {why or e}") from None


def main():
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config")
    ap = argparse.ArgumentParser(description="new QRZ logbook contacts to TropoSpot")
    ap.add_argument("--call", required=True, help="the TropoSpot account (the repeater's call)")
    ap.add_argument("--password-file", default=os.path.join(here, "tropospot_password"))
    ap.add_argument("--logbook", default=os.path.join(here, "qrz_logbook.json"),
                    help="what ttx_logbook.py --qrz keeps")
    ap.add_argument("--state", default=os.path.join(here, "tropospot.json"),
                    help="the log ids already sent")
    ap.add_argument("--kind", default="Reception", choices=KINDS)
    ap.add_argument("--max-age-h", type=float, default=24,
                    help="older contacts are not sent (the map keeps 24 h)")
    ap.add_argument("--site", default=SITE)
    ap.add_argument("--dry-run", action="store_true", help="print, send nothing")
    a = ap.parse_args()
    stamp = time.strftime("%H:%M")

    try:
        qsos = json.load(open(a.logbook)).get("qsos", {})
    except (OSError, ValueError) as e:
        sys.exit(f"{stamp} no logbook yet ({e}): run ttx_logbook.py --qrz first")
    # Spots are drawn from the account's own locator, so another
    # repeater's logbook would put its contacts in the wrong place.
    books = {str(r.get("station_callsign", "")).upper() for r in qsos.values()} - {""}
    if books and a.call.upper() not in books:
        sys.exit(f"{stamp} this logbook is {'/'.join(sorted(books))}'s, not {a.call.upper()}'s: "
                 f"use --call {sorted(books)[0]} or that repeater's logbook")
    try:
        state = json.load(open(a.state))
    except (OSError, ValueError):
        state = {}
    sent = set(state.get("sent", []))

    oldest = time.time() - a.max_age_h * 3600
    new = []
    for lid, r in qsos.items():
        t = when(r)
        if lid in sent or t is None or t < oldest or not r.get("call"):
            continue
        call = str(r["call"]).upper()
        own = {a.call.upper(), str(r.get("station_callsign", "")).upper()}
        if call in own or not CALLSIGN.match(call):
            sent.add(lid)                        # the repeater itself, or a test entry
            continue
        band = BANDS.get(str(r.get("band", "")).lower())
        if not band:
            print(f"{stamp} {r['call']}: band {r.get('band')!r} is not on TropoSpot, skipped")
            sent.add(lid)
            continue
        new.append((t, lid, {"target": r["call"].upper(), "locator": r.get("gridsquare", ""),
                             "band": band, "mode": mode_of(r.get("mode")),
                             "kind": a.kind, "signal": ""}))
    new.sort()

    def save():
        # Only ids still in the logbook are worth keeping.
        state["sent"] = sorted(sent & set(qsos))
        tmp = a.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, a.state)

    if not new:
        if not a.dry_run:
            save()
        print(f"{stamp} nothing new")
        return
    if a.dry_run:
        for _, lid, rep in new:
            print(f"would send {lid}: {rep}")
        return

    password = os.environ.get("TROPOSPOT_PASSWORD", "").strip()
    if not password and os.path.exists(a.password_file):
        password = open(a.password_file).read().strip()
    if not password:
        sys.exit(f"no TropoSpot password: put it in {a.password_file} or TROPOSPOT_PASSWORD")

    site = TropoSpot(a.site)
    try:
        site.api("login", {"call": a.call.upper(), "password": password})
    except Exception as e:                       # offline, or the site is down
        save()
        sys.exit(f"{stamp} TropoSpot not reached, will try again next run: {e}")
    failed = 0
    for _, lid, rep in new:
        try:
            site.api("report", rep)
            sent.add(lid)
            print(f"{stamp} sent {rep['target']} {rep['locator']} {rep['band']}")
        except Exception as e:
            print(f"{stamp} {rep['target']}: {e}", file=sys.stderr)
            failed += 1
    save()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
