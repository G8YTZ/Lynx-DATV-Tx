#!/usr/bin/env python3
# Copyright (C) 2026 Justin, G8YTZ / EI3IOB
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""epg.py - the programme guide, from Bitfocus Companion's triggers or a
Lynx Deck's schedule. The EPG card chooses one; there is no falling back from
one to the other, so two schedules never mix.

A Lynx Deck (1.7 and later) serves its guide entries at /schedule/programmes,
already in the form programmes() builds below (fetch_deck). From Companion:

The repeater's playout is run by Companion triggers, so the schedule
already exists there. A trigger whose name starts with "EPG:" (or "EPG "
then the title, any case) is a programme:

    EPG: Philips PM5644 Test Card          60 minutes
    EPG: Film Night (2h)                   2 hours
    EPG: Repeater News (30m)               30 minutes

Its "time of day" events give the start and the days. The title is the
name without the marker and the length; the start is put on the minute
(a trigger at 00:00:20 is a programme at 00:00); a programme never runs
into the next one. Disabled triggers and disabled events are not
programmes. Everything else in Companion is ignored.

Companion 5.1 serves its triggers at /int/export/triggers/all, the same
address its own Export button uses. It is not a documented API, so the
full export is tried next, and if neither answers the last programmes
fetched are kept (see lynx_tx.py), never a blank guide.

The guide goes out through TSDuck's eitinject (p/f and 8 days of
schedule), which reads the XML written here and takes "now" from the
stream's own TDT (tsprio.py).

From the shell:  python3 epg.py 192.168.40.103:8000      (what it finds)
                 python3 epg.py export.companionconfig    (the same, from a file)
"""
from __future__ import annotations

import datetime
import gzip
import json
import re
import sys
import urllib.request
from xml.sax.saxutils import escape

MARK = re.compile(r"^\s*EPG(?::|\s)\s*(.+?)\s*$", re.I)
LENGTH = re.compile(r"\s*\(\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?\s*\)\s*$", re.I)
DEFAULT_MINUTES = 60
PATHS = ("/int/export/triggers/all?format=json&includeSecrets=false",
         "/int/export/full?format=json")


def fetch(address: str, timeout: float = 10.0):
    """Companion's triggers, as {id: trigger}. address: host:port."""
    base = address.strip().rstrip("/")
    if not base.startswith("http"):
        base = "http://" + base
    last = None
    for path in PATHS:
        try:
            with urllib.request.urlopen(base + path, timeout=timeout) as r:
                data = r.read()
            if data[:2] == b"\x1f\x8b":            # json-gz, Companion's default
                data = gzip.decompress(data)
            triggers = json.loads(data).get("triggers")
            if isinstance(triggers, dict):
                return triggers, path.split("?")[0]
            last = ValueError(f"{path.split('?')[0]}: no triggers in the reply")
        except Exception as e:                     # try the next way in
            last = e
    raise RuntimeError(f"Companion at {address} did not answer: {last}")


def fetch_deck(address: str, timeout: float = 10.0):
    """The programme slots from a Lynx Deck's Schedule page
    (/schedule/programmes, Lynx Deck 1.7 and later), already in the form
    programmes() builds from Companion's triggers."""
    base = address.strip().rstrip("/")
    if not base.startswith("http"):
        base = "http://" + base
    try:
        with urllib.request.urlopen(base + "/schedule/programmes", timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception as e:
        raise RuntimeError(f"Lynx Deck at {address} did not answer: {e}")
    progs = data.get("programmes") if isinstance(data, dict) else None
    if not isinstance(progs, list):
        raise RuntimeError(f"{address} is not a Lynx Deck 1.7 or later (no schedule)")
    return progs, "Lynx Deck"


def load_file(path: str) -> dict:
    data = open(path, "rb").read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return json.loads(data).get("triggers") or {}


def title_and_minutes(name: str):
    """'EPG: Film Night (2h)' -> ('Film Night', 120); not a programme -> None."""
    m = MARK.match(name or "")
    if not m:
        return None
    title, minutes = m.group(1), None
    lm = LENGTH.search(title)
    if lm and (lm.group(1) or lm.group(2)):
        minutes = int(lm.group(1) or 0) * 60 + int(lm.group(2) or 0)
        title = title[:lm.start()].rstrip()
    return (title, minutes) if title else None


def programmes(triggers: dict) -> list:
    """Every enabled programme slot: title, minutes (None = default),
    hh, mm and the days (0 = Sunday, Companion's numbering)."""
    out = []
    for tid, t in (triggers or {}).items():
        opts = t.get("options") or {}
        if not opts.get("enabled", True):
            continue
        tm = title_and_minutes(opts.get("name", ""))
        if not tm:
            continue
        for ev in t.get("events") or []:
            if ev.get("type") != "timeofday" or not ev.get("enabled", True):
                continue
            o = ev.get("options") or {}
            t = o.get("time", "")
            try:
                if isinstance(t, (int, float)):        # Companion also stores seconds
                    hh, mm = int(t) // 3600 % 24, int(t) // 60 % 60   # since midnight
                else:
                    hh, mm = (int(x) for x in str(t).split(":")[:2])
            except ValueError:
                continue
            days = sorted({int(d) for d in (o.get("days") or []) if 0 <= int(d) <= 6})
            if days:
                out.append({"title": tm[0], "minutes": tm[1], "hh": hh, "mm": mm,
                            "days": days, "trigger": tid})
    out.sort(key=lambda p: (p["hh"], p["mm"], p["title"]))
    return out


def event_end(e: dict) -> datetime.datetime:
    return e["start"] + datetime.timedelta(
        seconds=e["seconds"] if "seconds" in e else e["minutes"] * 60)


def set_end(e: dict, end: datetime.datetime):
    """The event's length, to the second; minutes, rounded up, for showing."""
    e["seconds"] = max(0, int((end - e["start"]).total_seconds()))
    e["minutes"] = -(-e["seconds"] // 60)


def schedule(progs: list, tz, now: datetime.datetime, days: int = 8) -> list:
    """The events from the one running now to `days` ahead: start (UTC),
    seconds, minutes, title, id. Local times through tz, so BST is right on
    both sides of a change.

    A Lynx Deck (1.11 and later) gives the start's seconds ("ss") and the
    length in seconds, so a receiver's now and next changes on the clip's
    first frame (Justin, 29 Dec 2026: the pop-up came up to a minute early);
    Companion and an older Deck give minutes only, as before."""
    utc = datetime.timezone.utc
    today = now.astimezone(tz).date()
    starts = []
    for n in range(-1, days + 1):
        d = today + datetime.timedelta(days=n)
        js_day = (d.weekday() + 1) % 7               # Python Monday 0 -> JS Sunday 0
        for p in progs:
            if js_day in p["days"]:
                local = datetime.datetime(d.year, d.month, d.day, p["hh"], p["mm"],
                                          int(p.get("ss") or 0), tzinfo=tz)
                starts.append((local.astimezone(utc), p))
    starts.sort(key=lambda s: s[0])
    events = []
    in_minute = {}                       # programmes already starting in that minute
    horizon = now + datetime.timedelta(days=days)
    for i, (start, p) in enumerate(starts):
        nth = in_minute.get(event_id(start), 0)
        in_minute[event_id(start)] = nth + 1
        end = start + datetime.timedelta(
            seconds=p.get("seconds") or (p["minutes"] or DEFAULT_MINUTES) * 60)
        if i + 1 < len(starts) and starts[i + 1][0] < end:
            end = starts[i + 1][0]                   # never into the next one
        if end <= now or start >= horizon or end <= start:
            continue
        e = {"start": start, "title": p["title"], "id": event_id(start, nth)}
        set_end(e, end)
        events.append(e)
    return events


def event_id(start: datetime.datetime, nth: int = 0) -> int:
    """Stable for the same slot, unique within the 8 days (minutes, mod 65536:
    repeats every 45 days). nth: a second or later programme starting in the
    same minute, put 11 days on, past the 8 the guide holds (3 is the Media
    player's clip in a gap: a programme can start later in that minute)."""
    return (int(start.timestamp() // 60) + 16000 * nth) % 0xFFFF + 1


def media_title(name: str) -> str:
    """A clip's guide title: its file name without the extension, underscores
    as spaces ("GB3JT_5.1_Surround_Test.mp4" -> "GB3JT 5.1 Surround Test")."""
    stem = name.rsplit("/", 1)[-1]
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    return " ".join(stem.replace("_", " ").split()) or "Media player"


def length_text(seconds: float) -> str:
    s = int(round(seconds or 0))
    if s <= 0:
        return "From the media player"
    h, rest = divmod(s, 3600)
    m, sec = divmod(rest, 60)
    if h:
        n = f"{h} h {m} min"
    elif m:
        n = f"{m} min {sec} s" if sec else f"{m} min"
    else:
        n = f"{sec} s"
    return f"From the media player, {n}, repeating"


def with_media(events: list, media, now: datetime.datetime, gap=None):
    """Programme 1's guide while the Media player is on air (Justin, 9 Dec
    2026): the slot running now becomes the clip, from when it went on air to
    the slot's end, and every slot after it names the clip too (it repeats
    until someone cuts back); the schedule returns on the cut back. eitinject keeps
    every event it has been given and replaces one only by its event id (an
    overlapping event with a new id is simply added; tested with TSDuck
    3.43), so the slot keeps its own id while it carries the clip, and the
    schedule's next write puts it back.

    With nothing scheduled now, the clip gets an event of its own in the gap,
    id from its start, to the next programme (or six hours, extended as it
    runs). gap is that event, kept by the caller: once the clip is off air it
    is ended at the next minute (no event can be taken away, only replaced),
    and it ends where a programme starts.

    media: {"title", "text", "since"} or None. Returns (events, gap)."""
    out = [dict(e) for e in events]
    minute = now.replace(second=0, microsecond=0)
    nxt = min((e["start"] for e in out if e["start"] > now), default=None)
    if gap:
        gap = dict(gap)
        end = gap["end"]
        if not media:
            end = min(end, minute + datetime.timedelta(minutes=1))
        if nxt:
            end = min(end, nxt)
        gap["end"] = end
    current = None
    for e in out:
        end = event_end(e)
        if e["start"] <= now < end:
            current = (e, end)
            break
    if media:
        since = media["since"].replace(second=0, microsecond=0)
        if current:
            e, end = current
            start = max(e["start"], min(since, minute))
            e.update(id=e.get("id") or event_id(e["start"]), start=start, title=media["title"],
                     text=media.get("text", ""))
            set_end(e, end)
            if gap and gap["end"] > e["start"]:
                gap["end"] = e["start"]
        else:
            if not gap or gap.get("title") != media["title"] or gap["end"] <= now:
                gap = {"id": event_id(min(since, minute), 3), "start": min(since, minute)}
            gap.update(title=media["title"], text=media.get("text", ""),
                       end=nxt or minute.replace(minute=0) + datetime.timedelta(hours=6))
        # The whole guide follows the clip (Justin, 9 Dec 2026): it repeats until
        # someone cuts back, so every scheduled programme ahead would be a promise
        # the air does not keep. Each slot keeps its own event id, so the
        # schedule's next write, once the clip is off air, puts them all back.
        after = current[1] if current else gap["end"]
        for e in out:
            if e["start"] >= after:
                e.update(id=e.get("id") or event_id(e["start"]), title=media["title"],
                         text="Continues on the media player")
    if gap and gap["end"] > now and gap["end"] > gap["start"]:
        e = {"id": gap["id"], "start": gap["start"], "title": gap["title"],
             "text": gap.get("text", "")}
        set_end(e, gap["end"])
        out.append(e)
        out.sort(key=lambda e: e["start"])
    else:
        gap = None
    return out, gap


def station_title(callsign: str, name: str = "") -> str:
    """The guide's title for the station on air: "G4ABC Dave"."""
    return " ".join(w for w in (callsign.strip().upper(), name.strip()) if w)


STATION_RUN_MIN = 5            # an open station runs to this far ahead, extended each minute


def station_id(start: datetime.datetime, used) -> int:
    """A new event id for a station segment: from its start to the second,
    never one already in use (the schedule's are by the minute)."""
    i = int(start.timestamp()) % 0xFFFF + 1
    while i in used:
        i = i % 0xFFFF + 1
    return i


STATION_LEAD_S = 5             # a change takes effect this far ahead (see with_stations)


def with_stations(events: list, segments: list, now: datetime.datetime, gone: dict) -> list:
    """The stations on the repeater, as programmes of their own (Justin, 21
    Dec 2026: as the BBC runs live sport into extra time; Accurate Recording
    style). Each station is a segment, {"id", "resume_id", "start", "end"
    (None while on air), "title", "text"}, with an event id of its own, so a
    receiver sees each new callsign as a new programme, not the old slot
    renamed (the first try reused the slot's id, and the Zgemma kept the
    old title and time).

    An open segment runs to STATION_RUN_MIN minutes ahead, moved on each
    minute and marked running, as a programme in extra time is. What it
    covers of the schedule is cut out: the part of a slot before it keeps the
    slot's id, the part after it the segment's resume_id; a slot due to
    start while it is still on starts after it instead (same id, same end),
    so Next is what follows.

    eitinject only ever replaces an event by its id, and drops an event that
    has already ended as it loads it ("obsolete"), keeping the version it
    had. So every change is dated a little ahead (STATION_LEAD_S, set by the
    caller in the segments' times): a station ended "now" was dropped, its
    old version ran on for up to 5 minutes, and the Zgemma showed the old
    callsign that long (GB3JT, 21 Dec 2026). An event no longer wanted is
    sent once with no length at a time just ahead, kept in gone (id: time)
    so it is never moved again, and eitinject lets it go when that passes.
    gone is the caller's, updated here."""
    minute = now.replace(second=0, microsecond=0)
    run_to = minute + datetime.timedelta(minutes=STATION_RUN_MIN)
    ahead = now + datetime.timedelta(seconds=STATION_LEAD_S)
    spans = [(sg["start"], sg["end"] if sg["end"] is not None else max(run_to, sg["start"]), sg)
             for sg in segments]
    out = []

    def secs(a, b):
        return max(0, int((b - a).total_seconds()))

    for e in events:
        eid = e.get("id") or event_id(e["start"])
        start = e["start"]
        end = event_end(e)
        for a, b, sg in spans:
            if sg["end"] is None and a <= start < b:
                start = min(b, end)          # due while a station is on: after it
        pieces = [(start, end, eid)]
        for a, b, sg in spans:
            nxt = []
            for p, q, i in pieces:
                if b <= p or a >= q:
                    nxt.append((p, q, i))
                    continue
                if p < a:
                    nxt.append((p, a, i))
                if b < q:
                    nxt.append((b, q, sg["resume_id"]))
            pieces = nxt
        pieces = [(p, q, i) for p, q, i in pieces if q > p]
        for p, q, i in pieces:
            gone.pop(i, None)
            out.append(dict(e, id=i, start=p, seconds=secs(p, q)))
        if not any(i == eid for _p, _q, i in pieces):
            out.append(dict(e, id=eid, start=gone.setdefault(eid, ahead), seconds=0))
    given = {e["id"] for e in out}
    for a, b, sg in spans:
        if b <= a:                            # replaced before it began: let go
            out.append({"id": sg["id"], "start": gone.setdefault(sg["id"], ahead),
                        "title": sg["title"], "text": "", "seconds": 0})
        else:
            gone.pop(sg["id"], None)
            out.append({"id": sg["id"], "start": a, "title": sg["title"], "text": sg.get("text", ""),
                        "seconds": secs(a, b),
                        "running": "running" if sg["end"] is None else "not-running"})
        if sg["resume_id"] not in given:      # nothing after it now: let go
            out.append({"id": sg["resume_id"], "start": gone.setdefault(sg["resume_id"], ahead),
                        "title": sg["title"], "text": "", "seconds": 0})
    # Forget what has passed: eitinject has let it go.
    for i, t in list(gone.items()):
        if t < now - datetime.timedelta(hours=1):
            del gone[i]
    out.sort(key=lambda e: (e["start"], e.get("seconds", e.get("minutes", 0) * 60)))
    return out


def eit_xml(events: list, service_id: int, ts_id: int, onid: int) -> str:
    """TSDuck XML for eitinject: one EIT holding every event. eitinject
    reorganises them into p/f and schedule itself."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<tsduck>",
             f'  <EIT type="0" version="0" current="true" actual="true" '
             f'service_id="{service_id}" transport_stream_id="{ts_id}" '
             f'original_network_id="{onid}" last_table_id="0x50">']
    for e in events:
        sec = e["seconds"] if "seconds" in e else e["minutes"] * 60
        h, rest = divmod(int(sec), 3600)
        m, sc = divmod(rest, 60)
        lines += [f'    <event event_id="{e.get("id") or event_id(e["start"])}" '
                  f'start_time="{e["start"]:%Y-%m-%d %H:%M:%S}" duration="{h:02d}:{m:02d}:{sc:02d}" '
                  f'running_status="{e.get("running", "undefined")}" CA_mode="false">',
                  '      <short_event_descriptor language_code="eng">',
                  f'        <event_name>{escape(e["title"])}</event_name>',
                  f'        <text>{escape(e.get("text", ""))}</text>',
                  "      </short_event_descriptor>",
                  "    </event>"]
    lines += ["  </EIT>", "</tsduck>", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    import zoneinfo
    src = sys.argv[1] if len(sys.argv) > 1 else ""
    trig = load_file(src) if src.endswith(".companionconfig") or src.endswith(".json") \
        else fetch(src)[0]
    progs = programmes(trig)
    print(f"{len(progs)} programme slots from {len(trig)} triggers")
    now = datetime.datetime.now(datetime.timezone.utc)
    tz = zoneinfo.ZoneInfo("Europe/London")
    for e in schedule(progs, tz, now, days=1)[:30]:
        print(f"  {e['start'].astimezone(tz):%a %H:%M:%S}  {e['minutes']:3d} min  {e['title']}")
