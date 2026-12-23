#!/usr/bin/env python3
"""Puts a repeater's new QRZ logbook contacts on TropoSpot's live map.

TropoSpot (tropospot.m0cke.co.uk, by M0CKE) shows VHF/UHF/microwave and
ATV activity on a map. This reads the QSOs that ttx_logbook.py --qrz has
already fetched from QRZ (config/qrz_logbook.json), so QRZ is asked only
once, and reports each new one to TropoSpot as heard by the repeater. A
contact is sent once: the log ids sent are kept in config/tropospot.json.

With a repeater API key (from M0CKE, in config/tropospot_key or
TROPOSPOT_API_KEY) it uses TropoSpot's repeater API: the path runs from
the station to the repeater, on the repeater's real input frequency, at
the time in the log. --input-mhz gives the input, or inputs; the input
in the contact's band is the one reported, never the output. Without a
key it signs in to the repeater's TropoSpot account with a password, as
before, and the map shows only the band.

It runs on its own from cron, never inside Lynx-Tx, so if the internet
or TropoSpot is down nothing on air changes: this run prints why and
exits, and the next run sends what was missed (if still recent).

The key and the password stay in config/, never in the repo. An account
used with a password must be approved.

    */5 * * * *  cd ~/lynx-tx && python3 tools/ttx_logbook.py --qrz --station GB3OO \\
                 --post http://127.0.0.1:8080 >> /tmp/ttx_logbook.log 2>&1; \\
                 python3 tools/tropospot.py --call GB3OO --input-mhz 437 >> /tmp/tropospot.log 2>&1

    python3 tools/tropospot.py --call GB3OO --input-mhz 437 --dry-run      # show, send nothing
    python3 tools/tropospot.py --call GB3OO --input-mhz 437 --resend-last  # the last one again,
                                                   # to see TropoSpot refuse the duplicate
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
# The same bands' edges in MHz, to match a contact to a repeater input.
BAND_MHZ = {"6m": (50, 54), "4m": (69.9, 71), "2m": (144, 148), "70cm": (420, 450),
            "23cm": (1240, 1325), "13cm": (2300, 2450), "9cm": (3300, 3500),
            "6cm": (5650, 5925), "3cm": (10000, 10500), "1.25cm": (24000, 24250),
            "6mm": (47000, 47200), "4mm": (75500, 81500)}
LOCATOR = re.compile(r"^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$")
MAX_A_RUN = 50                       # the API takes 60 a minute; the rest go next run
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
        d, t = str(r.get("qso_date", "")), str(r.get("time_on", "")).ljust(6, "0")
        dt = datetime.datetime.strptime(d + t[:6], "%Y%m%d%H%M%S")
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def inputs(text):
    """'437, 146.5' to [437.0, 146.5]: the repeater's inputs in MHz."""
    out = []
    for part in re.split(r"[,;\s]+", str(text or "").strip()):
        if part:
            f = float(part)
            if not 30 <= f <= 100000:
                raise ValueError(f"{part} MHz is not an input frequency")
            out.append(f)
    return out


def input_hz(r, freqs):
    """The input this contact came in on, in Hz: the one in the contact's
    band. With two in a band, the one nearest the frequency logged. None
    if the repeater has no input there, so a contact logged on the output
    band is held back rather than put on the map on a wrong frequency."""
    lo, hi = BAND_MHZ.get(str(r.get("band", "")).lower(), (0, 0))
    here = [f for f in freqs if lo <= f <= hi]
    for k in ("freq_rx", "freq"):                # ADIF: MHz
        try:
            logged = float(r.get(k) or 0)
        except ValueError:
            continue
        if here and lo <= logged <= hi:
            here.sort(key=lambda f: abs(f - logged))
            break
    return int(round(here[0] * 1e6)) if here else None


def api_report(call, lid, r, freqs):
    """(report, None) for the repeater API, or (None, why it cannot go)."""
    grid = str(r.get("gridsquare") or "").strip().upper()
    if not LOCATOR.match(grid):
        return None, "no locator in the log"
    hz = input_hz(r, freqs)
    if not hz:
        return None, f"logged on {r.get('band') or 'no band'}, where no input is set"
    mode = mode_of(r.get("mode"))
    if mode == "Other":                          # the API takes any mode: DMR, C4FM
        mode = str(r["mode"]).upper()
    ts = datetime.datetime.fromtimestamp(when(r), datetime.timezone.utc)
    return {"repeater": call, "station": str(r["call"]).upper(), "locator": grid,
            "frequency_hz": hz, "mode": mode,
            "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "external_id": f"qrz-{lid}"}, None


class Stop(Exception):
    """No use sending the rest this run."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):         # never carry the key to another site
        return None


class RepeaterApi:
    def __init__(self, site, call, key):
        self.url = f"{site.rstrip('/')}/api/v1/repeater/reception"
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                        "User-Agent": f"{call}-QRZ-Bridge/1.0"}
        self.web = urllib.request.build_opener(NoRedirect)

    def send(self, report):
        """(new, reply): new is False when TropoSpot already had it."""
        req = urllib.request.Request(self.url, data=json.dumps(report).encode(),
                                     headers=self.headers, method="POST")
        try:
            with self.web.open(req, timeout=TIMEOUT_S) as r:
                code, body = r.status, r.read(4096)
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read(4096)
        except OSError as e:                     # offline, or the site is down
            raise Stop(f"TropoSpot not reached, will try again next run: {e}") from None
        text = " ".join(body.decode("utf-8", "replace").split())[:200]
        try:
            j = json.loads(body)
        except ValueError:
            j = None
        j = j if isinstance(j, dict) else {}
        reply = f"{code} {text}".strip()
        if code == 409:
            return False, reply
        if 200 <= code < 300:
            if j.get("ok") is False or j.get("success") is False:
                if not j.get("duplicate"):
                    raise RuntimeError(f"TropoSpot said {reply}")
            return not (j.get("duplicate") or j.get("status") == "duplicate"), reply
        why = str(j.get("error") or j.get("message") or text)[:200]
        if code in (401, 403):
            raise Stop(f"TropoSpot refused the API key ({code}): {why}")
        if code == 429:
            raise Stop(f"TropoSpot's limit reached, the rest go next run: {why}")
        if code >= 500 or 300 <= code < 400:
            raise Stop(f"TropoSpot trouble ({code}), will try again next run: {why}")
        raise RuntimeError(f"TropoSpot refused it ({code}): {why}")


def secret(env, path):
    v = os.environ.get(env, "").strip()
    if not v and os.path.exists(path):
        v = open(path).read().strip()
    return v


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
    ap.add_argument("--key-file", default=os.path.join(here, "tropospot_key"),
                    help="the repeater API key; with one, no password is used")
    ap.add_argument("--input-mhz", default="",
                    help="the repeater's input, or inputs: 437 or '437, 146.5' (API key only)")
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
    ap.add_argument("--resend-last", action="store_true",
                    help="send the newest contact already sent once more, to test the "
                         "duplicate check (API key only)")
    a = ap.parse_args()
    stamp = time.strftime("%H:%M")
    call = a.call.upper()
    key = secret("TROPOSPOT_API_KEY", a.key_file)
    try:
        freqs = inputs(a.input_mhz)
    except ValueError as e:
        sys.exit(f"{stamp} input frequency: {e}")
    if key and not freqs:
        sys.exit(f"{stamp} give the repeater's input frequency in MHz (--input-mhz)")
    # A dry run needs no key, only the input: a repeater still waiting for
    # its key can see what it would report.
    by_api = bool(key or (a.dry_run and freqs))
    if a.resend_last and not key:
        sys.exit(f"{stamp} sending one again needs the API key")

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
    if a.resend_last:
        again = max(((when(r), lid) for lid, r in qsos.items()
                     if lid in sent and (when(r) or 0) >= oldest
                     and api_report(call, lid, r, freqs)[0]
                     and CALLSIGN.match(str(r.get("call", "")).upper())
                     and str(r["call"]).upper() != call), default=None)
        if not again:
            sys.exit(f"{stamp} no contact sent in the last {a.max_age_h:g} hours to send again")
        rep = api_report(call, again[1], qsos[again[1]], freqs)[0]
        if a.dry_run:
            print(f"would send again {json.dumps(rep)}")
            return
        try:
            fresh, reply = RepeaterApi(a.site, call, key).send(rep)
        except (Stop, RuntimeError) as e:
            sys.exit(f"{stamp} {rep['station']} sent again: {e}")
        print(f"{stamp} {rep['station']} sent again, "
              f"{'not marked as a duplicate' if fresh else 'duplicate recognised'}: {reply}")
        return

    new, held = [], []
    for lid, r in qsos.items():
        t = when(r)
        if lid in sent or t is None or t < oldest or not r.get("call"):
            continue
        them = str(r["call"]).upper()
        own = {call, str(r.get("station_callsign", "")).upper()}
        if them in own or not CALLSIGN.match(them):
            sent.add(lid)                        # the repeater itself, or a test entry
            continue
        if by_api:
            rep, why = api_report(call, lid, r, freqs)
            if rep:
                new.append((t, lid, rep))
            else:                                # not marked sent: goes once the log is put right
                held.append(f"{them} held back: {why}")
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

    also = f" ({'; '.join(held)})" if held else ""
    if not new:
        if not a.dry_run:
            save()
        print(f"{stamp} nothing new{also}")
        # With nothing waiting, a dry run still shows what a report looks like.
        last = max(((when(r), lid) for lid, r in qsos.items()
                    if a.dry_run and by_api and when(r) and api_report(call, lid, r, freqs)[0]
                    and CALLSIGN.match(str(r.get("call", "")).upper())
                    and str(r["call"]).upper() != call), default=None)
        if last:
            print("the newest contact, sent or too old to send, as an example: "
                  + json.dumps(api_report(call, last[1], qsos[last[1]], freqs)[0]))
        return
    if a.dry_run:
        for _, lid, rep in new:
            print(f"would send {lid}: {json.dumps(rep)}")
        for h in held:
            print(h)
        return

    if key:
        api, done, dup, errors = RepeaterApi(a.site, call, key), [], [], []
        for _, lid, rep in new[:MAX_A_RUN]:
            try:
                fresh, _ = api.send(rep)
                sent.add(lid)
                (done if fresh else dup).append(rep["station"])
                save()                           # a run cut short must not send it twice
            except Stop as e:
                errors.append(str(e))
                break
            except RuntimeError as e:
                errors.append(f"{rep['station']}: {e}")
        parts = []
        if done:
            parts.append(f"sent {', '.join(done)}")
        if dup:
            parts.append(f"{', '.join(dup)} already there")
        save()
        if errors:
            sys.exit(f"{stamp} {'; '.join(parts + errors)}{also}")
        print(f"{stamp} {'; '.join(parts)}{also}")
        return

    password = secret("TROPOSPOT_PASSWORD", a.password_file)
    if not password:
        sys.exit(f"no TropoSpot API key or password: put the key in {a.key_file} or TROPOSPOT_API_KEY")

    site = TropoSpot(a.site)
    try:
        site.api("login", {"call": call, "password": password})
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
