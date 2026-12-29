#!/usr/bin/env python3
"""
Lynx-Tx — a DATV transmitter you can drive from a web page.

A Radxa ROCK 5T encoding H.265 in hardware, feeding a LibreSDR running
DL1JM's firmware, with one page that owns both ends. Companion piece to
the Lynx receiver; same family, same look, opposite direction.

    ROCK 5T                                    LibreSDR
    ┌────────────────────────────────┐        ┌──────────────┐
    │ HDMI in ─┐                     │        │              │
    │          ├─ mpph265enc ─ mux ─ │─ UDP ─→│ pluto_dvb ─→ │─ RF
    │ media ───┘        ffmpeg  tsp  │  8282  │              │
    └────────────────────────────────┘        └──────────────┘

Why the chain looks like that
-----------------------------
Every stage earns its place, and each was added because the thing broke
without it:

  mpph265enc   the RK3588's hardware encoder. 4K25 HEVC at 23% of one
               core, where a Pi would be doing it in software.

  ffmpeg       remuxes to an exact constant rate, on the PIDs and with
               the IDs set in the Identity card. GStreamer's muxer
               numbers video 0x41 and chooses its own IDs; nothing
               downstream should have to live with that.

  tsp          paces the output. Without it the stream arrives in
               bursts, the modulator's buffer drains between them, and
               it fills the gaps with null packets - which is a green
               screen at the far end while every figure on both
               machines looks perfectly healthy.

The pacing is deliberately a little ABOVE the modulator's own figure.
It wants its buffer kept full; discarding a small excess is harmless,
starving it is not.

The LibreSDR's own remux
------------------------
Its firmware offers a "force compliant" mode that remuxes incoming
streams with ffmpeg on the board itself. Leave it OFF. The Zynq's
Cortex-A9 manages speed=0.549x - about half real time - so it falls
progressively behind until the input buffer overruns and the modulator
restarts. Doing the same work here costs nothing and runs at 651x.

Service information
-------------------
This end owns every table a receiver reads: PAT, PMT and SDT from
ffmpeg, the NIT (network name, delivery parameters, LCN) built here and
injected by tsp. The LibreSDR's own SDT rewrite is removed by
ensure_libre_patched(), because it hard-codes service ID 1 and cuts
names at the first space. A TV remembers a channel by the triplet
original network ID / transport stream ID / service ID - change any of
those and every viewer has to rescan, whatever the names say.

Symbol rate
-----------
Around 2 MS/s is the practical ceiling in Standard-Mode: above it the
spectrum grows notches rather than degrading gracefully, because
pluto_dvb trades oversampling for symbol rate and eventually runs out
of room. Performance-Mode raises the clock and helps, at the cost of
heat on a board that may run unattended.

Justin Cockett, G8YTZ
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import ipaddress
import math
import time
from pathlib import Path
from typing import Optional

import yaml
from xml.sax.saxutils import quoteattr
import json
from urllib.parse import unquote
import urllib.parse
import urllib.request
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import uvicorn

import atsc3mod
import dvbs2mod
import pa
import drive_control as adc
import streamout
import sdrs
import tezuka_prep

# ── Paths and configuration ───────────────────────────────────

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config" / "lynx_tx.yaml"

# Shared with Lynx-Deck deliberately: the same files, the same layout,
# so a clip prepared for one plays on the other and anything learned
# about one applies to both.
MEDIA_DIR = Path("/srv/lynxdeck/media")

# Where media is written and the encoder reads it from. A v4l2
# loopback, so anything that can write video to a device can be a
# source - this application's own feeder today, Lynx-Deck tomorrow,
# and neither has to know about the other.
#
# Created by: modprobe v4l2loopback video_nr=10 max_width=3840 \
#             max_height=2160
#
# Deliberately WITHOUT exclusive_caps: with it set, ffmpeg's format
# probe fails on a device nothing has written to yet, which reads as
# "ioctl(VIDIOC_G_FMT): Invalid argument" and took an evening to
# attribute correctly.
LOOPBACK_DEVICE = "/dev/video10"

VIDEO_EXT = {".mp4", ".mkv", ".ts", ".m4v", ".mov"}
STILL_EXT = {".png", ".jpg", ".jpeg", ".bmp"}

DEFAULT_CONFIG = {
    "callsign": "NOCALL",
    "provider": "HD",
    "libre": {"host": "192.168.254.2", "user": "root"},
    "video_device": "/dev/video0",
    # By name, not number: the HDMI receiver's card number moves
    # between boots (it has been 2, 3 and 4).
    "audio_device": "hw:CARD=rockchiphdmiin,DEV=0",
    "modulation": {
        "frequency_mhz": 437.0,
        "symbol_rate_ks": 1000,
        "constellation": "QPSK",
        "fec": "4/5",
        "pilots": True,
        "rolloff": "0.35",
        "power_db": -20.0,
    },
    "encoder": {
        "width": 1920,
        "height": 1080,
        "fps": 50,
        "audio": True,
        "audio_bitrate": 192000,
        # "stereo": AAC (as proven on air). "5.1": AC-3, six channels from a
        # 5.1 clip; the camera and stereo clips go out on front left/right.
        "audio_format": "stereo",
        # Programme size (switcher): "auto" follows the HDMI input at key-up
        # (4K with none); "1080" or "2160" fixes it, and the camera is
        # scaled to fit. Clips and stills are always scaled to it.
        "programme_size": "auto",
        # The tweaks (Source and Encoder tweak cards): the values proven on
        # air on 6 Oct 2026 - QPSK 3/4 2000 kS/s, 16 minutes of Save Tonight,
        # nothing late. TESTED_TWEAKS below is the same set, for the page's
        # "Reset to tested defaults".
        "content": "balanced",
        "rate_control": "hybrid",
        "slack": 0.9,
        "qp_floor": 30,
        "gop": 50,
        "rc_target": 0.3,
        "look_ahead": 0.5,
        "hybrid_aim": 0.97,
        "picture_share": 0.92,
        "sound_priority": True,
    },
    "source": {"kind": "camera", "file": ""},
    # Transmission system: "dvbs2" or "atsc3". Everything up to the remux
    # is shared; see atsc3mod.py and dvbs2mod.py.
    "mode": "dvbs2",
    # Who makes DVB-S2: "rock" (Ron W6RZ's gr-dtv on the ROCK, any SDR as
    # an IQ transmitter - dvbs2mod.py) or "board" (DL1JM's modulator on the
    # LibreSDR, the original path, kept as a fallback).
    "dvbs2_engine": "rock",
    # The SDR transmitting the IQ. uri "" = automatic: the first board found
    # on the direct link, else the LibreSDR under "libre". hosts = other
    # addresses to look for one at, e.g. a PlutoSky on the LAN; the direct
    # link and mDNS are always searched. See sdrs.py.
    "sdr": {"uri": "", "hosts": []},
    "atsc3": dict(atsc3mod.DEFAULTS),
    # DVB service information. Network > multiplex > provider > service.
    # The triplet original_network_id / ts_id / service_id is what a TV
    # stores; the names are only what it displays.
    "identity": {
        "network_name": "Amateur DATV",
        "network_id": 0xFF01,           # 0xFF01-0xFFFF: private use
        "original_network_id": 0xFF01,
        "ts_id": 1,                     # one per carrier, not per site
        "service_id": 1,                # unique across the network
        "service_type": "digital_tv",
        "nit": True,
        "lcn": 1,
        "lcn_visible": True,
        "pmt_pid": 0x100,
        "video_pid": 0x101,             # PCR travels here too
        "audio_pid": 0x102,
        "polarization": "horizontal",
    },
    # Programme 2: a carousel of 4K stills as a second service,
    # carried in the main stream's null packets (carousel.py). Takes effect
    # at the next TX On.
    "carousel": {
        "enabled": False,
        "name": "",                     # blank: the callsign + " 4K"
        "service_id": 2,
        "lcn": 2,
        "seconds": 60,                  # each still on screen
        "keyframe_s": 10,               # a viewer switching over waits up to this
        "qp": 34,
        "folder": "",                   # blank: the stills in the media library
        "delay_s": 4.0,                 # clock lead for keyframes riding in spare packets
        "reserve_kbps": 300,            # taken off the live picture's rate while it is on
    },
    # BATC chat on the programme, as bubbles (2 Nov 2026): the keeper's own
    # repeater's chat. room "" = the stream named after the callsign (the
    # first word of the service name, e.g. gb3oo). Off by default.
    "chat": {"on": False, "room": ""},
    # EPG and time (3 Nov 2026). time: tsprio sends a TDT (UTC) and a TOT
    # (the local offset and its next change: BST in the UK) for receivers'
    # clocks. tz: an IANA zone; the offset and change dates come from the
    # system's time zone database. country: the TOT's ISO 3166 code, ""
    # for the zone's own (GBR for London). guide: the programme guide (EIT,
    # now/next and 8 days), from the Bitfocus Companion triggers named
    # "EPG: ..." (see epg.py); companion: its address, host:port.
    "epg": {"time": True, "tz": "Europe/London", "country": "", "guide": False,
            "companion": "", "source": "companion"},
    # PA power sequencing over Modbus TCP (25 Nov 2026): relays on before
    # any drive, drive gone before relays off. Off until configured; see pa.py.
    "pa": dict(pa.DEFAULTS),
    # The power slider's lock, and a ceiling it can never exceed, whether
    # the change comes from the page, Companion or anything else.
    "power_lock": {"locked": False, "max_db": 0.0},
    "drive_control": dict(adc.DEFAULTS),
    # Stream out (27 Nov 2026): what is on air, H.265 untouched, over
    # Enhanced RTMP. See streamout.py. Off by default.
    "stream": dict(streamout.DEFAULTS),
    # SRT out (27 Nov 2026): the transport stream as transmitted, to an edge
    # server. See streamout.py.
    "srt": dict(streamout.SRT_DEFAULTS),
    # Teletext (10 Dec 2026): EBU teletext pages in programme 1 (EN 300 472),
    # from the TTI files in config/teletext/; see teletext.py. kbps is taken
    # off the picture's channel while it is on. DVB only, and needs tsprio
    # (encoder.sound_priority, on by default). Off by default.
    "teletext": {"on": False, "pid": 0x103, "kbps": 50, "initial": "100", "name": "LynxFax"},
    # The 2m receivers (Justin, 20 Dec 2026): an analogue input mixed into
    # the programme's own sound, always heard, low-passed at 4 kHz. Two
    # receivers as a stereo pair: the input's left on the programme's left,
    # its right on the right (in 5.1, front left and right). device "auto":
    # the board's own codec at line level (ES8316 on the ROCK 5T, ES8388 on
    # the Orange Pi 5 Plus; mic gain at 0 dB, about +2 dBu full scale; the
    # ROCK's jack has one mic input, so one receiver), else an ALSA name
    # such as "plughw:CARD=Device,DEV=0" (a USB stereo line input for two).
    # channel: "stereo", "left" or "right" (that side on both), "both" (the
    # two averaged onto both). gain_db: trim after the ADC. gate_db: each
    # side's noise gate, muted below this peak level in dBFS (-96: no gate;
    # receivers hiss even when squelched; -50 as on Justin's ATEM). amixer: extra
    # "amixer -c CARD" commands, run at each start. Needs the switcher.
    "rx2m": {"on": False, "device": "auto", "channel": "stereo", "band": "speech", "gain_db": 0.0,
             "gate_db": -50.0, "amixer": []},
    # Page 200 from the repeater's QRZ logbook (tools/ttx_logbook.py --qrz);
    # the API key is kept apart, in config/qrz_logbook_key, never in here.
    "ttx_logbook": {"on": False, "station": "", "every_min": 5},
    # New QRZ logbook contacts to TropoSpot's map (tools/tropospot.py), as
    # heard by the repeater on its input (input_mhz: "437", or "437, 146.5");
    # the repeater API key is kept apart, in config/tropospot_key (or an
    # account password, the older way, in config/tropospot_password). Runs
    # beside the Tx, never in its way.
    "tropospot": {"on": False, "call": "", "kind": "Reception", "every_min": 15,
                  "input_mhz": ""},
    # Pages from the repeater's website (tools/ttx_website.py): map lines
    # "500 1805 Technical" (teletext page, WordPress page id, title).
    "ttx_website": {"on": False, "site": "", "map": "", "index": True, "every_min": 10},
    # Pages from sections of the repeater's own wiki page (tools/ttx_wiki.py):
    # map lines "610 Watch it now" (teletext page, section heading as on the wiki).
    "ttx_wiki": {"on": False, "page": "", "map": "", "every_min": 60},
    # MIC, the Monitoring & Information Centre (tools/ttx_mic.py): every SNMP
    # status point of this transmitter and the units listed ("ADDRESS
    # [COMMUNITY]" a line: Lynx Deck, Lynx-Edge...), a unit to a subpage.
    "ttx_mic": {"on": False, "page": "642", "units": "", "every_min": 1},
    # Weather pages from the Met Office (tools/ttx_weather.py): the area on
    # "first", a page for each town after it. The key is kept apart, in
    # config/metoffice_key. Two calls a town each run: eight towns every four
    # hours (the default) is 96 a day, inside the free plan's 360.
    "ttx_weather": {"on": False, "first": "800", "area": "", "every_min": 240,
                    "towns": "", "locator": ""},
    # Power cuts from UK Power Networks (tools/ttx_powercuts.py): one page of
    # the cuts now in the area, planned work on a subpage. The area is postcode
    # areas and districts ("CT TN23-TN30"); the centre ("51.180 1.150" or a
    # locator) and radius_km catch cuts UKPN give no postcode for. UKPN
    # refresh every 15 minutes. The key is kept in config/ukpn_key.
    "ttx_powercuts": {"on": False, "operator": "ukpn", "page": "820", "area": "", "postcodes": "",
                      "centre": "", "radius_km": 30, "every_min": 15},
    # Road closures from National Highways (tools/ttx_roads.py): England's
    # motorways and major A roads, now and in the next day. The area is a
    # centre and radius, and/or a list of roads. The feed is the whole of
    # England (18 MB, not compressed), so it is downloaded every fetch_min (4 h)
    # and the page rebuilt from the area kept, every_min. Key: config/nh_key.
    "ttx_roads": {"on": False, "page": "830", "area": "", "centre": "", "radius_km": 50,
                  "roads": "", "closures_only": False, "every_min": 15, "fetch_min": 240,
                  "rate_kbps": 250},
}
CHAT_HIDDEN = APP_DIR / "config" / "chat_hidden.json"
# The guide: eitinject reads EPG_XML (rewritten when the schedule changes);
# EPG_CACHE keeps the last programmes fetched, so a Companion that does not
# answer leaves the guide as it was, never blank.
EPG_XML = APP_DIR / "config" / "epg_events.xml"
TTX_DIR = APP_DIR / "config" / "teletext"      # the pages on air
QRZ_KEY_PATH = APP_DIR / "config" / "qrz_logbook_key"
TROPOSPOT_PW_PATH = APP_DIR / "config" / "tropospot_password"
TROPOSPOT_KEY_PATH = APP_DIR / "config" / "tropospot_key"
METOFFICE_KEY_PATH = APP_DIR / "config" / "metoffice_key"
UKPN_KEY_PATH = APP_DIR / "config" / "ukpn_key"
NH_KEY_PATH = APP_DIR / "config" / "nh_key"         # National Highways (road closures)
# Each network operator's key in a file of its own (15 Dec 2026).
POWERCUTS_KEYS = {"ukpn": UKPN_KEY_PATH, "nged": APP_DIR / "config" / "nged_key",
                  "ssen": APP_DIR / "config" / "ssen_key",      # SSEN's is open: no key
                  "npg": APP_DIR / "config" / "npg_key", "spen": APP_DIR / "config" / "spen_key",
                  "enwl": APP_DIR / "config" / "enwl_key"}
TTX_STARTER = APP_DIR / "teletext"             # the starter pages, in the repo
# Programme 2's now and next: the carousel writes it at each new still
# (carousel.py --epg). eitinject reads every config/epg_*.xml.
EPG_CAROUSEL_XML = APP_DIR / "config" / "epg_carousel.xml"
CAROUSEL_PMT_XML = APP_DIR / "config" / "carousel_pmt.xml"
CAROUSEL_PMT_PID = 0x200      # carousel.py's --pmt-pid and --video-pid defaults
CAROUSEL_VIDEO_PID = 0x201
EPG_FILES = APP_DIR / "config" / "epg_*.xml"
EPG_CACHE = APP_DIR / "config" / "epg_programmes.json"
# First names of stations set on air before (the On air now box), by callsign.
STATION_NAMES = APP_DIR / "config" / "station_names.json"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            yaml.safe_dump(DEFAULT_CONFIG, f, sort_keys=False)
        return dict(DEFAULT_CONFIG)
    with open(CONFIG_PATH) as f:
        loaded = yaml.safe_load(f) or {}
    # Merge rather than replace, so a config written by an older
    # version gains new keys instead of failing on their absence.
    cfg = dict(DEFAULT_CONFIG)
    for k, v in loaded.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = {**cfg[k], **v}
        else:
            cfg[k] = v
    return cfg


def save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with open(tmp, "w") as f:
        yaml.safe_dump(cfg, f, sort_keys=False)
    tmp.replace(CONFIG_PATH)


config = load_config()

# Logs to a syslog server, if one is set (Settings > Logging): everything
# printed here, and the mixer's own log (18 Dec 2026). Off by default.
import lynx_syslog
lynx_syslog.tee_std()
try:
    lynx_syslog.configure(config.get("syslog_server") or "", "lynx-tx")
except ValueError as _e:
    print(f"[syslog] not sending: {_e}")


# ── Tweaks: the trade-offs, adjustable from the page ──────────────────
# Each: (lowest, highest) - anything outside is clamped, never refused, so
# a typo cannot stop a key-up. The defaults are the tested values above.
TWEAK_LIMITS = {
    "slack": (0.3, 1.0),
    "qp_floor": (20, 40),
    "gop": (25, 250),
    "rc_target": (0.1, 0.6),
    "look_ahead": (0.0, 1.0),
    "hybrid_aim": (0.85, 1.0),
    "picture_share": (0.5, 0.97),
}
TWEAK_CHOICES = {
    "rate_control": ("hybrid", "cbr"),
    "content": ("talking", "balanced", "action", "custom"),
}
TESTED_TWEAKS = {k: DEFAULT_CONFIG["encoder"][k] for k in
                 ("content", "rate_control", "slack", "qp_floor", "gop", "rc_target",
                  "look_ahead", "hybrid_aim", "picture_share", "sound_priority")}
# The Content presets fill these three; everything else is left alone.
CONTENT_PRESETS = {
    "talking":  {"qp_floor": 26, "gop": 100, "rc_target": 0.4},
    "balanced": {"qp_floor": 30, "gop": 50,  "rc_target": 0.3},
    "action":   {"qp_floor": 32, "gop": 50,  "rc_target": 0.2},
}


def clean_tweaks(d: dict) -> dict:
    """Clamp and type the tweak values; drop anything unknown."""
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if k in TWEAK_LIMITS:
            lo, hi = TWEAK_LIMITS[k]
            v = max(lo, min(hi, float(v)))
            out[k] = int(round(v)) if k in ("qp_floor", "gop") else round(v, 3)
        elif k in TWEAK_CHOICES:
            if v in TWEAK_CHOICES[k]:
                out[k] = v
        elif k == "sound_priority":
            out[k] = bool(v)
    return out


_hybrid_capable = None


def hybrid_capable() -> bool:
    """Is the patched encoder plugin installed? Hybrid steers the QP floor
    live; the stock plugin ignores that (it never sets MPP's frame-level
    limits), so hybrid on a stock plugin would be plain CBR aimed too high.
    The patch adds the string rc:fqp_min_p - look for it."""
    global _hybrid_capable
    if _hybrid_capable is None:
        _hybrid_capable = False
        for d in ("/usr/lib/aarch64-linux-gnu/gstreamer-1.0", "/lib/aarch64-linux-gnu/gstreamer-1.0"):
            try:
                if b"rc:fqp_min_p" in Path(d, "libgstrockchipmpp.so").read_bytes():
                    _hybrid_capable = True
                    break
            except OSError:
                pass
    return _hybrid_capable


# ── DVB-S2 arithmetic ─────────────────────────────────────────

# Useful bits per FECFRAME, long frames (64800 bits), by code rate.
# The modulator computes its own figure and prints it; this exists so
# the page can show a sensible number before anything is running, and
# so the video bitrate can be chosen without a round trip.
_BCH_KBCH = {
    "1/4": 16008, "1/3": 21408, "2/5": 25728, "1/2": 32208,
    "3/5": 38688, "2/3": 43040, "3/4": 48408, "4/5": 51648,
    "5/6": 53840, "8/9": 57472, "9/10": 58192,
}
_BITS_PER_SYMBOL = {"QPSK": 2, "8PSK": 3, "16APSK": 4, "32APSK": 5}


def ts_bitrate(symbol_rate_ks: int, constellation: str, fec: str,
               pilots: bool) -> int:
    """The net transport stream rate for these parameters.

    Close enough to plan with, but the modulator's own figure is the
    one that matters: it prints "Net TS bitrate input should be N" on
    startup, and feeding it anything else is how a stream ends up
    either starved or overflowing. read_libre_bitrate() fetches that.
    """
    sr = symbol_rate_ks * 1000
    bps = _BITS_PER_SYMBOL.get(constellation.upper(), 2)
    kbch = _BCH_KBCH.get(fec, 48408)
    # 64800 coded bits per frame, plus 90 symbols of PLHEADER, plus a
    # pilot block of 36 symbols every 16 slots when pilots are on.
    symbols = 64800 / bps + 90
    if pilots:
        symbols += 36 * int((64800 / bps) / 1440)
    return int(sr * kbch / symbols)


def read_libre_bitrate() -> Optional[int]:
    """Ask the modulator what it actually wants.

    Its own arithmetic, not ours. Worth the round trip: the web page's
    "TS Rate Available" and this figure have been seen to differ by a
    few kb/s, which is enough to underflow.
    """
    out = libre_ssh("grep -a TsBitrate /tmp/udpts.log | tail -1")
    if out and "TsBitrate" in out:
        try:
            return int(out.strip().split()[-1])
        except ValueError:
            pass
    return None


# ── Talking to the LibreSDR ───────────────────────────────────

def read_buffer() -> Optional[dict]:
    """The live slack from tsbuffer.py, or None if it is not reporting."""
    try:
        with open("/tmp/lynx-buffer.json") as f:
            b = json.load(f)
        return b if time.time() - b.get("time", 0) < 3 else None
    except Exception:
        return None


def libre_host() -> str:
    """Where the LibreSDR is right now.

    On a direct cable to the ROCK's second port it is always the fixed
    direct address (the ROCK hands it out by DHCP); anywhere else - a
    switch, the demo network - it is the configured host, as before. The
    choice follows the second port's carrier, so plugging the cable in or
    out is all it takes.
    """
    lib = config["libre"]
    port = lib.get("direct_if", "enP4p65s0")
    try:
        if Path(f"/sys/class/net/{port}/carrier").read_text().strip() == "1":
            return lib.get("direct_host", "192.168.254.2")
    except OSError:
        pass
    return lib["host"]


# One SSH connection, kept open and reused. Every new connection costs the
# LibreSDR's 667 MHz ARM a key exchange - the same CPU that runs the DVB-S2
# modulator. Polled every 2 s from each open web page, those handshakes
# stole enough time from pluto_dvb to make the picture flicker.
SSH_KEEP = ["-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/lynx-ssh-%r@%h:%p",
            "-o", "ControlPersist=120"]


def libre_ssh(cmd: str, timeout: int = 8, host: Optional[str] = None) -> str:
    """Run a command on the LibreSDR over SSH.

    Key-based, non-interactive: a transmitter that stops to ask for a
    password is no use. If this fails, check the board's /root is not
    world-writable - OpenSSH silently refuses key auth when it is, and
    says nothing useful about why.
    """
    lib = config["libre"]
    try:
        r = subprocess.run(
            ["ssh", *SSH_KEEP, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "-o", "StrictHostKeyChecking=accept-new",
             f"{lib['user']}@{host or libre_host()}", cmd],
            capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except Exception as e:
        print(f"[libre] {e}")
        return ""


def write_libre_settings() -> bool:
    """Push the modulation settings and let the board's watcher act.

    settings.txt is the firmware's whole control surface: a watcher
    script notices the file change and restarts the modulator with the
    new values. Nothing else needs calling.

    remux is forced to 0. That is the firmware's "force compliant"
    mode, and it is the single biggest thing standing between this
    chain and a working picture - see the note at the top of this file.
    """
    m = config["modulation"]
    fec_digits = m["fec"].replace("/", "")
    lines = {
        "callsign": config["callsign"],
        "freq": f"{m['frequency_mhz']:g}",
        "channel": "Custom",
        "mode": "DVBS2",
        "mod": m["constellation"],
        "sr": str(m["symbol_rate_ks"]),
        "srselect": str(m["symbol_rate_ks"]),
        "fec": fec_digits,
        "pilots": "On" if m["pilots"] else "Off",
        "frame": "LongFrame",
        "power": f"{m['power_db']:g}",
        "rolloff": m["rolloff"],
        "pcrpts": "100",
        "patperiod": "200",
        "h265box": "",
        "codec": "H265",
        "sound": "Off",
        "audioinput": "line",
        "remux": "0",
        "trvlo": "0",
        "trvloselect": "Custom",
        "provname": config["provider"],
    }
    body = "\n".join(f"{k} {v}" for k, v in lines.items()) + "\n"
    # Written via a here-doc rather than scp: one round trip, no
    # temporary files, and it works on a board with no scp binary.
    cmd = f"cat > /www/settings.txt <<'LYNXTX_EOF'\n{body}LYNXTX_EOF"
    libre_ssh(cmd)
    return True


_libre_cache = {"t": 0.0, "v": None, "off": 0, "under": 0}
_libre_lock = threading.Lock()


def libre_status() -> dict:
    """What the board says about itself, for the status strip.

    At most once every 10 s, however many pages poll, and cheap on the
    board: its log grows all the time it runs, and grepping the whole of
    it every 2 s (twice) grew more costly by the hour - work taken from the
    modulator. Now only the bytes added since last time are read."""
    with _libre_lock:
        c = _libre_cache
        if c["v"] is not None and time.time() - c["t"] < 10:
            return c["v"]
        out = libre_ssh(
            "f=/tmp/udpts.log; s=$(wc -c < $f 2>/dev/null || echo 0); echo $s; "
            f"if [ $s -ge {c['off']} ]; then tail -c +{c['off'] + 1} $f | grep -ac Underflow; "
            "else echo RESET; fi; "
            "tail -c 4000 $f 2>/dev/null | grep -a TsBitrate | tail -1; "
            "pgrep -c pluto_dvb 2>/dev/null")
        parts = (out or "").strip().split("\n")

        def _int(i):
            try:
                return int(parts[i].strip().split()[-1])
            except (IndexError, ValueError):
                return None

        size, new_under = _int(0), None
        if len(parts) > 1 and parts[1].strip() == "RESET":
            c["off"], c["under"] = 0, 0          # the board restarted: log is new
        else:
            new_under = _int(1)
        if size is not None and new_under is not None:
            c["under"] += new_under
            c["off"] = size
        v = {
            "reachable": bool(out),
            "ts_bitrate": _int(2),
            "underflows": c["under"] if out else None,
            "modulator_running": bool(_int(3)),
        }
        c["t"], c["v"] = time.time(), v
        return v


# ── Keeping the LibreSDR's script compatible ─────────────────
#
# DL1JM's /opt/udpts.sh rewrites the SDT on its way to the modulator
# ("tsp -P sdt -n $CALL -p $MESSAGE -i -s 1"). That hard-codes service
# ID 1, cuts names at the first space, and prepends the firmware
# version to the provider. This end owns the service information, so
# the rewrite is removed; and the board's PCR monitor is pointed at the
# PID the PCR actually travels on.
#
# Rules, not a copy of his script: nothing of DL1JM's is redistributed,
# a replacement board fixes itself, and a firmware that has changed
# those lines is simply left alone. The script runs as a long-lived
# bash loop that keeps the copy it loaded at boot, so a change only
# takes effect after a reboot - done here, and only when idle.

UDPTS = "/opt/udpts.sh"
_SDT_STAGE = re.compile(
    r' -P sdt -n (?:"\$CALL"|\$CALL) -p (?:"\$MESSAGE"|\$MESSAGE) -i -s \d+')
_PCR_PID = re.compile(r'(-P pcrextract\b[^|\n]*?--pid )(\d+)')
_LIVE_LINE = re.compile(r'^tsp .*-I ip 0\.0\.0\.0:8282.*pluto_dvb', re.M)

libre_lock = threading.Lock()
libre_patch = {"state": "unknown", "detail": "Not checked yet", "at": 0}


def libre_ssh_full(cmd: str, stdin: Optional[str] = None,
                   timeout: int = 15) -> tuple:
    """As libre_ssh, but with the return code and stderr - needed to
    tell 'unreachable' from 'refuses our key'."""
    lib = config["libre"]
    try:
        r = subprocess.run(
            ["ssh", *SSH_KEEP, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "-o", "StrictHostKeyChecking=accept-new",
             f"{lib['user']}@{libre_host()}", cmd],
            input=stdin, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return 255, "", str(e)


def patch_udpts(text: str) -> str:
    """The rules. Idempotent: applying them twice changes nothing."""
    text = _SDT_STAGE.sub("", text)
    pid = str(config["identity"]["video_pid"])
    text = _PCR_PID.sub(lambda m: m.group(1) + pid, text)
    return text


def _set_libre(state: str, detail: str):
    libre_patch.update(state=state, detail=detail, at=int(time.time()))
    print(f"[libre-patch] {state}: {detail}")


def ensure_libre_patched(apply: bool = True) -> dict:
    """Check the board's script and, if allowed, correct it and reboot.

    Never while transmitting: a reboot mid-over is worse than a stale
    table. A needed change found then is reported as pending and made
    on the next idle check.
    """
    with libre_lock:
        rc, text, err = libre_ssh_full(f"cat {UDPTS}")
        host = libre_host()
        if rc == 255:
            if "Permission denied" in err:
                _set_libre("unpaired",
                           f"The LibreSDR refuses this ROCK's key. Pair it "
                           f"once from the ROCK: ssh-copy-id root@{host}")
            else:
                _set_libre("unreachable", f"No answer from {host}")
            return dict(libre_patch)
        if rc != 0 or "pluto_dvb" not in text or not _LIVE_LINE.search(text):
            _set_libre("unrecognised",
                       f"{UDPTS} is not the script these rules know - "
                       "left untouched")
            return dict(libre_patch)

        new = patch_udpts(text)
        if new == text:
            _set_libre("ok", "Script compatible")
            return dict(libre_patch)
        if not apply or tx_running():
            _set_libre("pending", "Script needs updating - will apply "
                                  "when the transmitter is idle")
            return dict(libre_patch)

        # Write beside it, syntax-check, keep the first original we
        # ever saw, then move into place.
        rc, _, err = libre_ssh_full(
            f"cat > {UDPTS}.lynx-new && bash -n {UDPTS}.lynx-new && "
            f"( [ -e {UDPTS}.orig-lynx ] || cp -p {UDPTS} {UDPTS}.orig-lynx ) && "
            f"chmod 755 {UDPTS}.lynx-new && mv {UDPTS}.lynx-new {UDPTS}",
            stdin=new)
        if rc != 0:
            _set_libre("error", f"Could not update the script: {err.strip()}")
            return dict(libre_patch)
        rc, check, _ = libre_ssh_full(f"cat {UDPTS}")
        if rc != 0 or patch_udpts(check) != check:
            _set_libre("error", "Update did not verify - check the board")
            return dict(libre_patch)
        libre_ssh_full("nohup sh -c 'sleep 1; reboot' >/dev/null 2>&1 &",
                       timeout=8)
        _set_libre("rebooting", "Script updated - LibreSDR rebooting "
                                "(about a minute)")
        return dict(libre_patch)


def libre_patch_watch():
    """Check at start-up and every ten minutes, so a board swapped on
    site is corrected without anyone remembering to ask."""
    time.sleep(5)
    while True:
        try:
            # Only DL1JM's path uses the board's udpts.sh. With the SDR as an
            # IQ transmitter there is nothing to patch, and a corrective
            # reboot would only take the board away.
            if not iq_mode():
                ensure_libre_patched(apply=True)
        except Exception as e:
            _set_libre("error", str(e))
        time.sleep(600)


# ── ATSC 3.0 mode: the LibreSDR as a plain IQ transmitter ─────
#
# In ATSC 3.0 the modulation is done on the ROCK (atsc3mod.py), so DL1JM's
# modulator must let go of the transmitter: its scripts and pluto_dvb are
# stopped for the duration. Nothing on the board is changed, so a reboot
# brings DVB-S2 back exactly as it was - done automatically on switching
# back to DVB-S2.

def is_atsc3() -> bool:
    return config.get("mode") == "atsc3"


def dvbs2_rock() -> bool:
    """DVB-S2 made on the ROCK (dvbs2mod.py) rather than by DL1JM's
    modulator on the LibreSDR."""
    # DL1JM's modulator exists only on the LibreSDR: any other SDR is
    # always driven from the ROCK, whatever the saved choice says.
    return not is_atsc3() and (config.get("dvbs2_engine", "rock") != "board"
                               or not sdr_is_libre())


def iq_mode() -> bool:
    """The SDR is a plain IQ transmitter: ATSC 3.0, or DVB-S2 from the ROCK."""
    return is_atsc3() or dvbs2_rock()


def libre_uri() -> str:
    return f"ip:{libre_host()}"


def sdr_uri() -> str:
    """The SDR chosen on the Transmit card; with none chosen, the first board
    the last scan found on the direct link (so a new SDR just works),
    else the LibreSDR."""
    chosen = (config.get("sdr") or {}).get("uri")
    if chosen:
        return chosen
    direct = set(sdrs.direct_hosts(config["libre"].get("direct_if", "enP4p65s0")))
    for d in sdrs.found():
        if d["host"] in direct:
            return d["uri"]
    return libre_uri()


def sdr_identity() -> Optional[dict]:
    """What the chosen SDR says it is: from the last scan, else asked now."""
    uri = sdr_uri()
    for d in sdrs.found():
        if d["uri"] == uri:
            return d
    return sdrs.probe(uri)


def sdr_is_libre() -> bool:
    """Could the chosen SDR be running DL1JM's firmware - the only board the
    "on board" modulator exists on, and the only one it must be stopped on?

    Decided by what the board says it is, not by its address: the direct
    link is for any SDR, and the LibreSDR can be reached by several names.
    A board that answers as a PlutoSky, or runs Tezuka, is not. One that
    cannot be asked is judged by address, as before."""
    d = sdr_identity()
    if d:
        return d["kind"] == "libresdr" and not d["tezuka"]
    u = (config.get("sdr") or {}).get("uri") or ""
    return not u or u == libre_uri() or u.split(":", 1)[-1] in (
        config["libre"].get("host"), config["libre"].get("direct_host", "192.168.254.2"))


def sdr_host() -> str:
    u = sdr_uri()
    return u.split(":", 1)[1] if u.startswith("ip:") else libre_host()


def sdr_hosts() -> list:
    """Where to look for SDRs: the direct link first, then the LAN."""
    lib = config["libre"]
    hosts = [lib.get("direct_host", "192.168.254.2")]
    hosts += sdrs.direct_hosts(lib.get("direct_if", "enP4p65s0"))
    hosts.append(lib.get("host"))
    hosts += list((config.get("sdr") or {}).get("hosts") or [])
    u = (config.get("sdr") or {}).get("uri") or ""
    if u:
        hosts.insert(0, u)
    out = []
    for h in hosts:
        if h and h not in out:
            out.append(h)
    return out


# ── Alarms: what the page and SNMP report ────────────────────
# muted: on air, but the SDR has turned its transmitter off by itself (the
# PlutoSky's starvation mute, tools/tezuka-autorun.sh: its IQ stopped).
# fault: the transmit chain ended without TX Off. Both clear at the next TX On.
tx_alarm = {"muted": False, "fault": "", "sdr_ok": True, "checked": 0.0,
            "wanted": False, "locked_out": False, "recoveries": 0,
            "recoveries_recent": [], "settled": 0.0, "recovering": ""}

# Auto-recover (config "auto_recover"): like a power network's auto-reclose.
# If you wanted to be on air and the SDR muted itself or the chain stopped,
# once the SDR has answered for settle_s seconds the transmitter is
# restarted - at most max_tries times in window_min minutes, then it locks
# out until someone presses TX On.
AUTO_RECOVER = {"enabled": True, "settle_s": 30, "max_tries": 3, "window_min": 60}


def auto_recover_cfg() -> dict:
    return {**AUTO_RECOVER, **(config.get("auto_recover") or {})}


# Back on air after a restart (config "resume_tx", on unless set false):
# whether a person wanted the transmitter on air, and whether auto-recover
# had locked out, are kept in config/tx_state.json. When Lynx-Tx starts
# (an update, a crash, a power cut at the site) and it was on air, it goes
# back on air through the usual TX On path, PA sequencing and forward-power
# check included. After TX Off, a lockout or a PA fault it stays off.
TX_STATE_PATH = APP_DIR / "config" / "tx_state.json"


def save_tx_state():
    try:
        TX_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = TX_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"wanted": bool(tx_alarm["wanted"]),
                                   "locked_out": bool(tx_alarm["locked_out"]),
                                   "when": time.time()}))
        os.replace(tmp, TX_STATE_PATH)
    except OSError as e:
        print(f"[resume] could not save the TX state: {e}")


RESUME = {"pending": False}             # a back-on-air waiting; TX On or Off cancels it


def resume_tx_watch():
    """At start-up: back on air if it was on air before the restart. Waits
    for the SDR (up to 3 minutes, as after a power cut it may still be
    booting); if the key-up fails, auto-recover carries on from there."""
    if not config.get("resume_tx", True):
        return
    try:
        saved = json.loads(TX_STATE_PATH.read_text())
    except (OSError, ValueError):
        return
    if not saved.get("wanted") or saved.get("locked_out"):
        print("[resume] off air (or locked out) before the restart: staying off")
        return
    print("[resume] on air before the restart: going back on air when the SDR answers")
    RESUME["pending"] = True
    deadline = time.time() + 180
    while time.time() < deadline:
        if not RESUME["pending"]:
            return                      # someone pressed TX On or Off meanwhile
        try:
            if sdrs.probe(sdr_uri()):
                break
        except Exception:
            pass
        time.sleep(5)
    else:
        RESUME["pending"] = False
        tx_alarm["fault"] = "back on air after a restart: the SDR did not answer within 3 minutes"
        tx_alarm["wanted"] = True       # auto-recover keeps trying when it does
        print(f"[resume] {tx_alarm['fault']}")
        return
    time.sleep(10)                      # let the mixer and the reference settle
    if not RESUME["pending"]:
        return
    RESUME["pending"] = False
    tx_alarm["wanted"] = True
    try:
        start_tx()
        print("[resume] back on air")
    except Exception as e:
        tx_alarm["fault"] = f"back on air after a restart failed: {e}"
        print(f"[resume] {tx_alarm['fault']}")


def auto_recover_check():
    """Called every 5 s by tx_alarm_watch."""
    ar = auto_recover_cfg()
    down = tx_alarm["muted"] or (not tx_running() and bool(tx_alarm["fault"]))
    if not (ar["enabled"] and tx_alarm["wanted"] and down) or tx_alarm["locked_out"]:
        tx_alarm["settled"] = 0.0
        tx_alarm["recovering"] = ""
        return
    if not sdrs.probe(sdr_uri()):
        tx_alarm["settled"] = 0.0
        tx_alarm["recovering"] = "waiting for the SDR"
        return
    now = time.time()
    if not tx_alarm["settled"]:
        tx_alarm["settled"] = now
    left = ar["settle_s"] - (now - tx_alarm["settled"])
    if left > 0:
        tx_alarm["recovering"] = f"SDR back: restarting in {int(left) + 1} s"
        return
    recent = [t for t in tx_alarm["recoveries_recent"] if now - t < ar["window_min"] * 60]
    if len(recent) >= ar["max_tries"]:
        tx_alarm["recoveries_recent"] = recent
        tx_alarm["locked_out"] = True
        tx_alarm["recovering"] = ""
        save_tx_state()
        print(f"[recover] {len(recent)} restarts in {ar['window_min']} min - lockout "
              "until TX On is pressed")
        return
    recent.append(now)
    tx_alarm["recoveries_recent"] = recent
    tx_alarm["recoveries"] += 1
    tx_alarm["settled"] = 0.0
    tx_alarm["recovering"] = ""
    why = "the SDR had muted itself" if tx_alarm["muted"] else tx_alarm["fault"]
    print(f"[recover] restarting the transmitter ({why}); "
          f"{len(recent)} of {ar['max_tries']} in {ar['window_min']} min")
    try:
        start_tx()
    except Exception as e:
        tx_alarm["fault"] = f"auto-recover could not restart: {e}"
        print(f"[recover] failed: {e}")


def tx_alarm_watch():
    """Every 5 s on air: is the SDR's transmit LO still on? Read-only, and in
    a thread of its own so the page never waits on the SDR."""
    while True:
        time.sleep(5)
        try:
            auto_recover_check()
        except Exception as e:
            print(f"[recover] {e}")
        try:
            if not (tx_running() and iq_mode()) or time.time() - tx_started_at < 10:
                continue
            r = subprocess.run(["iio_attr", "-u", sdr_uri(), "-o", "-c", "ad9361-phy",
                                "altvoltage1", "powerdown"],
                               capture_output=True, text=True, timeout=4)
            tx_alarm["sdr_ok"] = r.returncode == 0
            muted = r.returncode == 0 and r.stdout.strip() == "1"
            if muted and not tx_alarm["muted"]:
                print("[alarm] the SDR has muted itself (its IQ stopped)")
                tx_alarm["mutes"] = tx_alarm.get("mutes", 0) + 1
            tx_alarm["muted"] = muted
            tx_alarm["checked"] = time.time()
        except subprocess.TimeoutExpired:
            tx_alarm["sdr_ok"] = False
        except Exception as e:
            print(f"[alarm] {e}")


def sdr_scan_watch():
    """Look for SDRs at start-up and every minute while off air. Not on air:
    the board in use is plainly there, and a scan costs it a connection.
    A PlutoSky or LibreSDR on Tezuka found on the direct link (or chosen on
    the page) is then prepared for Lynx-Tx if it is not already:
    tezuka_prep.py."""
    while True:
        if not tx_running():
            try:
                found = sdrs.scan(sdr_hosts())
                direct = set(sdrs.direct_hosts(config["libre"].get("direct_if", "enP4p65s0")))
                for d in found:
                    if (d.get("kind") in ("plutosky", "libresdr") and d.get("tezuka")
                            and (d["host"] in direct or d["uri"] == sdr_uri())):
                        tezuka_prep.prepare(d["host"], tx_running)
            except Exception as e:
                print(f"[sdr] scan: {e}")
        time.sleep(60)


sdr_ref: dict = {}   # host -> sdrs.refclk() result, for the page


def _ref_now():
    """The chosen board's reference, if heard from in the last 20 s."""
    r = sdr_ref.get(sdr_host())
    return r if r and time.time() - r["seen"] < 20 else None


def sdr_ref_watch():
    """The chosen board's 10 MHz reference lock, every 5 s, from Tezuka's
    own MQTT state. Boards without it (DL1JM's firmware) are not asked."""
    while True:
        try:
            d = sdr_identity()
            if d and d.get("tezuka"):
                r = sdrs.refclk(d["host"])
                if r:
                    sdr_ref[d["host"]] = r
        except Exception as e:
            print(f"[sdr] ref: {e}")
        time.sleep(5)


def atsc3_release_libre():
    """Stop DL1JM's modulator (and the scripts that would restart it) on the
    chosen SDR - wherever it was reached."""
    libre_ssh("killall rtmppluto.sh udpts.sh pluto_dvb 2>/dev/null; sleep 1; "
              "killall -9 pluto_dvb 2>/dev/null; true", timeout=10, host=sdr_host())


def _iio(cmd: list) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "iio_attr failed").strip())
    return r.stdout.strip()


def atsc3_set_radio(live_only: bool = False, hold_power: bool = False):
    """Frequency, sample rate, filter and power, straight to the AD9361 of
    the chosen SDR - for ATSC 3.0 or ROCK-made DVB-S2, whichever is on.
    live_only: just frequency and power, changed on air with no break."""
    if not shutil.which("iio_attr"):
        raise HTTPException(500, "iio_attr is not installed on the ROCK: "
                                 "sudo apt install libiio-utils")
    uri = sdr_uri()
    if is_atsc3():
        cmds, what = atsc3mod.iio_commands(uri, config["atsc3"]), "ATSC 3.0"
        if live_only:
            cmds = [c for c in cmds if c[-2] in ("frequency", "hardwaregain")]
    else:
        m = config["modulation"]
        cmds = (dvbs2mod.radio_live_commands(uri, m) if live_only
                else dvbs2mod.iio_commands(uri, m))
        what = "DVB-S2"
    if adc_loop.running and adc_loop.applied is not None:
        # Automatic Drive Control is trimming the drive: the slider is now
        # its ceiling, so a live change never raises the drive above where
        # the loop has it, and lowers it only if the new ceiling is below.
        level = min(adc_loop.applied, adc.quant(iq_power_db()))
        cmds = [c[:-1] + [f"{level:g}"] if c[-2] == "hardwaregain" else c for c in cmds]
    if hold_power:
        # Key-up: everything but the power. It stays at the mute level until
        # IQ is actually flowing (see iq_guard), so the DAC never sits at
        # operating power on its DDS or a stale buffer.
        cmds = [c for c in cmds if c[-2] != "hardwaregain"]
    try:
        for cmd in cmds:
            _iio(cmd)
    except Exception as e:
        raise HTTPException(500, f"The SDR at {uri} would not take the {what} settings: {e}")


def iq_power_db() -> float:
    return float((config["atsc3"] if is_atsc3() else config["modulation"])["power_db"])


def iq_bytes_needed() -> int:
    """Bytes per second on the wire when the IQ is flowing in full: 16-bit I
    and Q, so 4 bytes a sample at the DAC rate. Half of that counts as
    flowing, the same test the PlutoSky's own starvation mute uses."""
    fs = atsc3mod.dac_rate(config["atsc3"]) if is_atsc3() else dvbs2mod.dac_rate(config["modulation"])
    return int(fs) * 4


def _tx_bytes(port: str) -> Optional[int]:
    try:
        return int(Path(f"/sys/class/net/{port}/statistics/tx_bytes").read_text())
    except (OSError, ValueError):
        return None


def on_port(uri: str, port: str) -> bool:
    """Is the SDR at this URI on the port's own subnet (the direct link)?
    By address, not by name: the ROCK hands out whichever address it likes."""
    try:
        host = ipaddress.ip_address(uri.split(":", 1)[1])
        out = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", port],
                             capture_output=True, text=True, timeout=2).stdout
        return any(host in ipaddress.ip_interface(w).network
                   for w in out.split() if "/" in w and w[0].isdigit())
    except (ValueError, IndexError, OSError, subprocess.SubprocessError):
        return False


def iq_guard(proc: subprocess.Popen):
    """Bring the power up once IQ is flowing, and mute if the chain dies.

    Up: only once the IQ is actually reaching the SDR at its full rate, for
    a second. Not merely once iio_writedev is running: it starts at once
    and then waits for samples, while the flowgraph can take several
    seconds to load on a freshly booted ROCK. Keyed before then, a prepared
    PlutoSky saw its transmitter on with almost nothing arriving and muted
    itself 2 s later (clean install, 20 Oct 2026). On the direct link the
    rate is measured on the ROCK's second port; elsewhere, where other
    traffic shares the port, it falls back to the old timing.
    Down: if this pipeline ends without TX Off - a crashed flowgraph, a dead
    link - the SDR is muted rather than left keyed with nothing sensible to
    send."""
    port = config["libre"].get("direct_if", "enP4p65s0")
    direct = on_port(sdr_uri(), port) and _tx_bytes(port) is not None
    deadline = time.time() + 30
    if direct:
        need, good, last = iq_bytes_needed() // 2, 0, _tx_bytes(port)
        while time.time() < deadline and proc.poll() is None and good < 2:
            time.sleep(0.5)
            now = _tx_bytes(port)
            rate = (now - last) * 2 if now is not None and last is not None else 0
            last = now
            good = good + 1 if rate >= need else 0
        if good < 2 and proc.poll() is None and tx_proc is proc:
            print("[iq] the IQ never reached full rate in 30 s - not keying up")
            tx_alarm["fault"] = "the IQ never reached full rate"
    else:
        while time.time() < deadline and proc.poll() is None:
            if subprocess.run(["pgrep", "-f", "iio_writedev"], capture_output=True).returncode == 0:
                time.sleep(2)
                break
            time.sleep(0.5)
    if not tx_alarm["fault"] and proc.poll() is None and tx_proc is proc:
        try:
            _iio(tx_lo_command(sdr_uri(), True))
            start = iq_power_db()
            if adc_active():
                # Automatic Drive Control: from the last settled drive.
                start = adc_loop.start_db(adc.cfg(config), iq_power_db())
            ramp_power(start, proc)
            print(f"[iq] on air at {start:g} dB")
            threading.Thread(target=fwd_check, args=(proc,), daemon=True).start()
            if adc_active() and tx_proc is proc:
                adc_loop.start(start, iq_power_db())
                adc_run.update(proc=proc, arm_at=time.time()
                               + float(pa.cfg(config).get("fwd_check_s", 5.0)) + 5.0)
        except Exception as e:
            print(f"[iq] power up: {e}")
    while proc.poll() is None:
        time.sleep(1)
    if tx_proc is proc:
        # Ended by itself, not by TX Off (which clears tx_proc first).
        print("[iq] pipeline ended on its own - muting")
        tx_alarm["fault"] = "the transmit chain stopped by itself"
        atsc3_mute()


def ramp_power(target: float, proc=None):
    """Bring the SDR's output up to target gently: from 30 dB below it in
    ten steps over pa.ramp_s seconds, rather than one jump from the mute
    level. Stops if TX Off arrives meanwhile (tx_proc changes)."""
    ramp_s = float(pa.cfg(config).get("ramp_s", 1.0))
    start = max(target - 30.0, -89.75)
    steps = 10 if ramp_s > 0 else 1
    for i in range(1, steps + 1):
        if proc is not None and tx_proc is not proc:
            return
        level = start + (target - start) * i / steps
        level = round(level * 4) / 4            # the AD9361's 0.25 dB steps
        _iio(atsc3mod.mute_command(sdr_uri())[:-1] + [f"{level:g}"])
        if i < steps:
            time.sleep(ramp_s / steps)


def pa_watch():
    """Read the PA relays every 10 s and the forward power every 2 s for the
    page, in a thread of its own so the page never waits on the gateway."""
    n = 0
    while True:
        try:
            if n % 5 == 0:
                pa.refresh(config)
            pa.forward_w(config)
        except Exception as e:
            print(f"[pa] {e}")
        n += 1
        time.sleep(2)


# ── Automatic Drive Control (drive_control.py) ──────────────────────

adc_loop = adc.Loop()
adc_run = {"proc": None, "arm_at": 0.0, "saved": None}
_adc_lock = threading.Lock()


def adc_active() -> bool:
    c = adc.cfg(config)
    return bool(c["enabled"] and c["target_w"] > 0 and iq_mode() and pa.fwd_enabled(config))


def adc_reflected_db():
    """Return loss from the reflected power register, if there is one: the
    same calibration as forward. None when not fitted or unreadable."""
    c, p = adc.cfg(config), pa.cfg(config)
    reg = int(c.get("rl_register", -1))
    fwd = pa.state.get("fwd_w")
    if reg < 0 or not fwd:
        return None
    try:
        raw = pa.read_inputs(p, reg, 1)[0]
    except Exception:
        return None
    volts = max(raw * 10.0 / 65535.0 - float(p["fwd_zero_v"]), 0.0)
    ref = volts * volts * float(p["fwd_w_per_v2"])
    return 99.0 if ref <= 0.01 else 10.0 * math.log10(fwd / ref)


def adc_save_last(force: bool = False):
    """Remember the drive for the next key-up, unless the loop was held
    (a fault is no starting point)."""
    if adc_loop.applied is None or adc_loop.held:
        return
    if not force and adc_run["saved"] == adc_loop.applied:
        return
    c = dict(config.get("drive_control") or adc.DEFAULTS)
    c["last_db"] = adc_loop.applied
    config["drive_control"] = c
    adc_run["saved"] = adc_loop.applied
    try:
        save_config(config)
    except Exception as e:
        print(f"[adc] saving: {e}")


def adc_stop():
    with _adc_lock:
        if adc_loop.running:
            adc_save_last()
        adc_loop.reset()
        adc_run.update(proc=None, arm_at=0.0)


def drive_loop():
    """Every 2 s: the forward power (read by pa_watch) into the loop, and any
    new drive straight to the SDR's attenuator."""
    last = time.time()
    while True:
        time.sleep(2)
        now = time.time()
        dt, last = now - last, now
        try:
            proc = adc_run["proc"]
            if not adc_loop.running or proc is None or tx_proc is not proc or not tx_running():
                continue
            if now < adc_run["arm_at"]:
                continue
            c = adc.cfg(config)
            if not adc_active():
                adc_loop.status = "off (switched off or no forward power reading configured)"
                continue
            fresh = now - float(pa.state.get("fwd_at") or 0) < 5
            fwd = pa.state.get("fwd_w") if fresh else None
            was_held = bool(adc_loop.held)
            new = adc_loop.step(c, iq_power_db(), fwd, adc_reflected_db(), dt, now)
            if adc_loop.held and not was_held:
                print(f"[adc] {adc_loop.status}")
                tx_alarm["pa_error"] = "Automatic Drive Control " + adc_loop.status
            if new is not None:
                with _adc_lock:
                    if tx_proc is proc and adc_loop.running:
                        _iio(atsc3mod.mute_command(sdr_uri())[:-1] + [f"{new:g}"])
                        print(f"[adc] drive {new:g} dB ({fwd:g} W, target {c['target_w']:g} W)")
            if (adc_loop.settled_since and now - adc_loop.settled_since > 60):
                adc_save_last()
        except Exception as e:
            print(f"[adc] {e}")


def fwd_check(proc):
    """Prove the PA is producing: a few seconds after the drive comes up,
    the forward power must be there. If it is not - a contactor that did
    not pull in, a PA that has failed - mute the drive, drop the relays and
    say so, rather than drive into a dead amplifier. A gateway that cannot
    be read is reported but not acted on."""
    c = pa.cfg(config)
    if not (pa.fwd_enabled(config) and c.get("fwd_check", True)):
        return
    time.sleep(float(c.get("fwd_check_s", 5.0)))
    if tx_proc is not proc:
        return
    w = None
    for _ in range(3):
        w = pa.forward_w(config)
        if w is not None:
            break
        time.sleep(1)
    if tx_proc is not proc:
        return
    if w is None:
        tx_alarm["pa_error"] = "Forward power could not be read after key-up"
        print("[pa] forward power unreadable after key-up - carrying on")
        return
    if w < float(c.get("fwd_min_w", 2.0)):
        msg = (f"no forward power after key-up ({w:g} W, under {c.get('fwd_min_w', 2.0):g} W): "
               "drive muted and PA switched off")
        print(f"[pa] {msg}")
        tx_alarm["fault"] = msg
        tx_alarm["pa_error"] = msg
        tx_alarm["wanted"] = False      # no auto-recover into a dead PA
        save_tx_state()                 # nor back on air after a restart
        try:
            stop_tx()
        except Exception as e:
            print(f"[pa] stopping: {e}")
    else:
        print(f"[pa] forward power {w:g} W - PA confirmed")


def tx_lo_command(uri: str, on: bool) -> list:
    """The AD9361's transmit LO. Tezuka's keyer powers it up and down with
    the IQ stream; with that keyer stopped (quiet mode on the PlutoSky) it
    is Lynx-Tx's job, so it is set on key-up and cleared on mute, on every
    board (harmless where something else already does it)."""
    return ["iio_attr", "-u", uri, "-o", "-c", "ad9361-phy",
            "altvoltage1", "powerdown", "0" if on else "1"]


def atsc3_mute():
    """Most attenuation the AD9361 has, then the transmit LO off. Best
    effort: never stops a TX Off."""
    uri = sdr_uri()
    for cmd in (atsc3mod.mute_command(uri), tx_lo_command(uri, False)):
        try:
            _iio(cmd)
        except Exception as e:
            print(f"[iq] mute: {e}")


def libre_restore_dvbs2():
    """After ATSC 3.0, reboot the board if its modulator is not running,
    which starts DL1JM's scripts again. About a minute."""
    out = libre_ssh("pgrep -c pluto_dvb 2>/dev/null || echo 0")
    try:
        running = int((out or "0").strip().split()[-1]) > 0
    except ValueError:
        running = False
    if running or not out:
        return
    libre_ssh_full("nohup sh -c 'sleep 1; reboot' >/dev/null 2>&1 &", timeout=8)
    _libre_cache["v"] = None
    _set_libre("rebooting", "Back to DVB-S2 - LibreSDR restarting (about a minute)")


# ── The network information table ─────────────────────────────

NIT_DIR = APP_DIR / "run"
_SERVICE_TYPE_CODE = {
    "digital_tv": 0x01,
    "advanced_codec_digital_hdtv": 0x19,
    "hevc_digital_hdtv": 0x1F,
}
_NIT_MODULATION = {"QPSK": "QPSK", "8PSK": "8PSK", "16APSK": "16-QAM",
                   "32APSK": "auto"}
nit_status = {"ok": False, "detail": "Not built yet"}


def carousel_on() -> Optional[dict]:
    """Programme 2's settings when it is to go out, else None. DVB-S2 and
    ATSC 3.0 alike: in both the stream reaching the modulator is a
    constant-rate TS with nulls in it, and merge only takes nulls."""
    car = config.get("carousel") or {}
    if not car.get("enabled"):
        return None
    return car


def carousel_dir() -> Path:
    car = config.get("carousel") or {}
    return MEDIA_DIR / car["folder"] if car.get("folder") else MEDIA_DIR


def carousel_stills() -> list:
    try:
        return sorted(f.name for f in carousel_dir().iterdir()
                      if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")
                      and not f.name.startswith("."))
    except OSError:
        return []


def teletext_on() -> Optional[dict]:
    """The teletext settings when teletext goes out: switched on, DVB (an
    ATSC 3.0 receiver has no use for it), and tsprio building the stream,
    since tsprio is what sends it."""
    t = {**DEFAULT_CONFIG["teletext"], **(config.get("teletext") or {})}
    enc = config.get("encoder") or {}
    if not t.get("on") or is_atsc3():
        return None
    if not (iq_mode() or enc.get("sound_priority", True)):
        return None
    return t


def teletext_bps() -> int:
    t = teletext_on()
    return int(float(t["kbps"]) * 1000) if t else 0


def teletext_pages_dir() -> Path:
    """config/teletext/, given the starter pages the first time, and any
    starter page it has never had since (a new one in an update). A page
    there is never overwritten: once it is yours, it stays yours. Deleting
    a starter page there brings it back; to take one off air, empty it of
    rows or give it a page number you never use."""
    TTX_DIR.mkdir(parents=True, exist_ok=True)
    for f in sorted(TTX_STARTER.glob("*.tti")) if TTX_STARTER.is_dir() else []:
        dest = TTX_DIR / f.name
        if not dest.exists():
            shutil.copyfile(f, dest)
    return TTX_DIR


def teletext_args() -> str:
    t = teletext_on()
    if not t:
        return ""
    ident = config["identity"]
    epg = config.get("epg") or {}
    service = (t.get("name") or "LynxFax")[:8]
    initial = str(t.get("initial") or "100")
    return (f" --ttx-dir {shlex.quote(str(teletext_pages_dir()))}"
            f" --ttx-pid {int(t['pid'])} --ttx-kbps {float(t['kbps']):g}"
            f" --ttx-service {shlex.quote(service)} --pmt-pid {int(ident['pmt_pid'])}"
            f" --ttx-initial {shlex.quote(initial)}")


RX2M_CODECS = ("es8316", "es8388", "es8328")


def rx2m_settings() -> dict:
    return {**DEFAULT_CONFIG["rx2m"], **(config.get("rx2m") or {})}


def rx2m_card() -> str:
    """The ALSA id of the board's own codec, from /proc/asound/cards (lines
    such as " 1 [rockchipes8316c]: ..."), or "" if there is none."""
    try:
        text = Path("/proc/asound/cards").read_text()
    except OSError:
        return ""
    for line in text.splitlines():
        m = re.match(r"\s*\d+\s+\[([^\]\s]+)\s*\]:\s*(.*)", line)
        if m and any(c in (m.group(1) + " " + m.group(2)).lower() for c in RX2M_CODECS):
            return m.group(1)
    return ""


def rx2m_cards() -> list:
    """Every sound card there is, as "id: name", for the page."""
    try:
        text = Path("/proc/asound/cards").read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*\d+\s+\[([^\]\s]+)\s*\]:\s*(.*)", line)
        if m:
            out.append(f"{m.group(1)}: {m.group(2).strip()}")
    return out


def rx2m_device(r: Optional[dict] = None) -> str:
    r = r or rx2m_settings()
    dev = str(r.get("device") or "auto").strip()
    if dev != "auto":
        return dev
    card = rx2m_card()
    return f"plughw:CARD={card},DEV=0" if card else ""


def rx2m_why_not(r: Optional[dict] = None) -> str:
    """Why the 2m track cannot go out as set, or "" if it can."""
    r = r or rx2m_settings()
    if not config.get("use_switcher", True):
        return "Needs the switcher (use_switcher)"
    if not rx2m_device(r):
        return "No analogue input found (no ES8316/ES8388 sound card)"
    return ""


def rx2m_on() -> Optional[dict]:
    """The 2m track's settings, with "dev", when it goes out."""
    r = rx2m_settings()
    if not r.get("on") or rx2m_why_not(r):
        return None
    return {**r, "dev": rx2m_device(r)}


def rx2m_switcher_args() -> str:
    r = rx2m_on()
    if not r:
        return ""
    cmds = [str(c) for c in (r.get("amixer") or []) if str(c).strip()]
    return (f" --rx2m-device {shlex.quote(r['dev'])}"
            f" --rx2m-channel {shlex.quote(r.get('channel') or 'stereo')}"
            f" --rx2m-band {'wide' if r.get('band') == 'wide' else 'speech'}"
            f" --rx2m-gain-db {float(r.get('gain_db') or 0):g}"
            f" --rx2m-gate-db {float(r.get('gate_db', -50.0)):g}"
            + (f" --rx2m-amixer {shlex.quote(json.dumps(cmds))}" if cmds else ""))


def carousel_merge(rate: int = 0) -> str:
    """The tsp stage that puts programme 2 into the main stream's null
    packets (TSDuck merge), or "" when it is off. The live programme loses
    nothing: merge only ever takes a packet that would have been stuffing.
    rate is the multiplex's bit rate, for spacing programme 2's PMT."""
    car = carousel_on()
    if not car:
        return ""
    ident = config["identity"]
    name = car.get("name") or f"{config['callsign']} 4K"
    cmd = (f"python3 {shlex.quote(str(APP_DIR / 'carousel.py'))} "
           f"--dir {shlex.quote(str(carousel_dir()))} "
           f"--seconds {float(car.get('seconds', 60))} --keyframe {float(car.get('keyframe_s', 10))} "
           f"--qp {int(car.get('qp', 34))} --delay {float(car.get('delay_s', 4.0))} "
           f"--service-id {int(car['service_id'])} --name {shlex.quote(name)} "
           f"--provider {shlex.quote(config.get('provider') or '')} "
           f"--tsid {ident['ts_id']} --onid {ident['original_network_id']} "
           + (f"--epg {shlex.quote(str(EPG_CAROUSEL_XML))} " if carousel_guide() else "")
           + "2>>/tmp/lynx-carousel.log")
    stage = f"-P merge {shlex.quote(cmd)} --max-queue 4000 --no-smoothing --restart "
    # Programme 2's PMT, sent steadily by Lynx-Tx rather than by the
    # carousel. The carousel's own copies queue behind each new still in the
    # merge (a 4K keyframe squeezed into the main stream's spare packets) and
    # came out in bursts: 14 in 15 s, all within one second (10 Nov 2026,
    # tools/ts_tables.py on a ROCK 5C), where TR 101 290 allows 0.5 s between
    # them. A receiver joining between bursts did not know programme 2
    # existed: mpv on Lynx Rx offered it only by luck. Its copies are
    # nulled, and a fixed PMT goes out ten times a second in spare packets.
    # --inter-packet, not --bitrate: at that point tsp does not know the
    # stream's bit rate yet, and inject refused to start without it, taking
    # the whole transmission down (10 Nov 2026). Ten a second at this rate.
    every = max(10, int((rate or 4_000_000) / (188 * 8) / 10))
    stage += (f"-P filter --negate --pid {CAROUSEL_PMT_PID} --stuffing "
              f"-P inject {shlex.quote(str(write_carousel_pmt(car)))} "
              f"--pid {CAROUSEL_PMT_PID} --inter-packet {every} ")
    if carousel_guide():
        # After the merge, where programme 2's SDT entry first exists: say it
        # has now and next (ffmpeg writes the flag off, as for programme 1).
        stage += f"-P sdt --service-id {int(car['service_id'])} --eit-pf 1 "
    return stage


def write_carousel_pmt(car) -> Path:
    """Programme 2's PMT as TSDuck XML: one HEVC picture, which also
    carries the PCR, exactly what carousel.py's FFmpeg writes."""
    CAROUSEL_PMT_XML.parent.mkdir(parents=True, exist_ok=True)
    CAROUSEL_PMT_XML.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<tsduck>\n'
        f'  <PMT version="0" current="true" service_id="{int(car["service_id"])}" '
        f'PCR_PID="0x{CAROUSEL_VIDEO_PID:X}">\n'
        f'    <component elementary_PID="0x{CAROUSEL_VIDEO_PID:X}" stream_type="0x24"/>\n'
        '  </PMT>\n</tsduck>\n')
    return CAROUSEL_PMT_XML


def carousel_guide() -> bool:
    """Programme 2's now and next (the still showing, the one after) goes
    out whenever the carousel does and the stream carries the time, which
    eitinject needs. DVB only, like the guide."""
    return bool(carousel_on() and (config.get("epg") or {}).get("time", True)
                and not is_atsc3())


def build_nit() -> Optional[Path]:
    """The NIT as TSDuck XML, compiled to a section file for tsp.

    Carries the network name, the carrier's own delivery parameters
    (taken from the Modulation card, so it can never disagree with
    what is on air) and the LCN. Returns None if disabled or if the
    table will not compile - better no NIT than a broken one.
    """
    ident = config["identity"]
    if not ident.get("nit", True):
        nit_status.update(ok=False, detail="Disabled")
        return None
    m = config["modulation"]
    stype = _SERVICE_TYPE_CODE.get(ident["service_type"], 0x01)
    sid = ident["service_id"]
    lcn = ""
    vis = "true" if ident.get("lcn_visible", True) else "false"
    car = carousel_on()
    services = f'        <service service_id="{sid}" service_type="{stype}"/>\n'
    if car:
        services += f'        <service service_id="{car["service_id"]}" service_type="31"/>\n'
    if ident.get("lcn"):
        lcns = (f'        <service service_id="{sid}" logical_channel_number="{int(ident["lcn"])}" '
                f'visible_service="{vis}"/>\n')
        if car and car.get("lcn"):
            lcns += (f'        <service service_id="{car["service_id"]}" '
                     f'logical_channel_number="{int(car["lcn"])}" visible_service="{vis}"/>\n')
        lcn = (f'      <private_data_specifier_descriptor private_data_specifier="EACEM"/>\n'
               f'      <eacem_logical_channel_number_descriptor>\n'
               f'{lcns}'
               f'      </eacem_logical_channel_number_descriptor>\n')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<tsduck>\n'
        f'  <NIT version="0" current="true" network_id="{ident["network_id"]}" actual="true">\n'
        f'    <network_name_descriptor network_name={quoteattr(ident["network_name"])}/>\n'
        f'    <transport_stream transport_stream_id="{ident["ts_id"]}" '
        f'original_network_id="{ident["original_network_id"]}">\n'
        f'      <service_list_descriptor>\n'
        f'{services}'
        f'      </service_list_descriptor>\n'
        f'      <satellite_delivery_system_descriptor '
        f'frequency="{int(round(m["frequency_mhz"] * 1e6))}" orbital_position="0.0" '
        f'west_east_flag="east" polarization="{ident.get("polarization", "horizontal")}" '
        f'roll_off="{m["rolloff"]}" modulation_system="DVB-S2" '
        f'modulation_type="{_NIT_MODULATION.get(m["constellation"].upper(), "auto")}" '
        f'symbol_rate="{int(m["symbol_rate_ks"]) * 1000}" FEC_inner="{m["fec"]}"/>\n'
        f'{lcn}'
        f'    </transport_stream>\n  </NIT>\n</tsduck>\n')
    NIT_DIR.mkdir(parents=True, exist_ok=True)
    src, out = NIT_DIR / "nit.xml", NIT_DIR / "nit.bin"
    src.write_text(xml)
    r = subprocess.run(["tstabcomp", str(src), "-o", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        nit_status.update(ok=False, detail=(r.stderr or "tstabcomp failed").strip())
        print(f"[nit] not sent: {nit_status['detail']}")
        return None
    nit_status.update(ok=True, detail=f"{out.stat().st_size} bytes")
    return out


# ── The pipeline ──────────────────────────────────────────────

tx_proc: Optional[subprocess.Popen] = None
tx_lock = threading.Lock()
tx_started_at = 0.0
tx_last_command = ""


def hdmi_framerate(device: str) -> Optional[str]:
    """The HDMI input's real frame rate as a GStreamer fraction.

    The receiver does not enforce a framerate in caps: ask for 50/1
    and v4l2src agrees, then delivers 25. The encoder believes the
    caps, so take the truth from the DV timings instead.
    """
    try:
        out = subprocess.run(
            ["v4l2-ctl", "-d", device, "--query-dv-timings"],
            capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    m = re.search(r"\(([\d.]+) frames per second\)", out)
    if not m:
        return None
    f = float(m.group(1))
    for nominal in (24, 30, 60):        # 23.98, 29.97, 59.94
        if abs(f - nominal * 1000 / 1001) < 0.01:
            return f"{nominal * 1000}/1001"
    return f"{round(f)}/1"


_hdmi_cache = {"t": 0.0, "v": {}}


def _camera_live() -> bool:
    """The mixer's own word: is the HDMI input on air right now?"""
    try:
        with urllib.request.urlopen(SWITCHER_URL + "/status", timeout=1) as r:
            return json.loads(r.read()).get("camera") == "live"
    except Exception:
        return False


def hdmi_format() -> dict:
    """Never asked of the receiver while the camera is on air (the mixer
    says so): what it was is what it is. Otherwise cached for 60 s. The
    page asks every 2 s, and on this driver each query runs its
    lock-and-measure routine, which disturbed a capture on air (G8YTZ,
    18 Dec 2026)."""
    if _hdmi_cache["v"] and _camera_live():
        return _hdmi_cache["v"]
    if time.time() - _hdmi_cache["t"] < 60:
        return _hdmi_cache["v"]
    v = _hdmi_format()
    _hdmi_cache.update(t=time.time(), v=v)
    return v


def _hdmi_format() -> dict:
    """What the camera is actually sending, or {} when nothing is.

    The live signal timing (--query-dv-timings), not the capture format:
    with no signal the HDMI chip keeps reporting a leftover default format
    (640x480), and believing it made the whole programme 640x480 - a
    squashed test card and black media. No signal means {}, and each caller
    falls back to its own size (the switcher: 3840x2160).
    """
    try:
        r = subprocess.run(
            ["v4l2-ctl", "-d", config["video_device"], "--query-dv-timings"],
            capture_output=True, text=True, timeout=4)
        w = h = 0
        for line in r.stdout.split("\n"):
            if "Active width" in line:
                w = int(line.split(":")[1].strip() or 0)
            elif "Active height" in line:
                h = int(line.split(":")[1].strip() or 0)
        return {"width": w, "height": h} if r.returncode == 0 and w > 0 and h > 0 else {}
    except Exception:
        return {}


feeder_proc: Optional[subprocess.Popen] = None


def stop_feeder():
    """Stop whatever is writing to the loopback."""
    global feeder_proc
    if feeder_proc is not None:
        try:
            os.killpg(os.getpgid(feeder_proc.pid), signal.SIGTERM)
            feeder_proc.wait(timeout=4)
        except Exception:
            try:
                os.killpg(os.getpgid(feeder_proc.pid), signal.SIGKILL)
            except Exception:
                pass
        feeder_proc = None


def start_feeder(kind: str, filename: str):
    """Write a file into the loopback, forever.

    ffmpeg rather than anything cleverer: it decodes every format these
    files come in, converts and scales in one pass, and paces itself
    with -re so the loopback receives at real time rather than as fast
    as the disk can read.

    The format filter is not optional. A 10-bit file - which a Resolve
    export or an iPhone recording will be, whatever anybody remembers -
    written to a loopback expecting 8-bit fails outright, and a frame
    rate that disagrees with the encoder's produces a picture that
    plays at the wrong speed.
    """
    global feeder_proc
    stop_feeder()
    if kind == "camera":
        return

    path = MEDIA_DIR / filename
    if not path.exists():
        print(f"[feeder] {path} is not there")
        return

    enc = config["encoder"]
    size = f"{enc['width']}x{enc['height']}"
    fps = enc["fps"]

    if kind == "still":
        # -loop 1 turns one image into an endless stream. A still at
        # these rates is very nearly lossless: the bits all go into one
        # picture and almost nothing changes afterwards, which is why a
        # 4K test card looks better than 4K video at the same bitrate.
        src = ["-re", "-loop", "1", "-i", str(path)]
    else:
        # -stream_loop -1 repeats the file without anything noticing
        # the join.
        src = ["-re", "-stream_loop", "-1", "-i", str(path)]

    cmd = (["ffmpeg", "-loglevel", "warning"] + src +
           ["-vf", f"format=yuv420p,scale={size},fps={fps}",
            "-f", "v4l2", LOOPBACK_DEVICE])

    # stdin from /dev/null, and -nostdin: without either, ffmpeg
    # tries to read the terminal, gets suspended the moment it is
    # backgrounded, and writes nothing at all. Which looks exactly
    # like the feeder not starting.
    cmd.insert(1, "-nostdin")
    feeder_proc = subprocess.Popen(
        cmd, preexec_fn=os.setsid, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=None)
    print(f"[feeder] {kind}: {filename} -> {LOOPBACK_DEVICE}")
    # The loopback has no format until something writes one, and the
    # encoder's v4l2src fails on a device that has none. A moment here
    # saves a race that looks like the media source not working.
    # Four seconds, not one: at 4K ffmpeg spends a while opening the
    # file and scaling the first frame before it writes anything, and
    # an encoder that opens the loopback before then finds no format
    # and exits. Generous because the cost is a slow source change and
    # the alternative is a transmitter that quits.
    time.sleep(4.0)


def media_files() -> list:
    """Whatever is in the media folder, video and stills separately."""
    if not MEDIA_DIR.exists():
        return []
    out = []
    for p in sorted(MEDIA_DIR.iterdir()):
        if p.is_file():
            ext = p.suffix.lower()
            if ext in VIDEO_EXT:
                out.append({"name": p.name, "kind": "video"})
            elif ext in STILL_EXT:
                out.append({"name": p.name, "kind": "still"})
    return out


# ---- stills at a sensible size ---------------------------------------------
# A still is decoded and scaled by the processor when it is clicked. Phone
# photos of 4032 to 5712 pixels across took long enough that a click seemed
# to do nothing (8 GB ROCK, 7 Nov 2026). So each still is brought within
# 3840 x 2160 once, on upload (and the library once at start-up), turned the
# right way up from its EXIF, and the original kept in .originals/.
STILL_MAX = (3840, 2160)
ORIGINALS = ".originals"


def fit_still(path: Path) -> str:
    """Shrink one still to STILL_MAX if bigger, upright. Returns what was done."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return "no Pillow"
    try:
        with Image.open(path) as im:
            rotated = (im.getexif() or {}).get(0x0112, 1) not in (1, None)
            if im.width <= STILL_MAX[0] and im.height <= STILL_MAX[1] and not rotated:
                return ""
            fmt = im.format
            out = ImageOps.exif_transpose(im)
            out.thumbnail(STILL_MAX, Image.LANCZOS)
            keep = path.parent / ORIGINALS
            keep.mkdir(exist_ok=True)
            if not (keep / path.name).exists():
                shutil.copy2(path, keep / path.name)
            tmp = path.with_name(f".{path.name}.fit")
            if fmt == "JPEG":
                out.convert("RGB").save(tmp, "JPEG", quality=92)
            else:
                out.save(tmp, fmt or "PNG")
            os.replace(tmp, path)
            return f"{im.width}x{im.height} -> {out.width}x{out.height}"
    except Exception as e:
        return f"left as it is ({e})"


def fit_library():
    """Once at start-up: every still in the library within STILL_MAX."""
    for f in media_files():
        if f["kind"] == "still" and f["name"] != _on_air_file():
            done = fit_still(MEDIA_DIR / f["name"])
            if done:
                print(f"[media] {f['name']}: {done}")


_probe_cache: dict = {}


def probe_media(path: Path) -> dict:
    """What a file actually is - not what its name says.

    "Ayo4k.MOV" turned out to be 1080p HLG at 30 fps, and an iPhone file
    carries its thumbnail as a second "video" stream; both are things to
    know before putting a file on air. Cached by size and time, because
    ffprobe on a 6 GB file is not free.
    """
    st = path.stat()
    key = (path.name, st.st_size, int(st.st_mtime))
    if key in _probe_cache:
        return _probe_cache[key]
    info = {"ok": False}
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,profile,width,height,r_frame_rate,"
             "pix_fmt,color_transfer:stream_disposition=attached_pic:"
             "format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
        d = json.loads(r.stdout or "{}")
        streams = d.get("streams", [])
        video = [x for x in streams if x.get("codec_type") == "video"
                 and not (x.get("disposition") or {}).get("attached_pic")]
        audio = [x for x in streams if x.get("codec_type") == "audio"]
        if video:
            v = video[0]
            num, _, den = (v.get("r_frame_rate") or "0/1").partition("/")
            fps = float(num) / float(den or 1) if float(den or 1) else 0.0
            tr = v.get("color_transfer", "")
            info = {
                "ok": True,
                "codec": v.get("codec_name", ""),
                "profile": v.get("profile", ""),
                "width": v.get("width", 0), "height": v.get("height", 0),
                "fps": round(fps, 3),
                "bits": 10 if "10" in (v.get("pix_fmt") or "") else 8,
                "hdr": {"arib-std-b67": "HLG", "smpte2084": "PQ"}.get(tr, ""),
                "audio": audio[0].get("codec_name", "") if audio else "",
                "duration": float((d.get("format") or {}).get("duration") or 0),
            }
    except Exception as e:
        info = {"ok": False, "error": str(e)}
    _probe_cache[key] = info
    return info


def _media_name(name: str) -> str:
    """A bare file name with an extension we play - nothing else."""
    n = unquote(name).strip()
    if not n or n.startswith(".") or "/" in n or "\\" in n:
        raise HTTPException(400, "bad file name")
    if Path(n).suffix.lower() not in VIDEO_EXT | STILL_EXT:
        raise HTTPException(400, "not a video or still this can play")
    return n


def _on_air_file() -> str:
    src = config["source"]
    return src["file"] if src["kind"] != "camera" and tx_running() else ""


# ── The mixer: always running ─────────────────────────────────
# switcher.py (camera | media -> one HEVC encoder) used to be the first stage
# of the TX pipeline, so every key-up, Apply or mode change tore it down and
# built it again - re-opening HDMI in and grabbing fresh 4K frame buffers
# each time. That teardown is what set off the ROCK's memory corruption on
# 19 Oct 2026. Now it starts with Lynx-Tx and keeps running, like a vision
# mixer, sending its stream to a local UDP port; TX On/Off starts and stops
# only the chain behind it. It is rebuilt only when what it is built with
# changes (picture size, GOP, the rate after a modulation change).
MIXER_PORT = 5800
mixer_plan: dict = {}          # filled by build_pipeline: "core" and "start"
mixer_proc = None
mixer_core = ""
mixer_lock = threading.RLock()


def mixer_running() -> bool:
    return mixer_proc is not None and mixer_proc.poll() is None


def stop_mixer():
    global mixer_proc
    with mixer_lock:
        if mixer_proc is not None:
            try:
                os.killpg(os.getpgid(mixer_proc.pid), signal.SIGTERM)
                mixer_proc.wait(timeout=8)
            except Exception:
                try:
                    os.killpg(os.getpgid(mixer_proc.pid), signal.SIGKILL)
                except Exception:
                    pass
            mixer_proc = None
        subprocess.run(["pkill", "-f", "switcher.py"], capture_output=True)


def _core_key(core):
    return re.sub(r" --syslog \S+", "", core or "")


def ensure_mixer() -> bool:
    """Start the mixer, or rebuild it if what it is built with has changed.
    True if it was (re)started - give it a moment before relying on it."""
    global mixer_proc, mixer_core
    if not config.get("use_switcher", True):
        stop_mixer()
        return False
    with mixer_lock:
        if not mixer_plan:
            try:
                build_pipeline()                  # fills mixer_plan
            except Exception as e:
                print(f"[mixer] cannot plan: {e}")
                return False
        # --syslog is applied to the running mixer live (/syslog): never a
        # reason to rebuild it (that took it off air, 18 Dec 2026)
        if mixer_running() and _core_key(mixer_core) == _core_key(mixer_plan["core"]):
            return False
        if mixer_running():
            was, now = mixer_core.split(" --"), mixer_plan["core"].split(" --")
            diff = [f"--{x}" for x in now if x not in was]
            print(f"[mixer] settings changed - rebuilding: {' '.join(diff)[:200]}")
        stop_mixer()
        mixer_core = mixer_plan["core"]
        mixer_proc = subprocess.Popen(
            mixer_plan["start"], shell=True, preexec_fn=os.setsid,
            stdout=subprocess.DEVNULL, stderr=open("/tmp/lynx-mixer.log", "wb"))
        print(f"[mixer] started: {mixer_core[:100]}...")
        return True


def mixer_watch():
    """Start the mixer with Lynx-Tx, and bring it back if it ever dies."""
    time.sleep(3)
    while True:
        try:
            if config.get("use_switcher", True) and not mixer_running():
                if mixer_proc is not None:
                    print(f"[mixer] stopped (exit {mixer_proc.returncode}) - restarting; "
                          "see /tmp/lynx-mixer.log")
                mixer_plan.clear()                # fresh plan: HDMI may have changed
                ensure_mixer()
            elif mixer_running() and _mixer_frozen():
                # alive but its main loop has stopped (18 Dec 2026: frozen
                # 2.5 minutes on a stuck HDMI receiver, then it crashed):
                # restart it now rather than wait for that
                print("[mixer] not responding (its main loop stopped) - restarting")
                stop_mixer()
                mixer_plan.clear()
                ensure_mixer()
        except Exception as e:
            print(f"[mixer] watch: {e}")
        time.sleep(5)


_frozen = {"since": None}


def _mixer_frozen() -> bool:
    """True once the mixer's main loop has not ticked for 15 s, seen twice
    running (its control port answers from a thread of its own). A mixer
    too old to report it is never called frozen."""
    try:
        with urllib.request.urlopen(SWITCHER_URL + "/status", timeout=3) as r:
            age = json.loads(r.read()).get("loop_age")
    except Exception:
        _frozen["since"] = None
        return False
    if age is None or age < 15:
        _frozen["since"] = None
        return False
    if _frozen["since"] is None:
        _frozen["since"] = time.monotonic()
        return False
    return True


def mixer_keyframe(delay: float):
    """Ask for a keyframe once the chain behind the mixer is listening, so
    the receiver locks at once rather than at the next one in the GOP."""
    time.sleep(delay)
    switcher_call("POST", "/keyframe")


def build_pipeline(dry: bool = False) -> str:
    """The whole chain as one shell command.

    dry: For stream out with the transmitter off. The same stream, paced
    by the clock and thrown away after the tap: no SDR, no PA, no RF.

    Built fresh each time rather than kept as a template: the rates
    depend on the modulation, the source depends on what is selected,
    and a stale command line is a fault that takes an evening to find.
    """
    enc = config["encoder"]
    m = config["modulation"]
    src = config["source"]

    # The modulator's own figure when we can get it, ours when we
    # cannot. Never the web page's "TS Rate Available" - that has been
    # seen to differ from what the modulator asks for.
    # In ATSC 3.0 the modulator is ours, and its rate is exact (atsc3mod).
    atsc3 = is_atsc3()
    iq = iq_mode()
    if atsc3:
        rate = atsc3mod.ts_rate(config["atsc3"])
    elif iq:
        # DVB-S2 from the ROCK: our own modulator, so its rate is exact too.
        rate = dvbs2mod.ts_rate(m)
    else:
        rate = read_libre_bitrate() or ts_bitrate(
            m["symbol_rate_ks"], m["constellation"], m["fec"], m["pilots"])

    # What is left after audio and the overhead the stream genuinely
    # needs - not a fraction anybody chooses.
    #
    # PSI is small and periodic: a PAT and PMT every 200 ms, an SDT
    # every second, a few kb/s in total. The rest of the headroom is
    # stuffing, and it has to be there: the modulator wants its buffer
    # kept full, and an encoder allowed to fill the pipe exactly will
    # starve it on every keyframe. 8% is enough to ride a GOP at these
    # rates and small enough not to waste the channel.
    audio_bps = (enc["audio_bitrate"] + 8000
                 if config.get("use_switcher", True) or
                 (enc["audio"] and src["kind"] != "still") else 0)
    psi_bps = 12000
    # The slack: how far ahead of need the pictures travel (ffmpeg's
    # -max_delay). More rides out encoder overshoots, but every receiver
    # has to hold it: a 2014 Sony Bravia was happy at 0.4 s and gave up
    # ("scrambled or cannot be decoded") at 1.0 s and above. So it is a
    # setting, encoder.slack, and the trim in switcher.py scales with it.
    slack = float(enc.get("slack", 0.6))
    # 85%: the rest is headroom for the encoder's brief excursions above
    # its cap, so sound and tables always find room in the channel.
    # The picture's share of what sound and tables leave (encoder.
    # picture_share, default 0.85); the rest is fixed headroom for the
    # encoder's overshoots - steadier than leaning on the trim alone,
    # which hunted when pushed to react faster.
    # With frame-by-frame rate control (encoder.rate_control: buffer) the
    # encoder no longer overshoots, so the picture can have far more of the
    # channel: encoder.picture_share_rc, default 0.92.
    # Hybrid (encoder.rate_control: hybrid): the encoder keeps its own rate
    # control and adaptive quantisation, and ratectl.py only raises its QP
    # floor, frame by frame, when the receiver's buffer is threatened. It
    # uses picture_share like cbr - raise that once hybrid has proved itself.
    rate_control = enc.get("rate_control", "cbr")
    if rate_control not in ("cbr", "buffer", "hybrid"):
        rate_control = "cbr"
    if rate_control == "hybrid" and not hybrid_capable():
        rate_control = "cbr"            # stock plugin: see hybrid_capable()
    share = (float(enc.get("picture_share_rc", 0.92)) if rate_control == "buffer"
             else float(enc.get("picture_share", 0.85)))
    # Room kept for programme 2 while it is on: the live picture is set as
    # if the channel were this much smaller, so the stills always find
    # spare packets, whatever the live picture is doing. Capped at a third
    # of the channel so a typo cannot starve the live programme.
    car = carousel_on()
    reserve_bps = (min(int(float(car.get("reserve_kbps", 300)) * 1000), rate // 3)
                   if car else 0)
    pic_rate = rate - reserve_bps - teletext_bps()
    video_bps = int((pic_rate - audio_bps - psi_bps) * share)
    # What the picture can really carry, in encoder bits per second - the
    # rate the hybrid controller models the receiver's buffer draining at.
    # Counted in 188-byte packets as tsprio sends them: sound (one PES per
    # 21 ms AAC frame, ~3.5 packets each), PCR-only packets every 35 ms and
    # tables come first; the picture gets the rest, at 184 payload bytes a
    # packet, less a PES header and half a packet of stuffing per frame;
    # then 3% margin. (Taking rate - sound - tables with no overheads, as
    # first tried, was ~6% optimistic: pictures went up to 0.6 s late.)
    # Independent of picture_share, so a bigger share means the floor works
    # harder - not that the controller believes there is more channel.
    pkts = pic_rate / 1504.0
    # One PES per codec frame: AAC 1024 samples (21 ms), AC-3 1536 (32 ms).
    aac_fps = 48000 / (1536.0 if enc.get("audio_format") == "5.1" else 1024.0)
    sound_pkts = aac_fps * ((enc["audio_bitrate"] / 8 / aac_fps + 21) / 184 + 0.6)
    pic_pkts = pkts - sound_pkts - 1 / 0.035 - 12
    picture_channel_bps = int((pic_pkts * 184 * 8 - 25 * (20 + 92) * 8) * 0.97)
    # Hybrid: the encoder's own target must sit INSIDE that channel. With
    # it set from picture_share it was ~1% above, so the encoder always
    # wanted more than the channel carries; every frame the floor held back
    # it then tried to win back (its CBR running "under budget"), and with
    # the floor at 30 the two controllers fought for minutes on end with
    # the floor pinned at 43+. Aim the encoder at 97% of the real channel (itself 3% under the true figure)
    # (encoder.hybrid_aim): the floor is then for bursts only.
    if rate_control == "hybrid":
        video_bps = int(picture_channel_bps * float(enc.get("hybrid_aim", 0.97)))
    # AC-3 2.0 (a stereo source on air in 5.1 mode) leaves part of the 5.1
    # sound's share free: the switcher hands it to the picture while 2.0 is
    # on (G8YTZ, 17 Dec 2026). The channel above is planned for 5.1.
    stereo_br = int(enc.get("audio_bitrate_stereo", 192000))
    spare = max(0, enc["audio_bitrate"] - stereo_br) if enc.get("audio_format") == "5.1" else 0
    rc_bonus = int(spare * 0.97)               # as picture_channel_bps: whole packets, 3% margin
    video_bonus = (int(rc_bonus * float(enc.get("hybrid_aim", 0.97))) if rate_control == "hybrid"
                   else int(spare * share))

    w, h, fps = enc["width"], enc["height"], enc["fps"]
    reader = ""
    stream_in = "-"
    media_audio = None

    # -- the source ------------------------------------------------
    #
    # Always a v4l2 device. The camera is one; everything else arrives
    # through the loopback, written by the feeder above. That keeps the
    # encoder pipeline identical whatever is playing, and means a
    # source change is a feeder restart rather than a different
    # pipeline that has to be got right separately.
    if src["kind"] == "camera":
        device = config["video_device"]
        fmt = _hdmi_format()          # fresh at key-up, never the page's cache
        if fmt.get("width"):
            w, h = fmt["width"], fmt["height"]
        # NV16 is what the HDMI receiver gives; asking for anything
        # else makes GStreamer insert a converter that runs in
        # software at 4K.
        framerate = hdmi_framerate(device) or f"{fps}/1"
        caps = (f"video/x-raw,format=NV16,width={w},height={h},"
                f"framerate={framerate}")
    else:
        device = LOOPBACK_DEVICE
        # The feeder writes yuv420p, so that is what comes out.
        # No framerate in the caps. A loopback does not advertise one,
        # and asking for it makes v4l2src fail negotiation silently -
        # the pipeline opens, gets EOS immediately, and the whole
        # transmitter exits a few seconds later with nothing anywhere
        # saying why. The feeder paces at the right rate already.
        caps = f"video/x-raw,format=I420,width={w},height={h}"

    # videoconvert between the loopback and the encoder: mpph265enc
    # takes NV12 or NV16, and the feeder writes I420. Without it the
    # pipeline fails to negotiate and stops with nothing more useful
    # than "not-negotiated (-4)".
    if config.get("use_switcher", True):
        # The switcher reads its own sources and works out for itself
        # whether a clip is a video or a still: the single-source checks
        # below would only refuse things it handles (a PNG left recorded
        # as "video" stopped key-up altogether).
        video_in = ""
    elif src["kind"] == "camera":
        video_in = f"v4l2src device={device} ! {caps}"
    elif src["kind"] == "still":
        # A still never changes, so it is decoded, converted and scaled
        # ONCE, and imagefreeze hands the encoder that same frame 25
        # times a second - no feeder, no loopback, next to no CPU. The
        # old route had ffmpeg decode the whole 4K PNG again for every
        # frame, in software, which no 4K still could keep up with.
        # videoscale letterboxes rather than stretches an odd shape.
        still = MEDIA_DIR / src["file"]
        # The picture's own size, not the encoder default: a 4K test
        # card goes out as 4K. Rounded down to even numbers, which the
        # encoder needs, and capped at UHD.
        info = probe_media(still) if still.exists() else {}
        if info.get("width") and info.get("height"):
            w = min(int(info["width"]), 3840) // 2 * 2
            h = min(int(info["height"]), 2160) // 2 * 2
        video_in = (f"filesrc location={shlex.quote(str(still))} ! decodebin ! "
                    f"videoconvert ! videoscale ! "
                    f"video/x-raw,format=NV12,width={w},height={h},pixel-aspect-ratio=1/1 ! "
                    f"imagefreeze is-live=true ! video/x-raw,framerate=25/1")
    elif src["kind"] == "video":
        # ffmpeg reads the file and repackages it as a transport stream -
        # no decoding (-c copy) - at real speed (-re), looping for ever
        # with timestamps that carry on across the join (-stream_loop).
        # GStreamer decodes that in hardware (mppvideodec, about 12x real
        # time for 4K HEVC) and feeds the encoder. Sound comes from the
        # same stream, so it cannot drift; the old route read the file
        # twice and the two copies wandered apart.
        #
        # Each branch starts with its parser, straight after the demuxer:
        # the parser only accepts its own kind of stream, so the video
        # branch always gets the video and the audio branch the audio.
        media = MEDIA_DIR / src["file"]
        info = probe_media(media) if media.exists() else {}
        if not info.get("ok"):
            raise HTTPException(400, f"{src['file']}: cannot read this file")
        parser = {"hevc": "h265parse", "h264": "h264parse"}.get(info["codec"])
        if not parser:
            raise HTTPException(400, f"{src['file']}: {info['codec']} cannot be "
                                     "decoded in hardware - export it as H.265 or H.264")
        if info.get("bits") == 10:
            raise HTTPException(400, f"{src['file']}: 10-bit - export it as "
                                     "8-bit (H.265 Main), the house standard")
        media_audio = {
            "aac": "aacparse ! queue ! avdec_aac",
            "mp3": "mpegaudioparse ! queue ! avdec_mp3",
            "ac3": "ac3parse ! queue ! avdec_ac3",
            "eac3": "ac3parse ! queue ! avdec_eac3",
        }.get(info.get("audio", ""))
        reader = (f"ffmpeg -nostdin -loglevel warning -re -stream_loop -1 "
                  f"-i {shlex.quote(str(media))} -map 0:v:0 "
                  f"{'-map 0:a:0 ' if media_audio else ''}"
                  f"-c copy -f mpegts - | ")
        video_in = (f"fdsrc ! tsdemux name=td td. ! {parser} ! "
                    f"queue max-size-time=3000000000 max-size-bytes=0 max-size-buffers=0 ! "
                    f"mppvideodec ! video/x-raw,format=NV12")
    else:
        video_in = (f"v4l2src device={device} ! {caps} ! "
                    f"videoconvert ! video/x-raw,format=NV12")

    # -- encode and mux --------------------------------------------
    # header-mode=each-idr and config-interval=-1 together repeat the
    # parameter sets at every keyframe. A decoder joining mid-stream
    # has everything it needs within one GOP rather than waiting for a
    # sequence header that may never come again.
    if config.get("use_switcher", True):
        # The normal mode: an ATEM-style programme bus, Camera | Media,
        # cut cleanly in front of one encoder that never stops
        # (switcher.py, beside this file). It writes the programme
        # transport stream to stdout, so from here on the chain is the
        # same as for any source: the remux with our IDs, the NIT, the
        # pacing, the LibreSDR. "use_switcher: false" in the config falls
        # back to the single-source modes below.
        #
        # Programme size: the setting, or ("auto") the HDMI input, UHD with
        # no signal (the Camera input shows colour bars until one arrives).
        # Fixed at 1080 or 2160, a camera of another size is scaled to it
        # by the switcher, as clips are.
        size = config["encoder"].get("programme_size", "auto")
        if size == "1080":
            w, h = 1920, 1080
        elif size == "2160":
            w, h = 3840, 2160
        else:
            fmt = _hdmi_format()      # fresh at key-up, never the page's cache
            w, h = (fmt["width"], fmt["height"]) if fmt.get("width") else (3840, 2160)
        # Stream out's H.264 decodes at this size natively, untouched.
        streamout.programme_size = (w, h)
        clip = src.get("file") or ""
        if clip and not (MEDIA_DIR / clip).is_file():
            clip = ""
        # Only cam or med: a config from another build (the Orange Pi had
        # "s1" from the multi-input mixer, 18 Dec 2026) stopped the mixer at
        # every start, so anything else falls back.
        start = src.get("program")
        if start not in ("cam", "med"):
            start = "med" if src["kind"] in ("video", "still") and clip else "cam"
        # The mixer runs all the time (see ensure_mixer): what it is BUILT
        # with is compared, not which clip or input it started on, so a cut
        # or a clip change never rebuilds it - only a new size, GOP or rate.
        core = (f"python3 {shlex.quote(str(APP_DIR / 'switcher.py'))} "
                f"--media-dir {shlex.quote(str(MEDIA_DIR))} "
                f"--udp 127.0.0.1:{MIXER_PORT} --bps {video_bps} "
                f"--gop {enc['gop']} --qp-floor {int(enc.get('qp_floor', 34))} --audio-bitrate {enc['audio_bitrate']} "
                f"--audio-format {'5.1' if enc.get('audio_format') == '5.1' else 'stereo'} --slack {slack} "
                f"--rc {rate_control} "
                f"--rc-rate {picture_channel_bps} "
                f"--audio-bitrate-stereo {stereo_br} "
                f"--video-bonus-stereo {video_bonus} --rc-bonus-stereo {rc_bonus} "
                f"--hdmi-sound-delay-ms {int(enc.get('hdmi_sound_delay_ms', 0))} "
                f"--look {float(enc.get('look_ahead', 0.5))} "
                f"--rc-target {float(enc.get('rc_target', 0.3))} "
                f"--width {w} --height {h} "
                f"--callsign {shlex.quote(str(config.get('callsign') or ''))} "
                f"--fallback {'bars' if config.get('fallback_picture') == 'bars' else 'slate'} "
                f"{'' if config.get('frame_store', True) else '--no-frame-store '}"
                f"--syslog {shlex.quote(str(config.get('syslog_server') or ''))} "
                f"--video-device {shlex.quote(config['video_device'])} "
                f"--audio-device {shlex.quote(config['audio_device'])}")
        # The chat room and the 2m receivers are not part of what the mixer
        # is built with: they change on the fly (POST /chat, POST /rx2m),
        # never rebuilding the mixer.
        room = chat_room()
        mixer_plan.update(core=core, start=core
                          + (f" --media {shlex.quote(clip)}" if clip else "")
                          + f" --start {start}"
                          + f" --chat-hidden {shlex.quote(str(CHAT_HIDDEN))}"
                          + (f" --chat-room {shlex.quote(room)}" if room else "")
                          + rx2m_switcher_args())
        parts = []
        # The reserve between mixer and chain: 2 s of stream at most (in
        # 188-byte packets), so a slow start can never build a backlog that
        # delays everything on air - before, a pipe held a fraction of that.
        fifo = max(2000, int(rate * 2 / 8 / 188))
        stream_in = (f"'udp://127.0.0.1:{MIXER_PORT}?fifo_size={fifo}"
                     f"&overrun_nonfatal=1&buffer_size=4194304'")
        want_audio = True
    else:
        parts = [
            (reader if src["kind"] == "video" else "") +
            f"gst-launch-1.0 -e -q {video_in} ! "
            f"mpph265enc rc-mode=cbr bps={video_bps} bps-max={video_bps} "
            f"qp-max=51 qp-max-i=51 qp-init=34 qp-min=34 qp-min-i=34 max-reenc=2 gop={enc['gop']} "
            f"header-mode=each-idr ! h265parse config-interval=-1 ! queue max-size-time=3000000000 max-size-bytes=0 max-size-buffers=0 ! mux."
        ]
        # Audio follows video.
        #
        # The camera's audio arrives on the HDMI receiver's ALSA device; a
        # video file carries its own. A still has none at all, and encoding
        # silence against a video clock that has no natural rate produces
        # exactly the drift it sounds like.
        #
        # The file is read a second time here rather than being carried
        # through the loopback with the video, because this kernel has no
        # snd-aloop to carry it. A decode of an already-open local file is
        # cheap, and the alternative is a named pipe arrangement that wants
        # designing rather than bolting on.
        want_audio = enc["audio"] and src["kind"] != "still"
        if want_audio and src["kind"] == "camera":
            parts.append(
                f" alsasrc device={config['audio_device']} ! "
                f"audio/x-raw,rate=48000,channels=2 ! audioconvert ! "
                f"avenc_aac bitrate={enc['audio_bitrate']} ! aacparse ! queue max-size-time=3000000000 max-size-bytes=0 max-size-buffers=0 ! mux.")
        elif want_audio and src["kind"] == "video" and not media_audio:
            want_audio = False          # the file has no sound to send
        elif want_audio:
            parts.append(
                f" td. ! {media_audio} ! "
                f"audioconvert ! audioresample ! "
                f"audio/x-raw,rate=48000,channels=2 ! "
                f"avenc_aac bitrate={enc['audio_bitrate']} ! aacparse ! queue max-size-time=3000000000 max-size-bytes=0 max-size-buffers=0 ! mux.")
        parts.append(" mpegtsmux name=mux ! fdsink fd=1")

    # -- remux to the exact rate, with our IDs and PIDs ------------
    # The maps make the output order fixed - video first, audio second
    # - whatever order mpegtsmux delivered them in, so the streamids
    # always land on the right stream.
    ident = config["identity"]
    streamids = f"-streamid 0:{ident['video_pid']}"
    if want_audio:
        streamids += f" -streamid 1:{ident['audio_pid']}"
    # Sound priority (tsprio.py, beside this file): ffmpeg stops building
    # the constant-rate stream and tsprio builds it instead, slot by slot -
    # tables, then sound that is due, then pictures, else nulls - writing
    # the PCR itself. When the encoder bursts, pictures wait, never sound.
    # On a burst test with today's method 93-252 of 375 sound blocks
    # arrived late; through tsprio, none. encoder.sound_priority: false
    # returns to ffmpeg's own constant-rate muxing.
    prio = APP_DIR / "tsprio.py"
    # Always in ATSC 3.0: tsprio builds the constant-rate stream at the
    # modulator's pull. ffmpeg's own -muxrate pads by the stream's clock
    # instead, and against the modulator's FIFO that backed up into the
    # camera capture: 13 frames in 10 s, 96% stuffing (16 Oct 2026).
    use_prio = (iq or bool(enc.get("sound_priority", True))) and prio.exists()
    # With priority, ffmpeg also passes each piece of sound on at once
    # (-pes_payload_size 0: every 21 ms) instead of gathering ~107 ms
    # blocks: sound that sets off 0.1 s behind arrives late whenever a
    # picture burst has used up the slack.
    muxrate = "-pes_payload_size 0 " if use_prio else f"-muxrate {rate} "
    parts.append(
        (f"ffmpeg -loglevel warning -analyzeduration 1000000 -f mpegts -i {stream_in}"
         if not parts else " | ffmpeg -loglevel warning -analyzeduration 1000000 -f mpegts -i -")
        + f" -map 0:v:0 -map '0:a:0?' -c copy -f mpegts {muxrate}"
        # AC-3 the DVB way (stream type 0x06 with an AC-3 descriptor), not
        # ATSC's 0x81: what DVB receivers (Enigma2, set-top boxes) look for.
        + ("-mpegts_flags system_b " if enc.get("audio_format") == "5.1" else "")
        + f""
        f"-metadata service_provider={shlex.quote(config['provider'])} "
        f"-metadata service_name={shlex.quote(config['callsign'])} "
        f"-mpegts_original_network_id {ident['original_network_id']} "
        f"-mpegts_transport_stream_id {ident['ts_id']} "
        f"-mpegts_service_id {ident['service_id']} "
        f"-mpegts_service_type {ident['service_type']} "
        f"-mpegts_pmt_start_pid {ident['pmt_pid']} "
        f"{streamids} -max_delay {int(slack * 1e6)} -pat_period 0.200 pipe:1")
    if use_prio:
        # --pace: how far tsprio may run ahead of real time to catch up. In
        # DVB-S2 1.002 (its default) stops tsp regulate's catch-up bursts
        # racing the clock. In ATSC 3.0 the DAC pulls at exactly real time,
        # and 0.2% meant a 100 ms upstream gap took 50 s to make good: the
        # buffers in front of the modulator sat near empty and the next gap
        # underran the DAC (stutter, lost packets at 4K, 16 Oct 2026). 5%
        # refills them in about 2 s; the DAC's pull and the buffers' size
        # still stop it running more than a fraction of a second ahead.
        pace = " --pace 1.05" if iq else ""
        # Time of day on PID 0x14 (TDT, TOT): see tsprio.py and the EPG and
        # Time card. An empty --tz sends none.
        epg = config.get("epg") or {}
        tz_arg = (epg.get("tz") or "Europe/London") if epg.get("time", True) else ""
        time_args = f" --tz {shlex.quote(tz_arg)}"
        if epg.get("country"):
            time_args += f" --tz-country {shlex.quote(epg['country'])}"
        parts.append(
            f" | python3 {shlex.quote(str(prio))} --rate {rate} --slack {slack} "
            f"--video-pid {ident['video_pid']} --audio-pid {ident['audio_pid']}{pace}"
            +
            f"{time_args}{teletext_args()}")

    # -- pace it ---------------------------------------------------
    # Deliberately above the modulator's figure. It wants its buffer
    # kept full; a small excess is discarded harmlessly, while
    # starvation shows up as missing video packets in a regular
    # pattern and a green screen at the far end.
    # -max_delay above is the slack between sending a frame and the
    # receiver needing it. The hardware encoder overshoots for a second or
    # more when a scene suddenly gets hard (measured: 3.85 Mb/s against a
    # 2.29 Mb/s cap); at 0.4 s of slack that broke the timing ("dts < pcr")
    # and receivers dropped sound. 2 s absorbs it, spreading the spike over
    # the next seconds, for about 1.6 s more delay. Set to 1.5 s once the
    # keyframes were capped (qp-min-i): 2 s plus giant keyframes was more
    # than some domestic receivers can hold.
    paced = int(rate * 1.006)
    # A small buffer: enough to smooth a GOP, not enough to add
    # noticeable delay. TSDuck's default held about 45 seconds.
    #
    # The NIT rides in place of stuffing packets, so the rate does not
    # move: about two a second, well inside DVB's 10 s maximum. The PAT
    # gains its pointer to PID 0x10 here too - ffmpeg's has none.
    #
    # Not in ATSC 3.0: the NIT is a DVB table (its delivery descriptor is
    # DVB-S2's), and an ATSC 3.0 receiver has no use for it.
    nit_stage = ""
    nit = None
    if atsc3:
        nit_status.update(ok=False, detail="Not sent in ATSC 3.0 mode (a DVB table)")
    else:
        nit = build_nit()
    if nit:
        every = max(10, int(rate / 1504 * 0.5))
        nit_stage = (f"-P pat --nit 0x10 "
                     f"-P inject {nit} --pid 0x10 --stuffing "
                     f"--inter-packet {every} ")
    # The programme guide (the EPG and time card): the SDT says the service
    # has EIT (ffmpeg writes both flags off, and strict receivers then never
    # look), and eitinject sends p/f and 8 days of schedule from EPG_XML,
    # in place of null packets. It takes "now" from tsprio's TDT, so no
    # time, no guide. DVB only.
    # Programme 2's now and next comes from its own file beside it, so the
    # injector runs when either is on.
    guide1 = not atsc3 and epg_guide_ready()
    if guide1:
        _epg_ensure_file()
        nit_stage += f"-P sdt --service-id {ident['service_id']} --eit-pf 1 --eit-schedule 1 "
    if guide1 or carousel_guide():
        EPG_CAROUSEL_XML.unlink(missing_ok=True)  # the carousel writes a fresh one
        # Both files when both are on; with the guide off, only programme
        # 2's, so a guide file left from before stays off air.
        files = EPG_FILES if guide1 and carousel_guide() else (EPG_XML if guide1 else EPG_CAROUSEL_XML)
        nit_stage += (f"-P eitinject --files {shlex.quote(str(files))} --actual "
                      f"--bitrate 20000 ")
    # The buffer monitor (tsbuffer.py, beside this file) gets a copy of the
    # stream and reports the live slack for the Transmit card.
    monitor = APP_DIR / "tsbuffer.py"
    # It also hands stream out (streamout.py) a fire-and-forget UDP copy.
    # Dry (stream out only): its slack goes to a file of its own, so the
    # Transmit card never shows a live buffer with the transmitter off.
    tap_cmd = (("env LYNX_BUFFER_JSON=/tmp/lynx-buffer-dry.json " if dry else "")
               + f"python3 {monitor} {ident['video_pid']} --udp 127.0.0.1:{streamout.UDP_PORT}"
               f" --udp 127.0.0.1:{streamout.SRT_UDP_PORT}")
    # --buffered-packets 14 (two UDP datagrams): fork's own default holds
    # 500 packets before passing them on, which clumped stream out too.
    tap = (f"-P fork --buffered-packets 14 {shlex.quote(tap_cmd)} "
           if monitor.exists() else "")
    if dry:
        parts.append(
            f" | tsp --realtime --buffer-size-mb 0.05 -I file - "
            f"{nit_stage}{carousel_merge(rate)}{tap}-P regulate --bitrate {paced} -O drop")
        return "".join(parts)
    if atsc3:
        # No regulate: the modulator's pull is the pace (see atsc3mod.py),
        # and tsprio above has already made the stream constant-rate.
        flowgraph = atsc3mod.build_flowgraph(config["atsc3"], APP_DIR)
        # Programme 2 rides in tsprio's nulls here too (merge takes nothing else).
        parts.append(
            f" | tsp --buffer-size-mb 0.05 -I file - "
            f"{carousel_merge(rate)}{tap}-O file {atsc3mod.TS_FIFO}")
        return atsc3mod.modulator_shell(sdr_uri(), flowgraph) + "".join(parts)
    if iq:
        # DVB-S2 from the ROCK: as ATSC 3.0 (the DAC's pull is the pace),
        # but the NIT still rides along - it is a DVB table.
        parts.append(
            f" | tsp --buffer-size-mb 0.05 -I file - "
            f"{nit_stage}{carousel_merge(rate)}{tap}-O file {dvbs2mod.TS_FIFO}")
        return dvbs2mod.modulator_shell(sdr_uri(), APP_DIR, m) + "".join(parts)

    parts.append(
        f" | tsp --realtime --buffer-size-mb 0.05 -I file - "
        f"{nit_stage}{carousel_merge(rate)}{tap}-P regulate --bitrate {paced} "
        f"-O ip {libre_host()}:8282")

    return "".join(parts)


def start_tx() -> dict:
    global tx_proc, tx_started_at, tx_last_command
    with tx_lock:
        if iq_mode() and tx_running():
            # A restart: mute while the old IQ is still flowing.
            atsc3_mute()
        stop_tx_locked()
        adc_stop()
        # Whatever the source is, make sure it is actually being fed.
        # Starting the encoder against a loopback nothing is writing to
        # gives a pipeline that opens and then sits there.
        src = config["source"]
        # Nothing uses the old loopback feeder any more: stills are
        # frozen in GStreamer and video is read by ffmpeg inside the
        # pipeline (see build_pipeline). Stop any left from before.
        stop_feeder()
        if iq_mode():
            # DL1JM's modulator (if the LibreSDR has it) lets go, then the
            # AD9361 is set up directly. Both are quick and idempotent, so
            # every key-up does them: a board rebooted behind our back is
            # simply taken over. A Tezuka board has nothing to stop.
            if not is_atsc3():
                try:
                    dvbs2mod.check(config["modulation"])
                except ValueError as e:
                    raise HTTPException(400, f"DVB-S2: {e}")
            if sdr_is_libre():
                atsc3_release_libre()
            atsc3_mute()
            # PA relays on (driver, then PA) and settled before any drive:
            # the power only comes up later, in iq_guard, once IQ flows.
            pa_power_up()
            atsc3_set_radio(hold_power=True)
            try:
                cmd = build_pipeline()
            except RuntimeError as e:
                atsc3_mute()
                raise HTTPException(500, f"{'ATSC 3.0' if is_atsc3() else 'DVB-S2'} modulator: {e}")
        else:
            # Relays on before the settings carry the power to the board.
            pa_power_up(board=True)
            write_libre_settings()
            # The board's watcher restarts the modulator on the settings
            # change; give it a moment to be listening before the stream
            # arrives, or the first seconds go nowhere.
            time.sleep(2)
            cmd = build_pipeline()
        tx_last_command = cmd
        tx_alarm.update(muted=False, fault="", sdr_ok=True)
        fresh = ensure_mixer() if config.get("use_switcher", True) else False
        tx_proc = subprocess.Popen(
            cmd, shell=True, preexec_fn=os.setsid,
            stdout=subprocess.DEVNULL, stderr=open("/tmp/lynx-tx-pipeline.log", "ab"))
        tx_started_at = time.time()
        if iq_mode():
            threading.Thread(target=iq_guard, args=(tx_proc,), daemon=True).start()
        else:
            # The board brings its own power up; check the PA all the same.
            threading.Thread(target=fwd_check, args=(tx_proc,), daemon=True).start()
        if config.get("use_switcher", True):
            threading.Thread(target=mixer_keyframe, args=(4.0 if fresh else 1.0,),
                             daemon=True).start()
        print(f"[tx] started: {cmd[:120]}...")
        return {"success": True}


def stop_tx_locked():
    global tx_proc
    if tx_proc is not None:
        try:
            os.killpg(os.getpgid(tx_proc.pid), signal.SIGTERM)
            tx_proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(tx_proc.pid), signal.SIGKILL)
            except Exception:
                pass
        tx_proc = None
    # Belt and braces: the shell pipeline can outlive its process
    # group if a stage has re-parented.
    # NOT a bare pkill for ffmpeg: the feeder writing the loopback is
    # an ffmpeg too, and killing it leaves the encoder opening a device
    # nothing is writing - which is exactly the failure this whole
    # arrangement kept producing. Match the remux stage specifically.
    for pattern in ("gst-launch-1.0", "ffmpeg.*-f mpegts",
                    "tsp --realtime", "tsprio.py", "tsbuffer.py",
                    f"file {atsc3mod.TS_FIFO}", "iio_writedev",
                    f"{atsc3mod.FLOWGRAPH_ID}.py",
                    f"file {dvbs2mod.TS_FIFO}", dvbs2mod.FLOWGRAPH_ID):
        subprocess.run(["pkill", "-f", pattern], capture_output=True)


def pa_power_up(board: bool = False):
    """The PA relays on, in order, before any drive, then read back. Unless
    every relay confirms it is on, the key-up stops here with the SDR still
    muted (pa.require_confirm, the default), so the drive never comes up
    into a PA whose supply may be missing. With require_confirm off, the
    fault is reported but the key-up carries on."""
    err = pa.power_up(config)
    tx_alarm["pa_error"] = f"PA relays: {err}" if err else ""
    if err and pa.cfg(config).get("require_confirm", True):
        if board:
            # Keep the board's PTT down: below -40 dB it drops out.
            libre_ssh("sed -i 's/^power .*/power -41/' /www/settings.txt")
        print(f"[pa] not keying up: {err}")
        raise HTTPException(503, f"Not keyed up: the PA relays did not confirm ({err}). "
                                 "The drive was kept off.")


def stop_tx() -> dict:
    with tx_lock:
        adc_stop()
        if iq_mode():
            # Attenuate first, while the IQ stream is still flowing, so the
            # DAC is never left at full output once it stops.
            atsc3_mute()
            stop_tx_locked()
        else:
            stop_tx_locked()
            # Mute rather than leave a bare carrier: PTT follows the power
            # setting on this firmware, and below -40 dB it drops out.
            libre_ssh("sed -i 's/^power .*/power -41/' /www/settings.txt")
        # Drive gone: now the PA relays off, PA first, then the driver.
        err = pa.power_down(config)
        tx_alarm["pa_error"] = f"PA relays did not answer: {err}" if err else ""
        return {"success": True}


def tx_running() -> bool:
    return tx_proc is not None and tx_proc.poll() is None


# ── Stream out with the transmitter off ───────────────────────────────
# With "always" set, a dry pipeline (build_pipeline(dry=True)) feeds stream
# out whenever the transmitter is off. TX On kills it (stop_tx_locked's
# pattern kill) and takes over the feed; TX Off brings it back within a few
# seconds. It is only ever stopped by its own process group, never by
# pattern, so it can never take the transmitter down with it.
dry_proc = None


def dry_running() -> bool:
    return dry_proc is not None and dry_proc.poll() is None


def stop_dry_locked():
    global dry_proc
    if dry_proc is not None:
        try:
            os.killpg(os.getpgid(dry_proc.pid), signal.SIGTERM)
            dry_proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(dry_proc.pid), signal.SIGKILL)
            except Exception:
                pass
        dry_proc = None


def stream_feed_watch():
    global dry_proc
    time.sleep(10)                   # let the mixer start first
    next_try = 0.0
    while True:
        time.sleep(2)
        try:
            c = {**streamout.DEFAULTS, **(config.get("stream") or {})}
            t = {**streamout.SRT_DEFAULTS, **(config.get("srt") or {})}
            want = ((c["on"] and c.get("always") and c["key"]) or
                    (t["on"] and t.get("always") and t["host"]))
            with tx_lock:
                if tx_running() or not want:
                    stop_dry_locked()
                    continue
                if dry_running() or time.time() < next_try:
                    continue
                if dry_proc is not None:
                    print("[stream] feed stopped - restarting; see /tmp/lynx-stream-feed.log")
                cmd = build_pipeline(dry=True)
                if config.get("use_switcher", True):
                    ensure_mixer()
                dry_proc = subprocess.Popen(
                    cmd, shell=True, preexec_fn=os.setsid,
                    stdout=subprocess.DEVNULL,
                    stderr=open("/tmp/lynx-stream-feed.log", "ab"))
                next_try = time.time() + 30   # a feed that keeps dying: every 30 s
            if config.get("use_switcher", True):
                threading.Thread(target=mixer_keyframe, args=(2.0,), daemon=True).start()
        except Exception as e:
            print(f"[stream] feed: {e}")


# ── API ───────────────────────────────────────────────────────

app = FastAPI(title="Lynx-Tx", docs_url="/api/docs")


# The page's styling (Bootstrap 5.3.2, MIT) is served from here, not from a
# CDN: at a repeater site, or on a phone over a mobile router, the browser
# may not reach the internet, and the page came up unformatted (24 Oct 2026).
STATIC_DIR = APP_DIR / "static"


@app.get("/static/bootstrap.min.css", include_in_schema=False)
def static_bootstrap():
    f = STATIC_DIR / "bootstrap.min.css"
    if not f.is_file():
        raise HTTPException(404, "static/bootstrap.min.css missing")
    return Response(f.read_bytes(), media_type="text/css",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.on_event("shutdown")
def mute_on_shutdown():
    """The ROCK restarting or shutting down: mute the SDR while the IQ is
    still flowing, so it is never left radiating whatever its DAC holds.
    Needs KillMode=mixed in the service, so systemd stops this process
    first and the pipeline only afterwards. (If the ROCK dies outright, the
    supervisor on the SDR mutes it: tools/tezuka-autorun.sh.)"""
    if iq_mode() and tx_running():
        print("[iq] shutting down - muting the SDR")
        atsc3_mute()
        pa.power_down(config)
    stop_mixer()


def dump(model) -> dict:
    """A request body as a dict, on Pydantic 2 (model_dump) or Pydantic 1
    (dict), which is what Debian 12 packages: the dev ROCK had 2 and a
    clean install found the difference (20 Oct 2026)."""
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


class ModulationUpdate(BaseModel):
    frequency_mhz: Optional[float] = None
    symbol_rate_ks: Optional[int] = None
    constellation: Optional[str] = None
    fec: Optional[str] = None
    pilots: Optional[bool] = None
    rolloff: Optional[str] = None
    power_db: Optional[float] = None


class EncoderUpdate(BaseModel):
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[int] = None
    audio: Optional[bool] = None
    audio_bitrate: Optional[int] = None
    audio_format: Optional[str] = None
    programme_size: Optional[str] = None


class TweaksUpdate(BaseModel):
    content: Optional[str] = None
    rate_control: Optional[str] = None
    slack: Optional[float] = None
    qp_floor: Optional[int] = None
    gop: Optional[int] = None
    rc_target: Optional[float] = None
    look_ahead: Optional[float] = None
    hybrid_aim: Optional[float] = None
    picture_share: Optional[float] = None
    sound_priority: Optional[bool] = None


class SourceUpdate(BaseModel):
    kind: str
    file: str = ""


def _safe(f, default=None):
    """A status figure that must never take the whole status down."""
    try:
        return f()
    except Exception:
        return default


def _read_int(path: str, key: str = "") -> Optional[int]:
    """A number from a /proc or /sys file: the whole file, or the line
    starting with key."""
    try:
        with open(path) as f:
            for line in f:
                if not key:
                    return int(line.split()[0])
                if line.startswith(key):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


REF_STATES = {"locked": 1, "acquire": 2, "holdover": 3, "returning": 3, "absent": 4}
CAMERA_STATES = {"live": 1, "bars": 2, "unstable": 3}


THERMAL_SYSFS = os.environ.get("LYNX_THERMAL_SYSFS", "/sys/class")
_board_cache = {"t": 0.0, "v": None}


def read_board() -> Optional[dict]:
    """Processor temperature and fan speed, from the kernel: the same
    reading as the Lynx Receiver's board badge. Prefers the RK3588's
    soc-thermal sensor; the fan is the pwm-fan PWM that lynx-fan sets
    (tools/lynx_fan.py). No RPM on the ROCK 5T: its fan header has no
    tachometer pin. Cached for 3 s, so the page and SNMP cost nothing."""
    if time.time() - _board_cache["t"] < 3:
        return _board_cache["v"]
    import glob

    def rd(p):
        with open(p) as f:
            return f.read().strip()
    info = None
    zones = {}
    for z in sorted(glob.glob(f"{THERMAL_SYSFS}/thermal/thermal_zone*")):
        try:
            zones[rd(f"{z}/type")] = z
        except OSError:
            pass
    if zones:
        sensor = next((n for n in ("soc-thermal", "cpu-thermal") if n in zones), next(iter(zones)))
        try:
            info = {"temp_c": round(int(rd(f"{zones[sensor]}/temp")) / 1000.0, 1), "sensor": sensor,
                    "fan_pwm": None, "fan_pct": None, "fan_rpm": None}
        except (OSError, ValueError):
            info = None
    if info:
        for h in sorted(glob.glob(f"{THERMAL_SYSFS}/hwmon/hwmon*")):
            try:
                if rd(f"{h}/name") not in ("pwmfan", "pwm-fan", "cooling_fan"):
                    continue
                pwm = int(rd(f"{h}/pwm1"))
                info.update(fan_pwm=pwm, fan_pct=round(pwm * 100 / 255))
                try:
                    info["fan_rpm"] = int(rd(f"{h}/fan1_input"))
                except (OSError, ValueError):
                    pass
                break
            except (OSError, ValueError):
                continue
    _board_cache.update(t=time.time(), v=info)
    return info


def read_host() -> dict:
    """The ROCK's own health, for SNMP: how long since it started (an
    unexpected restart shows as a drop), how busy it is over the last
    minute (load average as a share of all eight cores), and the space
    left on the system drive (media uploads and logs live there; a full
    card stops everything)."""
    out = {"uptime_s": 0, "load_pct": 0, "disk_free_mb": 0}
    try:
        out["uptime_s"] = int(float(Path("/proc/uptime").read_text().split()[0]))
        out["load_pct"] = int(round(os.getloadavg()[0] * 100 / (os.cpu_count() or 1)))
        out["disk_free_mb"] = shutil.disk_usage("/").free // (1 << 20)
    except (OSError, ValueError):
        pass
    return out


@app.get("/api/health")
def api_health():
    """Everything the SNMP agent serves (tools/lynx-snmp-agent.py, MIB in
    mibs/LYNX-MIB.txt), as plain numbers. Never waits on the SDR: every
    value is cached or local."""
    on = tx_running()
    if tx_alarm["locked_out"]:
        state = 5                                   # lockout
    elif tx_alarm["muted"] and on:
        state = 3                                   # mutedBySdr
    elif not on and tx_alarm["fault"]:
        state = 4                                   # fault
    else:
        state = 2 if on else 1
    ref = _safe(lambda: _ref_now())
    ref_state = REF_STATES.get((ref or {}).get("state", ""), 1 if (ref or {}).get("locked") else 5) \
        if ref else 5
    sw = (switcher_call("GET", "/status") or {}) if mixer_running() else {}
    found = any(d["uri"] == sdr_uri() for d in sdrs.found())
    c = config["atsc3"] if is_atsc3() else config["modulation"]
    anon = _read_int("/sys/fs/cgroup/system.slice/lynx-tx.service/memory.stat", "anon ")
    cma = _read_int("/proc/meminfo", "CmaFree:")
    board = read_board() or {}
    host = read_host()
    return {
        "txState": state,
        "sdrReachable": 1 if (tx_alarm["sdr_ok"] if on else found) else 2,
        "refState": ref_state,
        "mixerRunning": 1 if mixer_running() else 2,
        "hdmiSignal": 1 if hdmi_format() else 2,
        "frequencyKHz": int(round(float(c["frequency_mhz"]) * 1000)),
        "powerCentiDb": int(round(iq_power_db() * 100)),
        "mode": "ATSC 3.0" if is_atsc3() else "DVB-S2",
        "sdrMutes": tx_alarm.get("mutes", 0),
        "memAnonMB": (anon or 0) // (1 << 20),
        "cmaFreeMB": (cma or 0) // 1024,
        "cpuTempDeciC": int(round((board.get("temp_c") or 0) * 10)),
        "cameraState": CAMERA_STATES.get(sw.get("camera", ""), 4),
        "autoRecoveries": tx_alarm["recoveries"],
        "fanPercent": board.get("fan_pct") or 0,
        "uptimeS": host["uptime_s"],
        "cpuLoadPct": host["load_pct"],
        "diskFreeMB": host["disk_free_mb"],
        # PA control and Automatic Drive Control (objects 19 to 24)
        "paRelays": pa_relay_state(),
        "fwdPowerDeciW": _safe(lambda: fwd_deci_w(), 0),
        "driveState": adc_state_num(),
        "driveCentiDb": int(round((adc_loop.applied if adc_loop.running and on
                                   and adc_loop.applied is not None else iq_power_db()) * 100)),
        "powerLock": 1 if power_lock().get("locked") else 2,
        "paFault": 2 if (tx_alarm.get("pa_error") or "") and not
                   (tx_alarm.get("pa_error") or "").startswith("Automatic Drive Control") else 1,
    }


def pa_relay_state() -> int:
    """lynxPaRelays: 1 all on, 2 off, 3 gateway not answering,
    4 not configured, 5 partly on."""
    if not pa.enabled(config):
        return 4
    if pa.state.get("ok") is False:
        return 3
    coils = pa.state.get("coils") or {}
    if coils and all(coils.values()):
        return 1
    return 5 if any(coils.values()) else 2


def fwd_deci_w() -> int:
    """lynxFwdPower: tenths of a watt, 0 when not read in the last 10 s."""
    w, at = pa.state.get("fwd_w"), float(pa.state.get("fwd_at") or 0)
    return int(round(w * 10)) if w is not None and time.time() - at < 10 else 0


def adc_state_num() -> int:
    """lynxDriveState: 1 off, 2 standby (enabled, not on air), 3 settling,
    4 tracking, 5 on target, 6 at maximum drive, 7 at minimum drive, 8 held."""
    if not adc.cfg(config)["enabled"]:
        return 1
    if not (adc_loop.running and tx_running()):
        return 2
    st = adc_loop.status or ""
    if adc_loop.held:
        return 8
    for prefix, n in (("settling", 3), ("on target", 5), ("at maximum", 6),
                      ("at minimum", 7), ("tracking", 4)):
        if st.startswith(prefix):
            return n
    return 2


@app.get("/api/status")
def api_status():
    m = config["modulation"]
    if is_atsc3():
        theoretical = atsc3mod.ts_rate(config["atsc3"])
    elif dvbs2_rock():
        theoretical = _safe(lambda: dvbs2mod.ts_rate(m), 0)
    else:
        theoretical = ts_bitrate(m["symbol_rate_ks"], m["constellation"],
                                 m["fec"], m["pilots"])
    return {
        "mode": "atsc3" if is_atsc3() else "dvbs2",
        "dvbs2_engine": ("board" if config.get("dvbs2_engine") == "board"
                         and sdr_is_libre() else "rock"),
        "iq": iq_mode(),
        "sdr": {"uri": sdr_uri(), "chosen": (config.get("sdr") or {}).get("uri", ""),
                "is_libre": sdr_is_libre(), "found": sdrs.found(),
                "last_scan": sdrs.last_scan(),
                "ref": _safe(lambda: _ref_now()),
                "prep": _safe(lambda: tezuka_prep.status(sdr_host())),
                "dac_rate": _safe(lambda: dvbs2mod.dac_rate(m)) if dvbs2_rock() else None},
        "atsc3_choices": {"constellations": atsc3mod.CONSTELLATIONS,
                          "rates": atsc3mod.CODE_RATES, "ts_rates": atsc3mod.TS_RATES},
        "transmitting": tx_running(),
        "pa": {"enabled": pa.enabled(config), "ok": pa.state["ok"],
               "fwd_w": pa.state["fwd_w"] if pa.fwd_enabled(config) else None,
               "coils": pa.state["coils"], "error": tx_alarm.get("pa_error") or pa.state["error"]},
        "power_lock": power_lock(),
        "drive": adc_status(),
        "alarm": {"muted": tx_alarm["muted"] and tx_running(),
                  "fault": tx_alarm["fault"],
                  "sdr_ok": tx_alarm["sdr_ok"],
                  "locked_out": tx_alarm["locked_out"],
                  "recovering": tx_alarm["recovering"],
                  "recoveries": tx_alarm["recoveries"]},
        "uptime": int(time.time() - tx_started_at) if tx_running() else 0,
        "config": config,
        "hdmi": hdmi_format(),
        "board": read_board(),
        "media": media_files(),
        "ts_bitrate": theoretical,
        "libre": libre_status(),
        "libre_patch": libre_patch,
        "buffer": read_buffer() if tx_running() else None,
        "switcher": (switcher_call("GET", "/status")
                     if mixer_running() and config.get("use_switcher", True) else None),
        "use_switcher": config.get("use_switcher", True),
        "nit": nit_status,
        "tweaks": {"hybrid_capable": hybrid_capable(), "tested": TESTED_TWEAKS,
                   "presets": CONTENT_PRESETS, "limits": TWEAK_LIMITS},
    }


@app.post("/api/start")
def api_start():
    # A person pressed TX On: they want to be on air, and any lockout is over.
    tx_alarm.update(wanted=True, locked_out=False)
    tx_alarm["recoveries_recent"].clear()
    RESUME["pending"] = False
    save_tx_state()
    return start_tx()


@app.post("/api/stop")
def api_stop():
    tx_alarm["wanted"] = False
    RESUME["pending"] = False           # also cancels a pending back-on-air
    save_tx_state()
    return stop_tx()


class ModeUpdate(BaseModel):
    mode: str


@app.post("/api/mode")
def api_mode(req: ModeUpdate):
    """DVB-S2 or ATSC 3.0. Changing it takes the transmitter off air: the
    two use the LibreSDR quite differently, and going back to DVB-S2 means
    restarting the board's own modulator."""
    if req.mode not in ("dvbs2", "atsc3"):
        raise HTTPException(400, "mode must be dvbs2 or atsc3")
    if req.mode == config.get("mode", "dvbs2"):
        return {"success": True, "mode": req.mode}
    if tx_running():
        stop_tx()
    config["mode"] = req.mode
    save_config(config)
    if req.mode == "dvbs2" and not dvbs2_rock():
        threading.Thread(target=libre_restore_dvbs2, daemon=True).start()
    return {"success": True, "mode": req.mode}


class EngineUpdate(BaseModel):
    engine: str


@app.post("/api/dvbs2_engine")
def api_dvbs2_engine(req: EngineUpdate):
    """Who makes DVB-S2: the ROCK ("rock", any SDR) or DL1JM's modulator on
    the LibreSDR ("board"). Off air first; going to "board" restarts the
    LibreSDR's own modulator (about a minute)."""
    if req.engine not in ("rock", "board"):
        raise HTTPException(400, "engine must be rock or board")
    if req.engine == "board" and not sdr_is_libre():
        raise HTTPException(400, "DL1JM's modulator is only on the LibreSDR: choose it as the SDR first")
    if req.engine == config.get("dvbs2_engine", "rock"):
        return {"success": True, "engine": req.engine}
    if tx_running():
        stop_tx()
    config["dvbs2_engine"] = req.engine
    save_config(config)
    if req.engine == "board" and not is_atsc3():
        threading.Thread(target=libre_restore_dvbs2, daemon=True).start()
    return {"success": True, "engine": req.engine}


class SdrUpdate(BaseModel):
    uri: str


@app.post("/api/sdr")
def api_sdr(req: SdrUpdate):
    """Choose the SDR that transmits. "" = automatic. Off
    air first: the IQ stream cannot move boards mid-transmission."""
    uri = req.uri.strip()
    if uri and not uri.startswith(("ip:", "usb:")):
        uri = "ip:" + uri
    if uri and not sdrs.probe(uri):
        raise HTTPException(400, f"No SDR answering at {uri}")
    if uri == (config.get("sdr") or {}).get("uri", ""):
        return {"success": True, "uri": uri}
    if tx_running():
        stop_tx()
    sd = config.setdefault("sdr", {})
    sd["uri"] = uri
    # Remember an address typed in, so later scans look there too.
    host = uri.split(":", 1)[-1] if uri else ""
    if host and host not in sdr_hosts():
        sd["hosts"] = list(sd.get("hosts") or []) + [host]
    # DL1JM's modulator lives on the LibreSDR only.
    if not sdr_is_libre():
        config["dvbs2_engine"] = "rock"
    save_config(config)
    return {"success": True, "uri": uri}


@app.post("/api/sdr/scan")
def api_sdr_scan():
    """Look for SDRs now (the direct link, configured hosts and mDNS)."""
    return {"success": True, "found": sdrs.scan(sdr_hosts())}


class Atsc3Update(BaseModel):
    frequency_mhz: Optional[float] = None
    constellation: Optional[str] = None
    rate: Optional[str] = None
    power_db: Optional[float] = None
    oversample: Optional[int] = None


@app.post("/api/atsc3")
def api_atsc3(req: Atsc3Update):
    """The ATSC 3.0 Modulation card. Frequency and power go straight to the
    AD9361 on air, with no break; constellation and code rate change the
    modulator and the stream's rate, so they restart the transmitter."""
    old = atsc3mod.clean(config.get("atsc3"))
    new = dict(old)
    for k, v in dump(req).items():
        if v is not None:
            new[k] = v
    new["power_db"] = check_power(old["power_db"], new["power_db"])
    new = atsc3mod.clean(new)
    if new["constellation"] != req.constellation and req.constellation is not None:
        raise HTTPException(400, f"unknown constellation {req.constellation}")
    if new["rate"] != req.rate and req.rate is not None:
        raise HTTPException(400, f"unknown code rate {req.rate}")
    config["atsc3"] = new
    save_config(config)
    if tx_running() and is_atsc3():
        if ((new["constellation"], new["rate"], new["oversample"]) !=
                (old["constellation"], old["rate"], old["oversample"])):
            start_tx()
        elif (new["frequency_mhz"], new["power_db"]) != (old["frequency_mhz"], old["power_db"]):
            atsc3_set_radio(live_only=True)
    return {"success": True, "atsc3": new, "ts_rate": atsc3mod.ts_rate(new)}


@app.post("/api/system/{action}")
def api_system(action: str):
    """Restart or shut down the ROCK itself, off air first.

    Needs one sudoers rule for the account the service runs as, allowing
    exactly these two commands and nothing else:
        radxa ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff,
            /usr/bin/systemctl restart lynx-tx   (the last for Update)
    """
    verb = {"restart": "reboot", "shutdown": "poweroff"}.get(action)
    if not verb:
        raise HTTPException(400, "action must be restart or shutdown")
    if tx_running():
        stop_tx()
    r = subprocess.run(["sudo", "-n", "/usr/bin/systemctl", verb],
                       capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise HTTPException(500, "The ROCK refused: " + (r.stderr.strip() or "no permission") +
                            ". Add the sudoers rule in /etc/sudoers.d/lynx-tx (see README).")
    return {"success": True, "action": action}


# ── Updates ───────────────────────────────────────────────────
# Like the Lynx Receiver's: checking is manual (a ROCK at a site may have
# no internet, and nothing should reach out on its own), and an update is
# a fast-forward pull of the branch this ROCK is on, then a restart of
# Lynx-Tx. Off air only.

update_state = {"version": None, "branch": None, "checked_at": None,
                "error": None, "behind": 0, "commits": []}


def git(*args, timeout: int = 20) -> tuple:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(["git", "-C", str(APP_DIR), *args], capture_output=True,
                           text=True, timeout=timeout, env=env)
        return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()
    except Exception as e:
        return False, str(e)


def update_version():
    ok, v = git("describe", "--tags", "--always")
    update_state["version"] = v if ok else "unknown"
    ok, b = git("rev-parse", "--abbrev-ref", "HEAD")
    update_state["branch"] = b if ok and b != "HEAD" else "main"


SNMP_AGENT_INSTALLED = Path("/usr/local/lib/lynx-tx/lynx-snmp-agent.py")
SNMP_MIB_INSTALLED = Path("/usr/share/snmp/mibs/LYNX-MIB.txt")


def snmp_agent_state() -> str:
    """The installer copies the SNMP agent and the MIB into root's places,
    and an update (git pull) does not touch those copies: deliberately, so
    nothing the web page can do runs new code as root. This only spots a
    copy that has fallen behind, so the page can say so. "absent" when SNMP
    was never installed, "stale" or "current"."""
    if not SNMP_AGENT_INSTALLED.exists():
        return "absent"
    try:
        # The agent only: the installed MIB is just names for snmpwalk and the
        # like, and it changes whenever any Lynx gains an object, which lit
        # the badge for nothing (G8YTZ, 12 Dec 2026).
        same = SNMP_AGENT_INSTALLED.read_bytes() == (APP_DIR / "tools/lynx-snmp-agent.py").read_bytes()
    except OSError:
        return "current"
    return "current" if same else "stale"


# RAM below 4 GB on the RK3588 ends at 0xefffffff: 3838 MB at most.
RAM_BELOW_4G_KB = 3838 * 1024


def memory_state() -> str:
    """RGA, the 2D engine (scaling, the carousel), cannot reach memory above
    4 GB, and its failure path corrupts the kernel: segfaults, an Oops, then a
    frozen ROCK (12 GB dev ROCK, 30 Nov and 1 Dec 2026). mem=4G was not
    enough: the RAM below 4 GB stops at 0xefffffff, so it still put 258 MB
    above the line. "high" when any RAM sits above 4 GB, else "ok"."""
    try:
        for line in open("/proc/iomem"):
            if line.strip().endswith("System RAM"):
                start = int(line.split("-")[0], 16)
                if start >= 0x100000000:
                    return "high"
                if start:                       # real addresses (as root)
                    continue
                break                           # zeros: not root, use the total
        else:
            return "ok"
    except (OSError, ValueError):
        pass
    try:
        kb = next(int(l.split()[1]) for l in open("/proc/meminfo") if l.startswith("MemTotal:"))
    except (OSError, StopIteration, ValueError):
        return "ok"
    return "high" if kb > RAM_BELOW_4G_KB else "ok"


KERNEL_HELPER = Path("/usr/local/sbin/lynx-kernel")


def kernel_state() -> str:
    """Radxa's kernel 6.1.84-9-rk2410 fixed 5.1 over the HDMI input (their
    cd3a74e): older ones starve the receiver's sound when a source sends
    5.1, and break its picture (17 Dec 2026). "old" when running an older
    one and no newer is installed yet, "reboot" when a newer one is
    installed but not running, else "ok"."""
    import platform
    if re.match(r"6\.1\.\d+-vendor-rk35xx$", platform.release()):
        # Armbian's vendor kernel (the Orange Pi 5 Plus): fixed in every build
        # from 20 Dec 2026 (switcher.ARMBIAN_FIXED_FROM); tools/lynx-kernel.sh
        # installs one and leaves a mark until the restart (26 Dec 2026).
        from kernel_dates import armbian_fixed
        if armbian_fixed(platform.release(), platform.version()):
            return "ok"
        return "reboot" if Path("/var/lib/lynx-kernel/pending").exists() else "old"
    m = re.match(r"6\.1\.84-(\d+)-rk2410", platform.release())
    if not m:
        return "ok"                    # not Radxa's rk2410 line: nothing to say
    running = int(m.group(1))
    try:
        v = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "linux-image-rock-5t"],
                           capture_output=True, text=True, timeout=10).stdout.strip()
        installed = int(v.split("-")[-1]) if v.startswith("6.1.84-") else running
    except (OSError, subprocess.TimeoutExpired, ValueError):
        installed = running
    if installed > running:
        return "reboot"
    return "old" if running < 9 else "ok"


def setup_missing() -> list:
    """What an Update cannot put in place (it needs root and apt): the
    pieces install.sh adds. Re-running the installer adds them; it is safe
    to run again (18 Dec 2026)."""
    miss = []
    if not (shutil.which("avahi-publish-service") or shutil.which("avahi-publish")):
        miss.append("avahi-utils: a Lynx Deck finds this Tx by itself")
    helper = Path("/usr/local/sbin/lynx-hdmirx-audio")
    if not helper.exists():
        miss.append("the HDMI channel-count helper: 5.1 or 2.0 as the source signals it")
    elif subprocess.run(["sudo", "-n", "-l", str(helper)], capture_output=True).returncode != 0:
        miss.append("permission for the HDMI channel-count helper")
    if not KERNEL_HELPER.exists():
        miss.append("the kernel updater: Update installs the newer kernel")
    return miss


@app.get("/api/update/status")
def api_update_status():
    if update_state["version"] is None:
        update_version()
    return {**update_state, "snmp_agent": snmp_agent_state(), "memory": memory_state(),
            "kernel": kernel_state(), "kernel_helper": KERNEL_HELPER.exists(),
            "setup_missing": setup_missing()}


@app.post("/api/update/check")
def api_update_check():
    update_version()
    update_state["checked_at"] = time.strftime("%d %b %Y %H:%M")
    ok, err = git("fetch", "--quiet", "origin")
    if not ok:
        update_state.update(error=f"Could not reach GitHub: {err}", behind=0, commits=[])
        return update_state
    b = update_state["branch"]
    ok, n = git("rev-list", "--count", f"HEAD..origin/{b}")
    behind = int(n) if ok and n.isdigit() else 0
    ok, log = git("log", "--oneline", "--max-count=20", f"HEAD..origin/{b}")
    update_state.update(error=None, behind=behind,
                        commits=log.splitlines() if ok and log else [])
    return {**update_state, "snmp_agent": snmp_agent_state(), "memory": memory_state(),
            "kernel": kernel_state(), "kernel_helper": KERNEL_HELPER.exists(),
            "setup_missing": setup_missing()}


@app.post("/api/kernel/upgrade")
def api_kernel_upgrade():
    """Radxa's newer kernel now, without waiting for a code update (the
    kernel badge, 18 Dec 2026): installed, then the ROCK restarts."""
    if tx_running():
        raise HTTPException(409, "Take the transmitter off air first (TX Off).")
    if kernel_state() != "old":
        raise HTTPException(409, "No kernel to install (already newer, or restart pending).")
    if not KERNEL_HELPER.exists():
        raise HTTPException(409, "The kernel updater is not installed: run ./install.sh once.")

    def go():
        r = subprocess.run(["sudo", "-n", str(KERNEL_HELPER), "upgrade"],
                           capture_output=True, text=True, timeout=1200)
        print("[kernel] " + ("upgraded: restarting the ROCK" if r.returncode == 0 else
                             "upgrade failed: " + (r.stderr or r.stdout)[-300:]))
        if r.returncode == 0:
            subprocess.run(["sudo", "-n", "/usr/bin/systemctl", "reboot"], capture_output=True, timeout=30)
    threading.Thread(target=go, daemon=True).start()
    return {"success": True}


@app.post("/api/update/apply")
def api_update_apply():
    if tx_running():
        raise HTTPException(409, "Take the transmitter off air first (TX Off), then update.")
    b = update_state["branch"] or "main"
    ok, out = git("pull", "--ff-only", "origin", b, timeout=60)
    if not ok:
        raise HTTPException(502, f"Update failed, nothing was changed: {out}")
    update_state.update(behind=0, commits=[], version=None)
    kernel = kernel_state() == "old" and KERNEL_HELPER.exists()

    def restart():
        time.sleep(1)   # let the reply reach the browser first
        if kernel:
            # Radxa's newer kernel too, then a full restart to run it.
            r = subprocess.run(["sudo", "-n", str(KERNEL_HELPER), "upgrade"],
                               capture_output=True, text=True, timeout=1200)
            print("[update] kernel: " + ("upgraded" if r.returncode == 0 else
                                         "upgrade failed: " + (r.stderr or r.stdout)[-300:]))
            if r.returncode == 0 and subprocess.run(
                    ["sudo", "-n", "/usr/bin/systemctl", "reboot"],
                    capture_output=True, timeout=30).returncode == 0:
                return
        # The installer's sudoers rule allows restarting Lynx-Tx; an older
        # install allows only reboot, which does the same job, slower.
        for cmd in (["systemctl", "restart", "lynx-tx"], ["systemctl", "reboot"]):
            if subprocess.run(["sudo", "-n", "/usr/bin/" + cmd[0], *cmd[1:]],
                              capture_output=True, timeout=30).returncode == 0:
                return
        print("[update] the code IS updated - restart Lynx-Tx to run it")
    threading.Thread(target=restart, daemon=True).start()
    return {"success": True, "pull": out, "kernel": kernel}



# ---- the ROCK's LAN address (Network card) ---------------------------------
# A fixed address keeps the ROCK reachable when it starts before the router's
# DHCP server (a power cut). Read here without privilege; changed through
# /usr/local/sbin/lynx-net (tools/lynx-net.sh), which the installer puts in
# place with a sudoers rule, and which undoes the change by itself if the
# gateway stops answering.
def _nm(*args) -> str:
    try:
        r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _net_helper_knows_netplan() -> bool:
    """The installed helper can change a netplan port (29 Dec 2026)."""
    try:
        with open("/usr/local/sbin/lynx-net") as f:
            return "netplan_set" in f.read()
    except OSError:
        return False


@app.get("/api/network")
def api_network():
    try:
        r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True)
    except OSError:
        return {"device": None}
    m = re.search(r"\bvia (\S+) dev (\S+)", r.stdout)
    if not m:
        return {"device": None}
    gw_now, dev = m.group(1), m.group(2)
    con = _nm("-g", "GENERAL.CONNECTION", "device", "show", dev)
    a = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", dev], capture_output=True, text=True)
    addr_now = (re.findall(r"inet (\S+)", a.stdout) or [""])[0]
    dns_now = _nm("-g", "IP4.DNS", "device", "show", dev).split("|")[0].split("\n")[0]
    if not con or con == "--":
        # Armbian: netplan and systemd-networkd run the LAN port, and
        # NetworkManager knows nothing of it (it used to read as DHCP here
        # whatever it was). The kernel says how the route was made.
        try:
            r = subprocess.run(["resolvectl", "dns", dev], capture_output=True, text=True, timeout=5)
            dns_now = (re.findall(r"(?<![\d.])\d+\.\d+\.\d+\.\d+", r.stdout) or [""])[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not dns_now:
            try:
                with open("/etc/resolv.conf") as f:
                    dns_now = (re.findall(r"^nameserver (\d+\.\d+\.\d+\.\d+)", f.read(), re.M) or [""])[0]
            except OSError:
                pass
        routes = subprocess.run(["ip", "route", "show", "default", "dev", dev],
                                capture_output=True, text=True).stdout
        fixed = "proto dhcp" not in routes
        return {
            "device": dev, "connection": "netplan", "method": "manual" if fixed else "auto",
            "address": addr_now if fixed else "", "gateway": gw_now if fixed else "",
            "dns": dns_now if fixed else "",
            "now": {"address": addr_now, "gateway": gw_now, "dns": dns_now},
            "helper": _net_helper_knows_netplan(),
        }
    return {
        "device": dev, "connection": con,
        "method": _nm("-g", "ipv4.method", "connection", "show", con) if con else "",
        "address": _nm("-g", "ipv4.addresses", "connection", "show", con).split(",")[0] if con else "",
        "gateway": _nm("-g", "ipv4.gateway", "connection", "show", con) if con else "",
        "dns": _nm("-g", "ipv4.dns", "connection", "show", con).split(",")[0] if con else "",
        "now": {"address": addr_now, "gateway": gw_now, "dns": dns_now},
        "helper": os.path.exists("/usr/local/sbin/lynx-net"),
    }


class SyslogUpdate(BaseModel):
    server: str = ""            # "192.168.40.10" or "host:port"; "" = off


@app.get("/api/syslog")
def api_syslog():
    return {"server": config.get("syslog_server") or ""}


@app.post("/api/syslog")
def api_syslog_set(u: SyslogUpdate):
    """Send this Tx's logs (and the mixer's) to a syslog server, or stop."""
    server = u.server.strip()
    try:
        lynx_syslog.configure(server, "lynx-tx")
    except ValueError as e:
        raise HTTPException(400, str(e))
    config["syslog_server"] = server
    save_config(config)
    try:          # the running mixer too, without a restart
        req = urllib.request.Request(SWITCHER_URL + "/syslog?server=" + urllib.parse.quote(server),
                                     method="POST")
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:
        pass      # not running: it takes the setting at its next start
    if server:
        print(f"[syslog] logging to {server} from {config.get('callsign', '')} "
              f"({lynx_syslog._state['host']})", flush=True)
    return {"success": True, "server": server}


class NetworkUpdate(BaseModel):
    method: str                 # "auto" (DHCP) or "manual" (fixed)
    address: str = ""           # 192.168.0.50/24
    gateway: str = ""
    dns: str = ""


@app.post("/api/network")
def api_network_set(u: NetworkUpdate):
    import ipaddress
    if u.method == "auto":
        args = ["dhcp"]
    elif u.method == "manual":
        try:
            iface = ipaddress.IPv4Interface(u.address.strip())
            gw = ipaddress.IPv4Address(u.gateway.strip())
            dns = ipaddress.IPv4Address(u.dns.strip() or u.gateway.strip())
        except ValueError as e:
            raise HTTPException(400, f"Not a valid address: {e}")
        if "/" not in u.address:
            raise HTTPException(400, "Give the address with its prefix, e.g. 192.168.0.50/24")
        if gw not in iface.network or gw == iface.ip:
            raise HTTPException(400, f"The gateway {gw} must be another address in {iface.network}")
        if iface.ip in (iface.network.network_address, iface.network.broadcast_address):
            raise HTTPException(400, f"{iface.ip} is not a usable host address in {iface.network}")
        args = ["static", str(iface), str(gw), str(dns)]
    else:
        raise HTTPException(400, "method must be auto or manual")
    r = subprocess.run(["sudo", "-n", "/usr/local/sbin/lynx-net", *args],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        if "password" in r.stderr or not os.path.exists("/usr/local/sbin/lynx-net"):
            raise HTTPException(503, "The network helper is not installed yet: run the installer "
                                     "again, or see the Installation Guide, section 7.")
        raise HTTPException(500, (r.stderr or r.stdout).strip() or "could not change the address")
    return {"success": True, "detail": r.stdout.strip()}


# ---- Programme 2: the 4K stills carousel -------------------------------------
class CarouselUpdate(BaseModel):
    enabled: Optional[bool] = None
    name: Optional[str] = None
    service_id: Optional[int] = None
    lcn: Optional[int] = None
    seconds: Optional[float] = None
    reserve_kbps: Optional[int] = None
    keyframe_s: Optional[float] = None
    qp: Optional[int] = None


@app.get("/api/carousel")
def api_carousel():
    car = dict(config.get("carousel") or {})
    files = carousel_stills()
    r = subprocess.run(["pgrep", "-f", "carousel.py"], capture_output=True)
    return {"carousel": car, "stills": files, "folder": str(carousel_dir()),
            "default_name": f"{config['callsign']} 4K",
            "running": r.returncode == 0, "atsc3": is_atsc3()}


@app.post("/api/carousel")
def api_carousel_set(req: CarouselUpdate):
    car = dict(config.get("carousel") or {})
    for k, v in dump(req).items():
        if v is not None:
            car[k] = v.strip() if isinstance(v, str) else v
    sid = int(car.get("service_id", 2))
    if not 1 <= sid <= 0xFFFF or sid == int(config["identity"]["service_id"]):
        raise HTTPException(400, "Programme 2's Service ID must be 1-65535 and differ from programme 1's")
    if car.get("lcn") and not 1 <= int(car["lcn"]) <= 1023:
        raise HTTPException(400, "LCN must be 1-1023")
    car["seconds"] = max(5.0, min(3600.0, float(car.get("seconds", 60))))
    car["reserve_kbps"] = max(0, min(5000, int(car.get("reserve_kbps", 300))))
    car["keyframe_s"] = max(1.0, min(60.0, float(car.get("keyframe_s", 10))))
    car["qp"] = max(20, min(51, int(car.get("qp", 34))))
    config["carousel"] = car
    save_config(config)
    return {"success": True, "carousel": car}


class IdentUpdate(BaseModel):
    callsign: Optional[str] = None
    provider: Optional[str] = None
    network_name: Optional[str] = None
    network_id: Optional[int] = None
    original_network_id: Optional[int] = None
    ts_id: Optional[int] = None
    service_id: Optional[int] = None
    service_type: Optional[str] = None
    nit: Optional[bool] = None
    lcn: Optional[int] = None
    lcn_visible: Optional[bool] = None
    pmt_pid: Optional[int] = None
    video_pid: Optional[int] = None
    audio_pid: Optional[int] = None


def _check_identity(ident: dict):
    """Refuse values that would make an invalid or ambiguous stream."""
    for k in ("network_id", "original_network_id", "ts_id"):
        if not 0 <= int(ident[k]) <= 0xFFFF:
            raise HTTPException(400, f"{k} must be 0-65535")
    if not 1 <= int(ident["service_id"]) <= 0xFFFF:
        raise HTTPException(400, "service_id must be 1-65535")
    if ident["service_type"] not in _SERVICE_TYPE_CODE:
        raise HTTPException(400, "unknown service_type")
    pids = [int(ident[k]) for k in ("pmt_pid", "video_pid", "audio_pid")]
    if any(not 0x20 <= v <= 0x1FFE for v in pids):
        raise HTTPException(400, "PIDs must be 0x0020-0x1FFE")
    if len(set(pids)) != 3:
        raise HTTPException(400, "PMT, video and audio PIDs must differ")
    if ident.get("lcn") and not 1 <= int(ident["lcn"]) <= 1023:
        raise HTTPException(400, "LCN must be 1-1023")


@app.post("/api/ident")
def api_ident(req: IdentUpdate):
    """Everything a receiver reads about who and what this is.

    Names go into the SDT via ffmpeg; the network name, delivery
    parameters and LCN into the NIT; the IDs into all of them. The
    LibreSDR no longer rewrites any of it (see ensure_libre_patched).
    """
    d = dump(req)
    ident = dict(config["identity"])
    for k, v in d.items():
        if v is None or k in ("callsign", "provider"):
            continue
        ident[k] = v.strip() if isinstance(v, str) else v
    _check_identity(ident)
    old_video_pid = config["identity"]["video_pid"]
    config["identity"] = ident
    if d["callsign"] is not None:
        config["callsign"] = d["callsign"].strip() or "NOCALL"
    if d["provider"] is not None:
        config["provider"] = d["provider"].strip()
    save_config(config)
    if tx_running():
        start_tx()
    elif ident["video_pid"] != old_video_pid:
        # The board's PCR monitor follows the video PID.
        threading.Thread(target=ensure_libre_patched, daemon=True).start()
    return {"success": True, "identity": ident}


@app.post("/api/libre/check")
def api_libre_check():
    """Check the LibreSDR's script now; correct it if idle."""
    return ensure_libre_patched(apply=True)


def power_lock() -> dict:
    return {"locked": False, "max_db": 0.0, **(config.get("power_lock") or {})}


def check_power(old: float, new: float) -> float:
    """The power lock and ceiling, enforced here rather than only on the
    page, so another tab, Companion or a script cannot get round them."""
    lk = power_lock()
    if lk["locked"] and abs(float(new) - float(old)) > 0.01:
        raise HTTPException(423, "The power is locked. Unlock it on the page first.")
    return min(float(new), float(lk["max_db"]))


class PowerLockUpdate(BaseModel):
    locked: Optional[bool] = None
    max_db: Optional[float] = None


class PaUpdate(BaseModel):
    enabled: Optional[bool] = None
    host: Optional[str] = None
    port: Optional[int] = None
    unit: Optional[int] = None
    drive_coil: Optional[int] = None
    pa_coil: Optional[int] = None
    settle_s: Optional[float] = None
    require_confirm: Optional[bool] = None
    fwd_register: Optional[int] = None
    fwd_zero_v: Optional[float] = None
    fwd_w_per_v2: Optional[float] = None
    fwd_check: Optional[bool] = None
    fwd_min_w: Optional[float] = None


@app.post("/api/pa")
def api_pa(req: PaUpdate):
    """The PA relays' Modbus settings, from the page (pa.py). Two relays,
    switched on driver first, PA second; off the other way round."""
    c = pa.cfg(config)
    d = dump(req)
    for k in ("enabled", "host", "port", "unit", "settle_s", "require_confirm",
              "fwd_register", "fwd_zero_v", "fwd_w_per_v2", "fwd_check", "fwd_min_w"):
        if d.get(k) is not None:
            c[k] = d[k]
    c["host"] = str(c["host"]).strip()
    if c["enabled"] and not c["host"]:
        raise HTTPException(400, "Give the Modbus gateway's address first.")
    coils = {x["name"]: x["coil"] for x in c["coils"]}
    drive = d["drive_coil"] if d.get("drive_coil") is not None else coils.get("Drive", 0)
    pa_c = d["pa_coil"] if d.get("pa_coil") is not None else coils.get("PA", 1)
    if drive == pa_c:
        raise HTTPException(400, "The drive and PA relays cannot be the same coil.")
    c["coils"] = [{"name": "Drive", "coil": int(drive)}, {"name": "PA", "coil": int(pa_c)}]
    c["settle_s"] = max(0.0, min(10.0, float(c["settle_s"])))
    config["pa"] = c
    save_config(config)
    return {"success": True, "pa": c, "state": pa.refresh(config)}


def adc_status() -> dict:
    c = adc.cfg(config)
    on = adc_loop.running and tx_running()
    return {"enabled": bool(c["enabled"]), "active": adc_active(), "running": on,
            "drive_db": adc_loop.applied if on else None, "max_db": iq_power_db(),
            "floor_db": iq_power_db() - c["range_db"], "target_w": c["target_w"],
            "status": (adc_loop.status if on else
                       "board mode: not available" if c["enabled"] and not iq_mode() else
                       "needs forward power configured" if c["enabled"] and not pa.fwd_enabled(config) else
                       "no target set" if c["enabled"] and c["target_w"] <= 0 else
                       "ready" if c["enabled"] else "off"),
            "held": adc_loop.held if on else "", "last_db": c.get("last_db")}


class DriveUpdate(BaseModel):
    enabled: Optional[bool] = None
    target_w: Optional[float] = None
    tau_s: Optional[float] = None
    range_db: Optional[float] = None
    deadband_db: Optional[float] = None
    drop_db: Optional[float] = None
    rl_register: Optional[int] = None
    rl_min_db: Optional[float] = None


@app.post("/api/drive_control")
def api_drive_control(req: DriveUpdate):
    """Automatic Drive Control's settings (drive_control.py)."""
    c = dict(config.get("drive_control") or adc.DEFAULTS)
    for k, v in dump(req).items():
        if v is not None:
            c[k] = v
    if c.get("enabled") and float(c.get("target_w") or 0) <= 0:
        raise HTTPException(400, "Give the target forward power first.")
    if c.get("enabled") and not pa.fwd_enabled(config):
        raise HTTPException(400, "Automatic Drive Control needs the forward power reading: "
                                 "switch on PA control and give its register first.")
    clean = adc.cfg({"drive_control": c})
    clean["last_db"] = c.get("last_db")
    config["drive_control"] = clean
    save_config(config)
    return {"success": True, "drive_control": clean, "status": adc_status()}


@app.post("/api/drive_control/resume")
def api_drive_resume():
    """Release a held loop, once whatever held it has been looked at."""
    adc_loop.resume()
    tx_alarm["pa_error"] = ""
    return {"success": True, "status": adc_status()}


@app.post("/api/power_lock")
def api_power_lock(req: PowerLockUpdate):
    lk = power_lock()
    if req.locked is not None:
        lk["locked"] = bool(req.locked)
    if req.max_db is not None:
        lk["max_db"] = max(-89.75, min(0.0, float(req.max_db)))
    config["power_lock"] = lk
    save_config(config)
    return {"success": True, "power_lock": lk}


@app.post("/api/modulation")
def api_modulation(req: ModulationUpdate):
    old = dict(config["modulation"])
    new = dict(old)
    for k, v in dump(req).items():
        if v is not None:
            new[k] = v
    new["power_db"] = check_power(old["power_db"], new["power_db"])
    if "rolloff" in new:
        new["rolloff"] = dvbs2mod.norm_rolloff(new["rolloff"])
    if dvbs2_rock():
        # Refuse what the ROCK's modulator cannot make (8PSK 1/2, say)
        # before it reaches the config, with the reason.
        try:
            dvbs2mod.check(new)
        except ValueError as e:
            raise HTTPException(400, str(e))
    config["modulation"] = new
    save_config(config)
    if tx_running():
        # Power is always live. Frequency too, unless the NIT is on: it
        # carries the frequency, so a live change would leave it telling
        # receivers the old one - restart and rebuild it instead.
        live = ("power_db",) if config["identity"].get("nit", True) else ("frequency_mhz", "power_db")
        if dvbs2_rock() and all(new[k] == old.get(k) for k in new if k not in live):
            # Frequency and power go straight to the AD9361, no break.
            atsc3_set_radio(live_only=True)
        else:
            start_tx()   # restart so the change takes effect
    return {"success": True, "config": config["modulation"],
            "ts_rate": dvbs2mod.ts_rate(new) if dvbs2_rock() else None}


@app.post("/api/encoder")
def api_encoder(req: EncoderUpdate):
    for k, v in dump(req).items():
        if v is not None:
            config["encoder"][k] = v
    e = config["encoder"]
    if e.get("audio_format") not in ("stereo", "5.1"):
        e["audio_format"] = "stereo"
    if e.get("programme_size") not in ("auto", "1080", "2160"):
        e["programme_size"] = "auto"
    # Each format at a sensible rate: AC-3 5.1 wants 384k (256k at least);
    # AAC stereo never needs more than 192k.
    if e["audio_format"] == "5.1" and e["audio_bitrate"] < 256000:
        e["audio_bitrate"] = 384000
    if e["audio_format"] == "stereo" and e["audio_bitrate"] > 192000:
        e["audio_bitrate"] = 192000
    save_config(config)
    if tx_running():
        start_tx()
    return {"success": True, "config": config["encoder"]}


@app.post("/api/tweaks")
def api_tweaks(req: TweaksUpdate):
    """The trade-off settings, all at once. Applied by a restart if on air
    - one restart for the whole card, not one per control."""
    t = clean_tweaks(dump(req))
    config["encoder"].pop("video_share", None)          # long unused
    config["encoder"].update(t)
    save_config(config)
    if tx_running():
        start_tx()
    return {"success": True, "config": config["encoder"]}


@app.post("/api/tweaks/reset")
def api_tweaks_reset():
    config["encoder"].update(TESTED_TWEAKS)
    save_config(config)
    if tx_running():
        start_tx()
    return {"success": True, "config": config["encoder"]}


SWITCHER_URL = "http://127.0.0.1:8090"


def switcher_call(method: str, path: str, body: Optional[dict] = None) -> Optional[dict]:
    """Talk to the running switcher; None if it is not running."""
    import urllib.request
    try:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(SWITCHER_URL + path, method=method, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=0.5) as r:
            return json.loads(r.read() or b"{}")
    except Exception:
        return None


def chat_room() -> str:
    """The BATC stream whose chat goes on air, or "" with chat off."""
    c = config.get("chat") or {}
    if not c.get("on"):
        return ""
    room = (c.get("room") or "").strip().lower()
    if not room:
        words = (config.get("callsign") or "").split()
        room = words[0].lower() if words else ""
    return room if re.match(r"^[a-z0-9_.-]+$", room) else ""


# ── EPG and time ─────────────────────────────────────────────────────
EPG_ZONES = ["Europe/London", "Europe/Dublin", "Europe/Paris", "Europe/Brussels",
             "Europe/Amsterdam", "Europe/Berlin", "Europe/Madrid", "Europe/Rome",
             "UTC", "America/New_York", "America/Chicago", "America/Los_Angeles",
             "Australia/Melbourne", "Australia/Sydney", "Pacific/Auckland"]


def _epg_clock(tz_name: str) -> dict:
    """What a receiver will be told: local time now, the offset, and when
    and to what it next changes - asked of the time zone database day by
    day, then to the second, as tsprio does."""
    import datetime
    import zoneinfo
    zone = zoneinfo.ZoneInfo(tz_name)
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    off = now.astimezone(zone).utcoffset()

    def fmt(td):
        m = int(td.total_seconds()) // 60
        return f"UTC{'+' if m >= 0 else '-'}{abs(m) // 60}:{abs(m) % 60:02d}"

    out = {"local": now.astimezone(zone).strftime("%H:%M %Z, %a %d %b %Y"),
           "offset": fmt(off), "change": "", "next_offset": ""}
    lo = now
    for day in range(1, 400):
        t = now + datetime.timedelta(days=day)
        if t.astimezone(zone).utcoffset() != off:
            hi = t
            while (hi - lo).total_seconds() > 1:
                mid = lo + (hi - lo) / 2
                if mid.astimezone(zone).utcoffset() == off:
                    lo = mid
                else:
                    hi = mid
            hi = hi.replace(microsecond=0)
            out["change"] = hi.strftime("%a %d %b %Y %H:%M UTC")
            out["next_offset"] = fmt(hi.astimezone(zone).utcoffset())
            break
        lo = t
    return out


epg_status = {"ok": None, "when": 0.0, "detail": "", "via": "", "programmes": 0,
              "events": 0}
_epg_lock = threading.Lock()


def epg_guide_ready() -> bool:
    """Programme 1's guide is on air whenever it is switched on (and the
    time is): with nothing scheduled it goes out empty, so the Media
    player's clip can still be its now and next (GB3JT, 15 Dec 2026: the
    Lynx Deck's schedule off, and programme 1 had no guide at all, only
    programme 2's). The file is written before the stream starts."""
    e = config.get("epg") or {}
    return bool(e.get("guide") and e.get("time", True))


def _epg_ensure_file():
    """EPG_XML for eitinject at the start of the stream: from the last
    programmes kept, or empty."""
    if EPG_XML.exists():
        return
    with _epg_lock:
        try:
            progs = json.loads(EPG_CACHE.read_text())
        except (OSError, ValueError):
            progs = []
        _epg_write(progs)


def _epg_write(progs: list):
    """Rebuild the 8 days from the programmes and rewrite EPG_XML if it has
    changed (eitinject reloads it when it does)."""
    import datetime
    import zoneinfo
    import epg as epgmod
    e = config.get("epg") or {}
    zone = zoneinfo.ZoneInfo(e.get("tz") or "Europe/London")
    now = datetime.datetime.now(datetime.timezone.utc)
    events = epgmod.schedule(progs, zone, now)
    events, media_guide["gap"] = epgmod.with_media(events, media_guide.get("on"), now,
                                                   media_guide.get("gap"))
    events = epgmod.with_stations(events, station_guide["segments"], now, station_guide["gone"])
    _last_event_ids.clear()
    _last_event_ids.update(e.get("id") or epgmod.event_id(e["start"]) for e in events)
    ident = config["identity"]
    xml = epgmod.eit_xml(events, int(ident["service_id"]), int(ident["ts_id"]),
                         int(ident["original_network_id"]))
    old = EPG_XML.read_text() if EPG_XML.exists() else ""
    if xml != old:
        tmp = EPG_XML.with_suffix(".tmp")
        tmp.write_text(xml)
        tmp.replace(EPG_XML)
    epg_status["events"] = len(events)
    return events


def epg_refresh() -> dict:
    """Fetch the programmes from the chosen source (Companion's triggers, or
    a Lynx Deck's schedule), keep them, write the guide. The source not
    answering: the last programmes are used again, and the card says so.
    Never falls back from one source to the other."""
    import epg as epgmod
    with _epg_lock:
        e = config.get("epg") or {}
        deck = e.get("source") == "deck"
        name = "Lynx Deck" if deck else "Companion"
        progs = None
        if e.get("companion"):
            try:
                if deck:
                    progs, via = epgmod.fetch_deck(e["companion"])
                else:
                    triggers, via = epgmod.fetch(e["companion"])
                    progs = epgmod.programmes(triggers)
                EPG_CACHE.write_text(json.dumps(progs))
                epg_status.update(ok=True, detail="", via=via, source=name)
            except Exception as ex:
                epg_status.update(ok=False, detail=str(ex), via="", source=name)
        else:
            epg_status.update(ok=False, detail=f"No {name} address set", via="", source=name)
        if progs is None:
            try:
                progs = json.loads(EPG_CACHE.read_text())
            except (OSError, ValueError):
                progs = []
        epg_status.update(when=time.time(), programmes=len(progs))
        # Written even when empty: the Media player's clip may fill it
        # (epg.with_media), and eitinject keeps reading the same file.
        events = _epg_write(progs)
        return {"programmes": len(progs), "events": len(events)}


# The Media player on programme 1 (Justin, 9 Dec 2026): while it is on air
# the guide's current slot carries the clip (epg.with_media). "on": the
# clip's title, text and since; "gap": its own event when nothing was
# scheduled; "key": what the last write was made for.
media_guide: dict = {"on": None, "gap": None, "name": "", "key": None}


def media_on_air() -> str:
    """The clip programme 1 is showing from the Media player, or ""."""
    if not tx_running():
        return ""
    if mixer_running():
        st = switcher_call("GET", "/status") or {}
        return (st.get("media") or "") if st.get("on") == "med" else ""
    return _on_air_file()


def media_guide_tick(name: str, now=None):
    """Rewrite the guide when the clip changes, comes off air, or the
    schedule's slot under it changes. Returns True if it wrote."""
    import datetime
    import epg as epgmod
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if name != media_guide["name"]:
        media_guide["name"] = name
        if name:
            path = MEDIA_DIR / name
            secs = 0.0
            if path.suffix.lower() in VIDEO_EXT and path.is_file():
                secs = float(probe_media(path).get("duration") or 0)
            media_guide["on"] = {"title": epgmod.media_title(name), "since": now,
                                 "text": epgmod.length_text(secs)}
        else:
            media_guide["on"] = None
    gap = media_guide.get("gap")
    if not media_guide["on"] and not gap:
        if media_guide["key"] is None:
            return False
        key = None
    else:
        # Minute by minute while it matters: a slot ending, the gap's end.
        key = (name, now.strftime("%Y%m%d%H%M"), bool(gap))
    if key == media_guide["key"]:
        return False
    media_guide["key"] = key
    with _epg_lock:
        try:
            progs = json.loads(EPG_CACHE.read_text())
        except (OSError, ValueError):
            progs = []
        # Always: with no schedule, the clip coming off air must leave the
        # guide too, not stay in it.
        _epg_write(progs)
    return True


# The station on air (Justin, 20 Dec 2026): the callsign and first name of
# whoever is on the repeater now take over programme 1's Now (epg.with_station),
# so the receiver's now/next pop-up names them, as BBC Sport names who is
# playing. Set from the EPG and time card or POST /api/on-air (a Companion
# button). "on": title, text, since; "gap": its own event when nothing was
# scheduled; "until": when it comes off, once its station has gone (0: not
# going). Justin (21 Dec 2026): a callsign shows only while its station is
# on air, is held 30 s after, and the next callsign to arrive replaces it,
# typed or from the receiver. One typed in has gone when the Tx goes off
# air (or Clear, at once); one from the receiver when the receiver loses it.
# "segments": every station still in the guide, each a programme of its own
# (epg.with_stations), the last one open while its station is on.
_last_event_ids: set = set()
station_guide: dict = {"on": None, "segments": [], "gone": {}, "callsign": "", "name": "",
                       "until": 0.0, "key": None, "source": ""}
# The receiver (Justin, 20 Dec 2026): it already knows who it is receiving,
# with the first name from QRZ (its OSD's), so where the receiver's
# pictures reach the Tx by an ATEM or the like, its web API is read for
# the callsign: GET <url> every 2 s, JSON with "callsign" (empty when not
# locked) and "operator" (or "callsign_name"), as the Lynx DATV Receiver's
# /api/snmp gives. A station lost for RECEIVER_HOLD_S comes off the guide,
# so a fade does not flap the pop-up. Only what the receiver set is cleared
# by it; a callsign typed in stays until the receiver's next new station.
receiver_watch_state: dict = {"ok": None, "when": 0.0, "detail": "", "seen": 0.0,
                              "callsign": "", "name": "", "acted": ""}

STATION_HOLD_S = 30           # held this long after its station has gone


def station_names() -> dict:
    try:
        d = json.loads(STATION_NAMES.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _guide_rewrite():
    """Rewrite programme 1's guide now, from the programmes kept (written
    even when empty, as epg_refresh does: a station coming off must leave
    the guide)."""
    with _epg_lock:
        try:
            progs = json.loads(EPG_CACHE.read_text())
        except (OSError, ValueError):
            progs = []
        _epg_write(progs)


def parse_station(text: str, name: str = ""):
    """(callsign, name) from what was typed: "G8YTZ", "G8YTZ Justin" or
    "JUSTIN G8YTZ" in the callsign box alike (Justin, 21 Dec 2026, typed
    the name first). The callsign is the word with a digit in it; the other
    words are the name, unless the name box has one. ("", "") if no word
    is a callsign."""
    words = text.split()
    call = next((w.upper() for w in words if re.match(r"^[A-Za-z0-9/]{3,12}$", w)
                 and re.search(r"\d", w) and re.search(r"[A-Za-z]", w)), "")
    if not call:
        return "", ""
    if not name.strip():
        rest = [w for w in words if w.upper() != call]
        name = " ".join(w.capitalize() if w.islower() or w.isupper() else w for w in rest)
    return call, " ".join(name.split())[:24]


def station_set(callsign: str, name: str = "", source: str = "manual"):
    """Put a station on air in the guide, or clear it (callsign "")."""
    import datetime
    import epg as epgmod
    call = callsign.strip().upper()
    name = " ".join(name.split())
    if call:
        names = station_names()
        if name:
            if names.get(call) != name:
                names[call] = name
                STATION_NAMES.parent.mkdir(parents=True, exist_ok=True)
                tmp = STATION_NAMES.with_suffix(".tmp")
                tmp.write_text(json.dumps(names, indent=1, sort_keys=True))
                tmp.replace(STATION_NAMES)
        else:
            name = names.get(call, "")
        now = datetime.datetime.now(datetime.timezone.utc)
        old = station_guide["on"]
        title = epgmod.station_title(call, name)
        since = old["since"] if old and old["title"] == title else now
        rpt = (config.get("callsign") or "").split()
        text = f"Live on {rpt[0]}" if rpt else "Live"
        if not (old and old["title"] == title):
            _segment_open(title, text, now)
        station_guide.update(callsign=call, name=name, source=source,
                             on={"title": title, "since": since, "text": text},
                             until=0.0)
    else:
        _segment_close(datetime.datetime.now(datetime.timezone.utc))
        station_guide.update(on=None, callsign="", name="", until=0.0, source="")
    station_guide["key"] = None
    _guide_rewrite()


def _change_at(now):
    """When a change goes into the guide: a few seconds ahead, to the second
    (epg.with_stations: eitinject drops an update to an event already over)."""
    import datetime
    import epg as epgmod
    return (now + datetime.timedelta(seconds=epgmod.STATION_LEAD_S)).replace(microsecond=0)


def _segment_close(now):
    """The open segment ends, a few seconds ahead."""
    import datetime
    at = _change_at(now)
    for sg in station_guide["segments"]:
        if sg["end"] is None:
            sg["end"] = max(sg["start"], at)
    # Kept while still in the guide's p/f window; older ones are past.
    station_guide["segments"] = [sg for sg in station_guide["segments"]
                                 if sg["end"] is None or now - sg["end"] < datetime.timedelta(hours=2)]


def _segment_open(title: str, text: str, now):
    """A new station: the last one ends and this one starts at the same
    moment, a few seconds ahead, with event ids of its own (one for itself,
    one for the schedule's slot after it)."""
    import epg as epgmod
    at = _change_at(now)
    _segment_close(now)
    used = set(_last_event_ids) | set(station_guide["gone"]) | {
        i for sg in station_guide["segments"] for i in (sg["id"], sg["resume_id"])}
    sid = epgmod.station_id(now, used)
    rid = epgmod.station_id(now, used | {sid})
    station_guide["segments"].append({"id": sid, "resume_id": rid, "start": at,
                                      "end": None, "title": title, "text": text})


def station_going(gone: bool):
    """Its station has gone (held STATION_HOLD_S from now), or is back."""
    if not station_guide["on"]:
        return
    if not gone:
        station_guide["until"] = 0.0
    elif not station_guide["until"]:
        station_guide["until"] = time.time() + STATION_HOLD_S


def station_tick(now=None):
    """Every 2 s: one typed in goes with the Tx off air; a station gone is
    taken off once held; and once a minute the guide moves on as slots end."""
    import datetime
    if station_guide["on"] and station_guide["source"] == "manual":
        station_going(not tx_running())
    if station_guide["on"] and station_guide["until"] and time.time() >= station_guide["until"]:
        station_set("")
        return
    if not station_guide["on"]:
        return
    now = now or datetime.datetime.now(datetime.timezone.utc)
    key = now.strftime("%Y%m%d%H%M")
    if key != station_guide["key"]:
        station_guide["key"] = key
        _guide_rewrite()


def on_air_settings() -> dict:
    return {"receiver": "", **(config.get("on_air") or {})}


def receiver_tick():
    """Read the receiver once; put its station on the guide or take it off."""
    url = on_air_settings().get("receiver") or ""
    r = receiver_watch_state
    if not url:
        if r["ok"] is not None:
            r.update(ok=None, detail="", callsign="", name="")
        if station_guide["source"] == "receiver":
            station_set("")
        return
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            d = json.loads(resp.read(65536))
        if not isinstance(d, dict):
            raise ValueError("the reply is not a JSON object")
        call = str(d.get("callsign") or "").strip().upper()
        if call and not (re.match(r"^[A-Z0-9/]{3,12}$", call)
                         and re.search(r"\d", call) and re.search(r"[A-Z]", call)):
            call = ""                   # "SEARCH", "LOST": a callsign has a digit
        name = " ".join(str(d.get("operator") or d.get("callsign_name") or "").split())[:24]
        r.update(ok=True, when=time.time(), detail="", callsign=call, name=name)
    except Exception as ex:
        r.update(ok=False, when=time.time(), detail=str(ex)[:200])
        # Unreachable: the guide is left as it is for a while (a restart of
        # the receiver), then its station comes off rather than stay for ever.
        if station_guide["source"] == "receiver" and time.time() - r["seen"] >= 300:
            station_set("")
            r["acted"] = ""
        return
    mine = station_guide["source"] == "receiver"
    if call:
        r["seen"] = time.time()
        if call != r.get("acted"):
            # A station arriving: it replaces whatever is on, typed or not.
            station_set(call, name, source="receiver")
            r["acted"] = call           # only once it is written: else tried again
        elif mine:
            station_going(False)
            if name and name != station_guide["name"]:
                station_set(call, name, source="receiver")
    else:
        r["acted"] = ""                 # the same station again is an arrival
        if mine:
            station_going(True)


def media_guide_watch():
    """Every 2 s while programme 1's guide is on: is the Media player on air?
    And the station on air moved on with the clock, and read from the
    receiver. Each in its own try (GB3JT, 21 Dec 2026: the station stopped
    being extended at its first 5 minutes; a Media player check failing
    every time would have skipped it)."""
    while True:
        guide = bool((config.get("epg") or {}).get("guide"))
        try:
            if epg_guide_ready():
                media_guide_tick(media_on_air())
            elif media_guide["name"]:
                media_guide.update(on=None, gap=None, name="", key=None)
        except Exception as ex:
            print(f"[epg] media: {ex}", flush=True)
        try:
            if guide:
                station_tick()
        except Exception as ex:
            print(f"[epg] station: {ex}", flush=True)
        try:
            if guide:
                receiver_tick()
        except Exception as ex:
            print(f"[epg] receiver: {ex}", flush=True)
        time.sleep(2)


def epg_watch():
    """While the guide is on, the source asked again and the 8 days rolled on:
    Companion every 30 minutes, a Lynx Deck every 5 (a small question, and a
    clip moved or replaced there is soon right on air)."""
    while True:
        try:
            if (config.get("epg") or {}).get("guide"):
                was_ready = epg_guide_ready()
                epg_refresh()
                if not was_ready and epg_guide_ready() and tx_running():
                    start_tx()              # first schedule: put the guide on air
        except Exception as ex:
            print(f"[epg] {ex}")
        time.sleep(300 if (config.get("epg") or {}).get("source") == "deck" else 1800)


def _epg_preview(limit: int = 12) -> list:
    """The next few events, as receivers will show them, in local time."""
    import datetime
    import zoneinfo
    import epg as epgmod
    try:
        progs = json.loads(EPG_CACHE.read_text())
    except (OSError, ValueError):
        return []
    e = config.get("epg") or {}
    zone = zoneinfo.ZoneInfo(e.get("tz") or "Europe/London")
    now = datetime.datetime.now(datetime.timezone.utc)
    return [{"start": ev["start"].astimezone(zone).strftime(
                 "%a %H:%M:%S" if ev["start"].second else "%a %H:%M"),
             "minutes": ev["minutes"], "title": ev["title"]}
            for ev in epgmod.schedule(progs, zone, now, days=2)[:limit]]


class EpgRequest(BaseModel):
    time: bool = True
    tz: str = "Europe/London"
    country: str = ""
    guide: Optional[bool] = None
    companion: Optional[str] = None
    source: Optional[str] = None        # "companion" or "deck"


@app.get("/api/epg")
def api_epg():
    e = {**DEFAULT_CONFIG["epg"], **(config.get("epg") or {})}
    try:
        clock = _epg_clock(e["tz"])
    except Exception as ex:
        clock = {"error": f"time zone {e['tz']!r}: {ex}"}
    return {**e, "clock": clock, "zones": EPG_ZONES,
            "guide_status": {**epg_status, "on_air": epg_guide_ready() and tx_running()},
            "preview": _epg_preview() if e.get("guide") else []}


@app.post("/api/epg")
def api_epg_set(req: EpgRequest):
    """Time settings. Applied by restarting the transmission if it is on
    air, as the Identity card's are: tsprio is given them as it starts."""
    import zoneinfo
    tz = req.tz.strip() or "Europe/London"
    try:
        zoneinfo.ZoneInfo(tz)
    except Exception:
        raise HTTPException(400, f"unknown time zone {tz!r} (e.g. Europe/London)")
    country = req.country.strip().upper()
    if country and not re.match(r"^[A-Z]{3}$", country):
        raise HTTPException(400, "country is a three-letter ISO code, e.g. GBR, or empty")
    old = dict(config.get("epg") or {})
    new = {**DEFAULT_CONFIG["epg"], **old, "time": req.time, "tz": tz, "country": country}
    if req.guide is not None:
        new["guide"] = req.guide
    if req.companion is not None:
        addr = req.companion.strip()
        if addr and not re.match(r"^(https?://)?[A-Za-z0-9.-]+(:\d{1,5})?/?$", addr):
            raise HTTPException(400, "the address is host:port, e.g. 192.168.40.103:8000")
        new["companion"] = addr
    if req.source is not None:
        if req.source not in ("companion", "deck"):
            raise HTTPException(400, "the guide comes from companion or deck")
        new["source"] = req.source
    config["epg"] = new
    save_config(config)
    if new.get("guide") and (not old.get("guide") or old.get("companion") != new["companion"]
                             or old.get("source", "companion") != new.get("source", "companion")
                             or old.get("tz") != new["tz"]):
        epg_refresh()
    ready_was = bool(old.get("guide") and old.get("time", True))
    changed = any(old.get(k) != new.get(k) for k in ("time", "tz", "country")) \
        or ready_was != epg_guide_ready()
    restarted = False
    if changed and tx_running():
        start_tx()
        restarted = True
    return {"success": True, "restarted": restarted, **api_epg()}


class OnAirRequest(BaseModel):
    callsign: str = ""          # empty: clear, the schedule back; "G8YTZ Justin" too
    name: str = ""              # empty: from the callsign box, else the name remembered


def _on_air_state() -> dict:
    s = station_guide
    return {"callsign": s["callsign"], "name": s["name"],
            "title": (s["on"] or {}).get("title", ""),
            "since": s["on"]["since"].timestamp() if s["on"] else None,
            "until": s["until"] or None,
            "source": s["source"],
            "guide_on_air": epg_guide_ready() and tx_running(),
            "names": station_names(),
            "receiver": on_air_settings()["receiver"],
            "receiver_status": dict(receiver_watch_state)}


class OnAirReceiverRequest(BaseModel):
    receiver: str = ""          # empty: not read


@app.post("/api/on-air/receiver")
def api_on_air_receiver(req: OnAirReceiverRequest):
    """Where the receiver's station is read from, e.g.
    http://192.168.40.120:8080/api/snmp (a Lynx DATV Receiver)."""
    url = req.receiver.strip()
    if url and not url.startswith(("http://", "https://")):
        url = "http://" + url
    if url and not re.match(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[^\s]*)?$", url):
        raise HTTPException(400, "the address is a web address, e.g. "
                                 "http://192.168.40.120:8080/api/snmp")
    if url and re.match(r"^https?://[^/]+/?$", url):
        url = url.rstrip("/") + "/api/snmp"     # a Lynx DATV Receiver's
    config["on_air"] = {**on_air_settings(), "receiver": url}
    save_config(config)
    # "acted" too: a station already being received is an arrival at an
    # address just entered, or it would not be shown until it next locked.
    receiver_watch_state.update(ok=None, when=0.0, detail="", callsign="", name="", acted="")
    return {"success": True, **_on_air_state()}


@app.get("/api/on-air")
def api_on_air():
    """The station on air in the guide, and the names remembered."""
    return _on_air_state()


@app.post("/api/on-air")
def api_on_air_set(req: OnAirRequest):
    """Name the station on the repeater now in programme 1's Now (the
    receiver's now/next pop-up), or clear it. For a Companion button:
    POST http://<lynx-tx>:8080/api/on-air  {"callsign": "G4ABC"}."""
    call, name = parse_station(req.callsign, req.name)
    if req.callsign.strip() and not call:
        raise HTTPException(400, "no callsign there: a callsign has letters and a digit, e.g. G8YTZ")
    if not (config.get("epg") or {}).get("guide"):
        raise HTTPException(400, "switch the programme guide on first (EPG and time card)")
    station_set(call, name)
    return {"success": True, **_on_air_state()}


@app.post("/api/epg/refresh")
def api_epg_refresh():
    """Ask the guide's source now (the card's Refresh button)."""
    was_ready = epg_guide_ready()
    r = epg_refresh()
    if not was_ready and epg_guide_ready() and tx_running():
        start_tx()
    return {"success": True, **r, **api_epg()}


class ChatRequest(BaseModel):
    on: bool
    room: str = ""


@app.get("/api/chat")
def api_chat():
    """Chat settings, and from the running mixer the last messages and the
    keeper's hidden senders."""
    live = switcher_call("GET", "/chat") if mixer_running() else None
    hidden = live["hidden"] if live else [{"name": n, "held": 0}
                                          for n in _load_chat_hidden()]
    return {"on": bool((config.get("chat") or {}).get("on")),
            "room": (config.get("chat") or {}).get("room", ""),
            "following": live.get("room", "") if live else "",
            "default_room": ((config.get("callsign") or "").split() or [""])[0].lower(),
            "recent": live.get("recent", []) if live else [],
            "hidden": hidden, "live": live is not None,
            "error": live.get("error", "") if live else ""}


def _load_chat_hidden() -> list:
    try:
        return json.loads(CHAT_HIDDEN.read_text())
    except (OSError, ValueError):
        return []


@app.post("/api/chat")
def api_chat_set(req: ChatRequest):
    room = req.room.strip().lower()
    if room and not re.match(r"^[a-z0-9_.-]+$", room):
        raise HTTPException(400, "the stream name is the end of its BATC address, e.g. gb3oo")
    config["chat"] = {"on": req.on, "room": room}
    save_config(config)
    from urllib.parse import quote
    live = mixer_running() and switcher_call("POST", f"/chat?room={quote(chat_room())}") is not None
    return {"success": True, "live": live, "room": chat_room()}


class StreamRequest(BaseModel):
    on: bool
    always: bool = False   # also while the transmitter is off
    video: str = "h265"    # "h265": as transmitted; "h264": re-encoded in hardware
    height: int = 1080     # H.264 only: 720, 1080 or 2160
    kbps: int = 4000       # H.264 only
    url: str = ""
    key: str = ""          # empty: keep the one saved


@app.get("/api/stream")
def api_stream():
    """Stream out: the settings (never the key itself) and how it is going."""
    c = {**streamout.DEFAULTS, **(config.get("stream") or {})}
    v = streamout.ffmpeg_version()
    return {"on": bool(c["on"]), "always": bool(c.get("always")),
            "video": c["video"], "height": c["height"], "kbps": c["kbps"],
            "url": c["url"], "has_key": bool(c["key"]), "tx_on": tx_running(),
            "state": streamout.status["state"], "detail": streamout.status["detail"],
            "rate_kbps": streamout.status["kbps"],
            "for_s": int(time.time() - streamout.status["since"]) if streamout.status["since"] else 0,
            "ffmpeg": ".".join(map(str, v)) if v else "unknown"}


@app.post("/api/stream")
def api_stream_set(req: StreamRequest):
    url = req.url.strip()
    if url and not re.match(r"^rtmps?://[^\s/]+(/[^\s]*)?$", url):
        raise HTTPException(400, "the server address starts rtmp:// or rtmps://")
    key = req.key.strip()
    if re.search(r"\s", key):
        raise HTTPException(400, "the stream key has no spaces")
    old = {**streamout.DEFAULTS, **(config.get("stream") or {})}
    if req.video not in ("h265", "h264"):
        raise HTTPException(400, "video is h265 or h264")
    if req.height not in streamout.HEIGHTS:
        raise HTTPException(400, "height is 720, 1080 or 2160")
    config["stream"] = {"on": req.on, "always": req.always, "video": req.video,
                        "height": req.height, "kbps": max(500, min(req.kbps, 40000)),
                        "url": url or old["url"], "key": key or old["key"]}
    save_config(config)
    streamout.restart()
    return {"success": True}


class SrtRequest(BaseModel):
    on: bool
    always: bool = False
    host: str = ""
    port: int = 9000
    latency_ms: int = 500
    cap_mbps: int = 12       # send-rate cap, Mb/s; 0: none
    passphrase: str = ""     # empty: keep the one saved
    clear_passphrase: bool = False
    streamid: str = ""


@app.get("/api/srt")
def api_srt():
    """SRT out: the settings (never the passphrase) and how it is going."""
    c = {**streamout.SRT_DEFAULTS, **(config.get("srt") or {})}
    st = streamout.srt.status
    return {"on": bool(c["on"]), "always": bool(c.get("always")), "host": c["host"],
            "port": c["port"], "latency_ms": c["latency_ms"], "streamid": c["streamid"],
            "cap_mbps": c.get("cap_mbps", 12),
            "has_passphrase": bool(c["passphrase"]), "tx_on": tx_running(),
            "state": st["state"], "detail": st["detail"], "rate_kbps": st["kbps"],
            "tool": st.get("tool", ""),
            "for_s": int(time.time() - st["since"]) if st["since"] else 0}


@app.post("/api/srt")
def api_srt_set(req: SrtRequest):
    host = req.host.strip()
    if host and not re.match(r"^[A-Za-z0-9.\-:\[\]]+$", host):
        raise HTTPException(400, "the far end is a host name or IP address")
    if not 1 <= req.port <= 65535:
        raise HTTPException(400, "port 1 to 65535")
    pw = req.passphrase.strip()
    if pw and not 10 <= len(pw) <= 79:
        raise HTTPException(400, "an SRT passphrase is 10 to 79 characters")
    sid = req.streamid.strip()
    if re.search(r"\s", sid + pw):
        raise HTTPException(400, "no spaces in the passphrase or stream ID")
    old = {**streamout.SRT_DEFAULTS, **(config.get("srt") or {})}
    config["srt"] = {"on": req.on, "always": req.always, "host": host, "port": req.port,
                     "latency_ms": max(20, min(req.latency_ms, 8000)),
                     "cap_mbps": max(0, min(req.cap_mbps, 1000)),
                     "passphrase": "" if req.clear_passphrase else (pw or old["passphrase"]),
                     "streamid": sid}
    save_config(config)
    streamout.srt.restart()
    return {"success": True}


class TeletextRequest(BaseModel):
    on: bool
    pid: int = 0x103
    kbps: int = 50
    initial: str = "100"


def _ttx_pages() -> list:
    import teletext
    out = []
    folder = TTX_DIR if TTX_DIR.is_dir() else TTX_STARTER
    for f in sorted(folder.glob("*.tti")) if folder.is_dir() else []:
        try:
            no, subs = teletext.read_tti(str(f))
            first = next((r for k, r in sorted(subs[0].rows.items()) if k > 0), b"")
            title = "".join(chr(c) for c in first if c >= 0x20).strip()
            out.append({"file": f.name, "page": f"{no:03X}", "subpages": len(subs),
                        "title": title[:38],
                        "age_s": int(time.time() - f.stat().st_mtime)})
        except (OSError, ValueError) as e:
            out.append({"file": f.name, "page": "?", "error": str(e)})
    return out


# -- LynxFax page 200 from QRZ -------------------------------------------------

LOGBOOK = {"when": 0.0, "ok": None, "message": ""}
LOGBOOK_WAKE = threading.Event()


def ttx_logbook_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_logbook"], **(config.get("ttx_logbook") or {})}


def logbook_watch():
    """Every few minutes, page 200 from the repeater's QRZ logbook: QRZ is
    asked only for QSOs logged since the last look, and the page is sent to
    this Lynx-Tx only when it has changed (tools/ttx_logbook.py --qrz)."""
    script = APP_DIR / "tools" / "ttx_logbook.py"
    while True:
        s = ttx_logbook_settings()
        wait = max(2, int(s.get("every_min") or 5)) * 60
        if s.get("on") and s.get("station") and QRZ_KEY_PATH.exists():
            try:
                r = subprocess.run(
                    [sys.executable, str(script), "--qrz", "--station", s["station"],
                     "--post", "http://127.0.0.1:8080"],
                    capture_output=True, text=True, timeout=180, cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                LOGBOOK.update(when=time.time(), ok=r.returncode == 0,
                               message=out if r.returncode == 0 else (err or out))
            except Exception as e:
                LOGBOOK.update(when=time.time(), ok=False, message=str(e))
            if not LOGBOOK["ok"]:
                print(f"[logbook] {LOGBOOK['message']}")
        LOGBOOK_WAKE.wait(wait)
        LOGBOOK_WAKE.clear()


class LogbookRequest(BaseModel):
    on: bool
    station: str = ""
    every_min: int = 5
    key: str = ""               # empty: keep the key already set
    forget_key: bool = False


@app.get("/api/ttx-logbook")
def api_ttx_logbook():
    s = ttx_logbook_settings()
    try:
        key = QRZ_KEY_PATH.read_text().strip()
    except OSError:
        key = ""
    return {**s, "key_set": bool(key), "key": key,
            "last": LOGBOOK["when"], "ago_s": int(time.time() - LOGBOOK["when"]) if LOGBOOK["when"] else None,
            "ok": LOGBOOK["ok"], "message": LOGBOOK["message"]}


@app.post("/api/ttx-logbook")
def api_ttx_logbook_set(req: LogbookRequest):
    station = req.station.strip().upper()
    if station and not re.match(r"^[A-Z0-9/]{3,12}$", station):
        raise HTTPException(400, "the callsign is letters, digits and / only")
    key = req.key.strip()
    if key and not re.match(r"^[A-Za-z0-9-]{8,64}$", key):
        raise HTTPException(400, "that does not look like a QRZ logbook API key")
    if req.on and not station:
        raise HTTPException(400, "give the repeater's callsign (the QRZ logbook's)")
    QRZ_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if req.forget_key:
        QRZ_KEY_PATH.unlink(missing_ok=True)
        (APP_DIR / "config" / "qrz_logbook.json").unlink(missing_ok=True)
    if key:
        tmp = QRZ_KEY_PATH.with_suffix(".tmp")
        tmp.write_text(key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, QRZ_KEY_PATH)
        (APP_DIR / "config" / "qrz_logbook.json").unlink(missing_ok=True)   # a fresh start
    if req.on and not QRZ_KEY_PATH.exists():
        raise HTTPException(400, "enter the logbook's API key first")
    old = ttx_logbook_settings()
    if station != old.get("station"):
        (APP_DIR / "config" / "qrz_logbook.json").unlink(missing_ok=True)
    config["ttx_logbook"] = {"on": req.on, "station": station,
                             "every_min": max(2, min(req.every_min, 60))}
    save_config(config)
    LOGBOOK_WAKE.set()          # look now
    return {"success": True, **api_ttx_logbook()}


@app.post("/api/ttx-logbook/now")
def api_ttx_logbook_now():
    LOGBOOK_WAKE.set()
    return {"success": True}


# -- TropoSpot: new contacts on M0CKE's map -----------------------------------

TROPOSPOT = {"when": 0.0, "ok": None, "message": ""}
TROPOSPOT_WAKE = threading.Event()


def tropospot_settings() -> dict:
    return {**DEFAULT_CONFIG["tropospot"], **(config.get("tropospot") or {})}


def tropospot_ready() -> bool:
    return TROPOSPOT_KEY_PATH.exists() or TROPOSPOT_PW_PATH.exists()


def tropospot_run(*extra) -> tuple[bool, str, str]:
    """One run of tools/tropospot.py: (ok, its last line, all it printed)."""
    s = tropospot_settings()
    r = subprocess.run(
        [sys.executable, str(APP_DIR / "tools" / "tropospot.py"), "--call", s["call"],
         "--kind", s.get("kind") or "Reception", "--input-mhz", str(s.get("input_mhz") or ""),
         *extra],
        capture_output=True, text=True, timeout=120, cwd=str(APP_DIR))
    out, err = r.stdout.strip(), r.stderr.strip()
    ok = r.returncode == 0
    text = out if ok else (err or out)
    return ok, (text.splitlines() or [""])[-1], text


def tropospot_watch():
    """Every few minutes, the repeater's new QRZ logbook contacts to
    TropoSpot. Both steps are separate programs with a time limit, so no
    internet (or a slow site) costs a failed look and nothing else: the
    next look sends what was missed. When the LynxFax logbook is off, the
    QRZ logbook is fetched here without sending page 200, so a page 200
    that comes from elsewhere (GB3OO's, from Lewiston) is left alone."""
    tools = APP_DIR / "tools"
    while True:
        s = tropospot_settings()
        wait = max(2, int(s.get("every_min") or 15)) * 60
        if s.get("on") and s.get("call") and tropospot_ready():
            try:
                msg, ok = "", True
                if not ttx_logbook_settings().get("on"):
                    if not QRZ_KEY_PATH.exists():
                        ok, msg = False, "no QRZ logbook key: set it on the LynxFax logbook card"
                    else:
                        r = subprocess.run(
                            [sys.executable, str(tools / "ttx_logbook.py"), "--qrz",
                             "--station", s["call"], "--out", "/tmp/lynx_tropospot_P200.tti"],
                            capture_output=True, text=True, timeout=180, cwd=str(APP_DIR))
                        if r.returncode != 0:
                            ok = False
                            msg = (r.stderr.strip().splitlines() or r.stdout.strip().splitlines()
                                   or ["QRZ logbook failed"])[-1]
                if ok:
                    ok, msg, _ = tropospot_run()
                TROPOSPOT.update(when=time.time(), ok=ok, message=msg)
            except Exception as e:
                TROPOSPOT.update(when=time.time(), ok=False, message=str(e))
            if not TROPOSPOT["ok"]:
                print(f"[tropospot] {TROPOSPOT['message']}")
        TROPOSPOT_WAKE.wait(wait)
        TROPOSPOT_WAKE.clear()


class TropoSpotRequest(BaseModel):
    on: bool
    call: str = ""
    kind: str = "Reception"
    every_min: int = 15
    input_mhz: Optional[str] = None     # none: keep the one already set
    key: str = ""               # empty: keep the key already set
    forget_key: bool = False
    password: str = ""          # empty: keep the password already set
    forget_password: bool = False


def _keep_secret(path: Path, value: str, forget: bool):
    """A key or password in its own file, readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if forget:
        path.unlink(missing_ok=True)
    if value:
        tmp = path.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        os.chmod(tmp, 0o600)
        tmp.write_text(value + "\n")
        os.replace(tmp, path)


@app.get("/api/tropospot")
def api_tropospot():
    s = tropospot_settings()
    def read(path):
        try:
            return path.read_text().strip()
        except OSError:
            return ""
    key, pw = read(TROPOSPOT_KEY_PATH), read(TROPOSPOT_PW_PATH)
    return {**s, "key_set": bool(key), "key": key,
            "password_set": bool(pw), "password": pw,
            "qrz_key_set": QRZ_KEY_PATH.exists(),
            "ago_s": int(time.time() - TROPOSPOT["when"]) if TROPOSPOT["when"] else None,
            "ok": TROPOSPOT["ok"], "message": TROPOSPOT["message"]}


@app.post("/api/tropospot")
def api_tropospot_set(req: TropoSpotRequest):
    call = req.call.strip().upper()
    if call and not re.match(r"^[A-Z0-9/]{3,12}$", call):
        raise HTTPException(400, "the callsign is letters, digits and / only")
    if req.kind not in ("QSO", "Reception", "Beacon"):
        raise HTTPException(400, "the report type is QSO, Reception or Beacon")
    if req.on and not call:
        raise HTTPException(400, "give the TropoSpot account's callsign (the repeater's)")
    pw = req.password.strip()
    if "\n" in pw or len(pw) > 200:
        raise HTTPException(400, "that does not look like a password")
    key = req.key.strip()
    if key and not re.match(r"^[\x21-\x7e]{8,300}$", key):
        raise HTTPException(400, "that does not look like a TropoSpot API key")
    old = tropospot_settings()
    mhz = (old.get("input_mhz", "") if req.input_mhz is None else req.input_mhz).strip()
    parts = [p for p in re.split(r"[,;\s]+", mhz) if p]
    if not all(re.match(r"^\d{2,6}(\.\d{1,6})?$", p) and 30 <= float(p) <= 100000 for p in parts):
        raise HTTPException(400, "the input frequency is in MHz, such as 437 or 437, 146.5")
    mhz = ", ".join(parts)
    has_key = bool(key) or (TROPOSPOT_KEY_PATH.exists() and not req.forget_key)
    if req.on and has_key and not mhz:
        raise HTTPException(400, "give the repeater's input frequency in MHz, such as 437")
    _keep_secret(TROPOSPOT_KEY_PATH, key, req.forget_key)
    _keep_secret(TROPOSPOT_PW_PATH, pw, req.forget_password)
    if req.on and not tropospot_ready():
        raise HTTPException(400, "enter the TropoSpot API key first")
    config["tropospot"] = {"on": req.on, "call": call, "kind": req.kind,
                           "every_min": max(2, min(req.every_min, 60)), "input_mhz": mhz}
    save_config(config)
    TROPOSPOT_WAKE.set()        # look now
    return {"success": True, **api_tropospot()}


@app.post("/api/tropospot/now")
def api_tropospot_now():
    TROPOSPOT_WAKE.set()
    return {"success": True}


@app.post("/api/tropospot/preview")
def api_tropospot_preview():
    """What the next look would send, from the logbook as last read. Sends nothing."""
    return _tropospot_try("--dry-run")


@app.post("/api/tropospot/resend")
def api_tropospot_resend():
    """The last contact once more, to see TropoSpot refuse the duplicate."""
    return _tropospot_try("--resend-last")


def _tropospot_try(option: str):
    if not tropospot_settings().get("call"):
        raise HTTPException(400, "give the repeater's callsign and press Save first")
    try:
        ok, _, text = tropospot_run(option)
    except subprocess.TimeoutExpired:
        ok, text = False, "TropoSpot took too long to answer"
    return {"success": True, "ok": ok, "text": text}


# -- LynxFax pages from the website -------------------------------------------

WEBSITE = {"when": 0.0, "ok": None, "message": ""}
WEBSITE_WAKE = threading.Event()


def ttx_website_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_website"], **(config.get("ttx_website") or {})}


def own_index_entries() -> list:
    """[(page number, title)] of the pages in config/teletext/ that ask to
    be on the index: a DE line starting "Index:" (the clock cracker, the
    Christmas card, your own pages). The rest of the line is the title."""
    out = []
    for f in sorted(TTX_DIR.glob("*.tti")) if TTX_DIR.is_dir() else []:
        de = pn = None
        try:
            with open(f, encoding="latin-1") as fh:
                for line in fh:
                    if line.startswith("DE,") and de is None:
                        de = line[3:].strip()
                    elif line.startswith("PN,"):
                        n = int(line[3:].strip(), 16)
                        pn = n >> 8 if n > 0xFFF else n
                        break
        except (OSError, ValueError):
            continue
        if pn and de and de.lower().startswith("index:"):
            out.append((f"{pn:03X}", de[6:].strip() or f"Page {pn:03X}"))
    return out


def website_watch():
    """Every few minutes, asks the website when each chosen page last
    changed, and rebuilds and sends only the pages that have
    (tools/ttx_website.py; a page that needs a log-in is never sent)."""
    script = APP_DIR / "tools" / "ttx_website.py"
    while True:
        s = ttx_website_settings()
        wait = max(2, int(s.get("every_min") or 10)) * 60
        if s.get("on") and s.get("site") and (s.get("map") or "").strip():
            cmd = [sys.executable, str(script), "--site", s["site"], "--map", s["map"],
                   "--post", "http://127.0.0.1:8080"]
            if s.get("index"):
                cmd.append("--index")
                w = ttx_weather_settings()
                if w.get("on") and METOFFICE_KEY_PATH.exists():
                    cmd += ["--extra", f"{w['first']} Weather: {w.get('area') or 'the area'}",
                            "--index-yellow", f"{w['first']} Weather"]
                m = ttx_mic_settings()
                if m.get("on"):
                    cmd += ["--extra", f"{m['page']} MIC: Monitoring"]
                for no, title in wiki_entries()[:1]:   # the wiki's first page only:
                    cmd += ["--extra", f"{no} {title}",  # Previous/Next lead on from it
                            "--index-green", f"{no} {title}"]
                listed = {e.split(" ")[0].upper() for e in cmd[cmd.index("--index"):]
                          if e[:3].isalnum() and " " in e}
                for no, title in own_index_entries():
                    if no not in listed and no not in ("100", "200", "300"):
                        cmd += ["--extra", f"{no} {title}"]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                                   cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                WEBSITE.update(when=time.time(), ok=r.returncode == 0,
                               message=out if r.returncode == 0 else (err or out))
            except Exception as e:
                WEBSITE.update(when=time.time(), ok=False, message=str(e))
            if not WEBSITE["ok"]:
                print(f"[website] {WEBSITE['message']}")
        WEBSITE_WAKE.wait(wait)
        WEBSITE_WAKE.clear()


class WebsiteRequest(BaseModel):
    on: bool
    site: str = ""
    map: str = ""
    index: bool = True
    every_min: int = 10


@app.get("/api/ttx-website")
def api_ttx_website():
    s = ttx_website_settings()
    return {**s, "ago_s": int(time.time() - WEBSITE["when"]) if WEBSITE["when"] else None,
            "ok": WEBSITE["ok"], "message": WEBSITE["message"]}


@app.post("/api/ttx-website")
def api_ttx_website_set(req: WebsiteRequest):
    import teletext
    site = req.site.strip().rstrip("/")
    if site and "://" not in site:
        site = "https://" + site
    if site and not re.match(r"^https?://[A-Za-z0-9.-]+(:\d+)?(/[\w./-]*)?$", site):
        raise HTTPException(400, "the website is an address such as https://gb3jt.co.uk")
    lines = []
    for line in req.map.splitlines():
        parts = line.replace(",", " ").split()
        if not parts or parts[0].startswith("#"):
            continue
        ref = parts[0]
        if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref) and len(parts) > 1:
            no = int(ref, 16)
            if no in (0x100, 0x200, 0x300):
                raise HTTPException(400, f"page {ref} is LynxFax's own (index, logbook, how to watch)")
            ref = parts[1]
        if not (ref.isdigit() or "/" in ref or "." in ref):
            raise HTTPException(400, f"'{line.strip()}': give the page's address, or a page number, "
                                     "the website page id and a title")
        lines.append(line.strip())
    if req.on and not (site and lines):
        raise HTTPException(400, "give the website and at least one page")
    config["ttx_website"] = {"on": req.on, "site": site, "map": "\n".join(lines),
                             "index": req.index, "every_min": max(2, min(req.every_min, 120))}
    save_config(config)
    WEBSITE_WAKE.set()
    return {"success": True, **api_ttx_website()}


@app.post("/api/ttx-website/now")
def api_ttx_website_now():
    WEBSITE_WAKE.set()
    return {"success": True}


@app.get("/api/ttx-website/pages")
def api_ttx_website_pages(site: str):
    """The website's pages, to choose from: id and title, newest change
    first; pages that need a log-in are left out."""
    import urllib.request
    site = site.strip().rstrip("/")
    if "://" not in site:
        site = "https://" + site
    if not re.match(r"^https?://[A-Za-z0-9.-]+(:\d+)?(/[\w./-]*)?$", site):
        raise HTTPException(400, "the website is an address such as https://gb3jt.co.uk")
    try:
        req = urllib.request.Request(f"{site}/wp-json/wp/v2/pages?per_page=100&_fields=id,title,modified,link",
                                     headers={"User-Agent": "LynxFax/1.0 (G8YTZ)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            pages = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise HTTPException(502, f"{site}: {e}")
    import html as _html
    out = [{"id": p["id"], "title": _html.unescape(p["title"]["rendered"]), "modified": p["modified"],
            "link": p.get("link", "")} for p in pages]
    return [p for p in out if p["title"].strip().lower() != "restricted content"]


# -- LynxFax pages from the repeater's wiki page --------------------------------

WIKI = {"when": 0.0, "ok": None, "message": ""}
WIKI_WAKE = threading.Event()
WIKI_LINE = re.compile(r"^([1-8][0-9A-Fa-f]{2})\s+(.+)$")


def ttx_wiki_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_wiki"], **(config.get("ttx_wiki") or {})}


def wiki_entries() -> list:
    """[(page number, title)] of the wiki pages on air, in page order. The
    index lists only the first (Justin, 11 Dec 2026); the weather card
    checks them all for clashes."""
    s = ttx_wiki_settings()
    if not (s.get("on") and s.get("page")):
        return []
    out = []
    for line in (s.get("map") or "").splitlines():
        m = WIKI_LINE.match(line.strip())
        if m:
            heading, _, short = m.group(2).partition(" = ")
            out.append((m.group(1).upper(), (short or heading).strip()))
    return sorted(out, key=lambda e: int(e[0], 16))


def wiki_watch():
    """Every hour or so, asks the wiki for the page's revision number, and
    rebuilds and sends the chosen sections only when the page has been
    edited (tools/ttx_wiki.py)."""
    script = APP_DIR / "tools" / "ttx_wiki.py"
    while True:
        s = ttx_wiki_settings()
        wait = max(10, int(s.get("every_min") or 60)) * 60
        if s.get("on") and s.get("page") and (s.get("map") or "").strip():
            cmd = [sys.executable, str(script), "--page", s["page"], "--post", "http://127.0.0.1:8080"]
            for line in s["map"].splitlines():
                if line.strip():
                    cmd += ["--map", line.strip()]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                                   cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                WIKI.update(when=time.time(), ok=r.returncode == 0,
                            message=out if r.returncode == 0 else (err or out))
            except Exception as e:
                WIKI.update(when=time.time(), ok=False, message=str(e))
            if not WIKI["ok"]:
                print(f"[wiki] {WIKI['message']}")
        WIKI_WAKE.wait(wait)
        WIKI_WAKE.clear()


class WikiRequest(BaseModel):
    on: bool
    page: str = ""
    map: str = ""
    every_min: int = 60


@app.get("/api/ttx-wiki")
def api_ttx_wiki():
    s = ttx_wiki_settings()
    return {**s, "ago_s": int(time.time() - WIKI["when"]) if WIKI["when"] else None,
            "ok": WIKI["ok"], "message": WIKI["message"]}


def _wiki_page_ok(page: str) -> str:
    page = page.strip()
    if page and "://" not in page:
        page = "https://" + page
    if page and not re.match(r"^https?://[A-Za-z0-9.-]+(:\d+)?/\S+$", page):
        raise HTTPException(400, "the wiki page is an address such as https://wiki.batc.org.uk/My_Page")
    return page


@app.post("/api/ttx-wiki")
def api_ttx_wiki_set(req: WikiRequest):
    page = _wiki_page_ok(req.page)
    taken = {}
    web = ttx_website_settings()
    if web.get("on"):
        for line in (web.get("map") or "").splitlines():
            ref = (line.split() or [""])[0]
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref):
                taken[int(ref, 16)] = "a website page"
    w = ttx_weather_settings()
    if w.get("on") and re.match(r"^[1-8][0-9]{2}$", str(w.get("first") or "")):
        for i in range(len([t for t in (w.get("towns") or "").splitlines() if t.strip()]) + 1):
            taken.setdefault(int(str(int(str(w["first"])) + i), 16), "a weather page")
    mic = ttx_mic_settings()
    if mic.get("on") and re.match(r"^[1-8][0-9A-Fa-f]{2}$", str(mic.get("page") or "")):
        taken.setdefault(int(str(mic["page"]), 16), "the MIC page")
    lines, seen = [], set()
    for line in req.map.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = WIKI_LINE.match(line)
        if not m:
            raise HTTPException(400, f"'{line}': a page number and a section heading, such as 610 Watch it now")
        no = int(m.group(1), 16)
        if no in (0x100, 0x200, 0x300):
            raise HTTPException(400, f"page {m.group(1)} is LynxFax's own (index, logbook, how to watch)")
        if no in taken:
            raise HTTPException(400, f"page {m.group(1).upper()} is {taken[no]}: choose another number")
        if no in seen:
            raise HTTPException(400, f"page {m.group(1).upper()} is given twice")
        seen.add(no)
        lines.append(line)
    if req.on and not (page and lines):
        raise HTTPException(400, "give the wiki page and at least one section")
    config["ttx_wiki"] = {"on": req.on, "page": page, "map": "\n".join(lines),
                          "every_min": max(10, min(req.every_min, 1440))}
    save_config(config)
    WIKI_WAKE.set()
    WEBSITE_WAKE.set()          # the index lists the wiki pages
    return {"success": True, **api_ttx_wiki()}


@app.post("/api/ttx-wiki/now")
def api_ttx_wiki_now():
    WIKI_WAKE.set()
    return {"success": True}


@app.get("/api/ttx-wiki/sections")
def api_ttx_wiki_sections(page: str):
    """The wiki page's section headings, to choose from (indented by level)."""
    page = _wiki_page_ok(page)
    if not page:
        raise HTTPException(400, "enter the wiki page first")
    r = subprocess.run([sys.executable, str(APP_DIR / "tools" / "ttx_wiki.py"), "--page", page, "--list",
                        "--state", str(APP_DIR / "config" / "ttx_wiki_list.json")],
                       capture_output=True, text=True, timeout=60, cwd=str(APP_DIR))
    if r.returncode != 0:
        raise HTTPException(502, (r.stderr.strip().splitlines() or ["the wiki did not answer"])[-1])
    out = []
    for line in r.stdout.splitlines():
        if line.strip():
            out.append({"level": (len(line) - len(line.lstrip(" "))) // 2, "heading": line.strip()})
    return out


# -- LynxFax MIC: the Monitoring & Information Centre --------------------------

MIC = {"when": 0.0, "ok": None, "message": ""}
MIC_WAKE = threading.Event()


def ttx_mic_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_mic"], **(config.get("ttx_mic") or {})}


MIC_LABEL = "DE,MIC:"      # the first line of every MIC page (tools/ttx_mic.py)


def mic_tidy() -> list:
    """MIC's pages on any number but the one it is set to, or all of them
    with MIC off, leave the air. Moving MIC from 643 to 642 left 643 on air
    with frozen readings, for good, until deleted by hand (G8YTZ, 26 Dec
    2026): MIC writes its page each minute but never knew where it had
    written before. Its pages are known by their own label, so nothing
    else (your own pages, other feeds) is ever touched. Returns the names
    taken off."""
    s = ttx_mic_settings()
    keep = f"P{int(s['page'], 16):03X}.tti" if s.get("on") and \
        re.match(r"^[1-8][0-9A-Fa-f]{2}$", str(s.get("page") or "")) else None
    gone = []
    for f in sorted(TTX_DIR.glob("*.tti")) if TTX_DIR.is_dir() else []:
        if f.name == keep:
            continue
        try:
            with open(f, encoding="latin-1") as fh:
                first = fh.readline()
        except OSError:
            continue
        if first.startswith(MIC_LABEL):
            f.unlink(missing_ok=True)
            gone.append(f.stem)
    if gone:
        print(f"[mic] off the air: {' '.join(gone)}")
        WEBSITE_WAKE.set()      # off the index too
    return gone


def mic_watch():
    """Every minute or so, every Lynx unit's SNMP status points onto the MIC
    page, this transmitter's first (tools/ttx_mic.py). Each round starts by
    taking any old MIC page off the air (mic_tidy), so the first round after
    a start clears what an older version left behind."""
    script = APP_DIR / "tools" / "ttx_mic.py"
    while True:
        mic_tidy()
        s = ttx_mic_settings()
        wait = max(1, int(s.get("every_min") or 1)) * 60
        if s.get("on"):
            cmd = [sys.executable, str(script), "--page", str(s["page"]), "--unit", "127.0.0.1",
                   "--station", str(config.get("callsign") or ""),
                   "--post", "http://127.0.0.1:8080"]
            for line in (s.get("units") or "").splitlines():
                if line.strip() and not line.strip().startswith("#"):
                    cmd += ["--unit", line.strip()]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                MIC.update(when=time.time(), ok=r.returncode == 0,
                           message=out if r.returncode == 0 else (err or out))
            except Exception as e:
                MIC.update(when=time.time(), ok=False, message=str(e))
            if not MIC["ok"]:
                print(f"[mic] {MIC['message']}")
        MIC_WAKE.wait(wait)
        MIC_WAKE.clear()


class MicRequest(BaseModel):
    on: bool
    page: str = "642"
    units: str = ""
    every_min: int = 1


@app.get("/api/ttx-mic")
def api_ttx_mic():
    s = ttx_mic_settings()
    return {**s, "ago_s": int(time.time() - MIC["when"]) if MIC["when"] else None,
            "ok": MIC["ok"], "message": MIC["message"]}


@app.post("/api/ttx-mic")
def api_ttx_mic_set(req: MicRequest):
    page = req.page.strip()
    if not re.match(r"^[1-8][0-9A-Fa-f]{2}$", page):
        raise HTTPException(400, "the page is a teletext page number, such as 642")
    no = int(page, 16)
    if no in (0x100, 0x200, 0x300):
        raise HTTPException(400, f"page {page} is LynxFax's own (index, logbook, how to watch)")
    for ref, _ in wiki_entries():
        if int(ref, 16) == no:
            raise HTTPException(400, f"page {page} is a wiki page: choose another")
    web = ttx_website_settings()
    if web.get("on"):
        for line in (web.get("map") or "").splitlines():
            ref = (line.split() or [""])[0]
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref) and int(ref, 16) == no:
                raise HTTPException(400, f"page {page} is a website page: choose another")
    units = []
    for line in req.units.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.match(r"^(?i:ups\s+)?[A-Za-z0-9.-]+(:\d+)?(\s+[\x21-\x7e]{1,64})?$", line):
            raise HTTPException(400, f"'{line}': an address, then the community if it is not lynx, "
                                     "such as 192.168.40.103 public; ups before an APC UPS's address")
        units.append(line)
    config["ttx_mic"] = {"on": req.on, "page": page.upper(), "units": "\n".join(units),
                         "every_min": max(1, min(req.every_min, 60))}
    save_config(config)
    mic_tidy()                  # a page moved or MIC off: the old page leaves the air now
    MIC_WAKE.set()
    WEBSITE_WAKE.set()          # the index lists MIC
    return {"success": True, **api_ttx_mic()}


@app.post("/api/ttx-mic/now")
def api_ttx_mic_now():
    MIC_WAKE.set()
    return {"success": True}


# -- LynxFax weather from the Met Office ---------------------------------------

WEATHER = {"when": 0.0, "ok": None, "message": ""}
WEATHER_WAKE = threading.Event()


def ttx_weather_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_weather"], **(config.get("ttx_weather") or {})}


def weather_watch():
    """Every couple of hours, the Met Office's forecasts for the towns as
    LynxFax weather pages; a page is sent only when it has changed
    (tools/ttx_weather.py)."""
    script = APP_DIR / "tools" / "ttx_weather.py"
    # A restart (an update) does not look again if the last look is recent
    # and its pages are still on air: each look costs two calls a town
    # (Justin, 11 Dec 2026: updates were spending the allowance).
    try:
        last = float(json.loads((APP_DIR / "config" / "ttx_weather.json").read_text()).get("last") or 0)
    except (OSError, ValueError):
        last = 0
    s = ttx_weather_settings()
    wait = max(30, int(s.get("every_min") or 240)) * 60
    left = last + wait - time.time()
    if s.get("on") and 0 < left and any(TTX_DIR.glob("W[1-8]*.tti")):
        WEATHER.update(when=last, ok=True,
                       message=f"Pages from the last look kept; next look in {int(left // 60)} min")
        weather_yellow(bool(METOFFICE_KEY_PATH.exists()), s.get("first", "800"))
        WEATHER_WAKE.wait(left)
        WEATHER_WAKE.clear()
    while True:
        s = ttx_weather_settings()
        wait = max(30, int(s.get("every_min") or 240)) * 60
        weather_yellow(bool(s.get("on") and METOFFICE_KEY_PATH.exists()), s.get("first", "800"))
        if s.get("on") and METOFFICE_KEY_PATH.exists():
            cmd = [sys.executable, str(script), "--first", s["first"], "--area", s.get("area") or "",
                   "--locator", s.get("locator") or "", "--post", "http://127.0.0.1:8080"]
            for line in (s.get("towns") or "").splitlines():
                if line.strip():
                    cmd += ["--town", line.strip()]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                WEATHER.update(when=time.time(), ok=r.returncode == 0,
                               message=out if r.returncode == 0 else (err or out))
            except Exception as e:
                WEATHER.update(when=time.time(), ok=False, message=str(e))
            if not WEATHER["ok"]:
                print(f"[weather] {WEATHER['message']}")
        WEATHER_WAKE.wait(wait)
        WEATHER_WAKE.clear()


def weather_yellow(on, first):
    """The weather on the yellow key of every page whose yellow is spare
    (Justin, 11 Dec 2026): teletext.py reads config/teletext/yellow.json."""
    path = TTX_DIR / "yellow.json"
    want = json.dumps({"page": first, "label": "Weather"}) if on else None
    try:
        have = path.read_text() if path.exists() else None
        if want == have:
            return
        if want is None:
            path.unlink(missing_ok=True)
        else:
            TTX_DIR.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(want)
            os.replace(tmp, path)
    except OSError as e:
        print(f"[weather] yellow key: {e}")


class WeatherRequest(BaseModel):
    on: bool
    first: str = "800"
    area: str = ""
    every_min: int = 240
    towns: str = ""
    locator: str = ""
    key: str = ""               # empty: keep the key already set
    forget_key: bool = False


@app.get("/api/ttx-weather")
def api_ttx_weather():
    s = ttx_weather_settings()
    try:
        key = METOFFICE_KEY_PATH.read_text().strip()
    except OSError:
        key = ""
    return {**s, "key_set": bool(key), "key": key,
            "ago_s": int(time.time() - WEATHER["when"]) if WEATHER["when"] else None,
            "ok": WEATHER["ok"], "message": WEATHER["message"]}


@app.post("/api/ttx-weather")
def api_ttx_weather_set(req: WeatherRequest):
    import importlib.util
    spec = importlib.util.spec_from_file_location("ttx_weather", APP_DIR / "tools" / "ttx_weather.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    first = req.first.strip()
    locator = re.sub(r"[^A-Za-z0-9]", "", req.locator).upper()
    try:
        if locator:
            mod.locator_point(locator)
        town_text = mod.fill_places(req.towns, locator)     # names only: found
        towns = mod.parse_towns(town_text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"looking up the towns: {e}; or give each town's latitude and longitude")
    if req.on and not towns and not locator:
        raise HTTPException(400, "give the towns, or the repeater's locator for one local page")
    towns = towns or [("Local", 0, 0)]
    if not re.match(r"^[1-8][0-9]{2}$", first) or int(first) + len(towns) > 899:
        raise HTTPException(400, "the first page is 100 to 899, with room for every town after it")
    numbers = {mod.page_no(int(first, 16), i) for i in range(len(towns) + 1)}
    if numbers & {0x100, 0x200, 0x300}:
        raise HTTPException(400, "pages 100, 200 and 300 are LynxFax's own: start the weather elsewhere")
    web = ttx_website_settings()
    if web.get("on"):
        for line in (web.get("map") or "").splitlines():
            ref = (line.split() or [""])[0]
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref) and int(ref, 16) in numbers:
                raise HTTPException(400, f"page {ref.upper()} is a website page: start the weather elsewhere")
    for ref, _ in wiki_entries():
        if int(ref, 16) in numbers:
            raise HTTPException(400, f"page {ref} is a wiki page: start the weather elsewhere")
    mic = ttx_mic_settings()
    if mic.get("on") and re.match(r"^[1-8][0-9A-Fa-f]{2}$", str(mic.get("page") or "")) \
            and int(str(mic["page"]), 16) in numbers:
        raise HTTPException(400, f"page {mic['page']} is the MIC page: start the weather elsewhere")
    pc = ttx_powercuts_settings()
    if pc.get("on") and re.match(r"^[1-8][0-9A-Fa-f]{2}$", str(pc.get("page") or "")) \
            and int(str(pc["page"]), 16) in numbers:
        raise HTTPException(400, f"page {pc['page']} is the power cuts page: start the weather elsewhere")
    # Any printable characters, spaces and line breaks from the paste taken out:
    # keys differ in form (a new key had characters the first did not, 11 Dec 2026).
    key = re.sub(r"\s+", "", req.key)
    if key and not re.match(r"^[\x21-\x7e]{20,8000}$", key):
        raise HTTPException(400, "that does not look like a Met Office DataHub key")
    METOFFICE_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if req.forget_key:
        METOFFICE_KEY_PATH.unlink(missing_ok=True)
    if key:
        tmp = METOFFICE_KEY_PATH.with_suffix(".tmp")
        tmp.write_text(key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, METOFFICE_KEY_PATH)
    if req.on and not METOFFICE_KEY_PATH.exists():
        raise HTTPException(400, "enter the Met Office key first")
    old = ttx_weather_settings()
    towns_text = "\n".join(f"{n} {la:.3f} {lo:.3f}" for n, la, lo in mod.parse_towns(town_text))
    config["ttx_weather"] = {"on": req.on, "first": first, "area": req.area.strip()[:24],
                             "every_min": max(30, min(req.every_min, 720)), "towns": towns_text,
                             "locator": locator}
    save_config(config)
    if not req.on and old.get("on"):
        _weather_take_off()
    weather_yellow(bool(req.on and METOFFICE_KEY_PATH.exists()), first)
    WEATHER_WAKE.set()          # look now
    WEBSITE_WAKE.set()          # the index lists the weather, or stops listing it
    return {"success": True, **api_ttx_weather()}


def _weather_take_off():
    """Weather turned off: its pages leave the air."""
    for f in TTX_DIR.glob("W[1-8]*.tti"):
        f.unlink(missing_ok=True)
    (APP_DIR / "config" / "ttx_weather.json").unlink(missing_ok=True)


@app.post("/api/ttx-weather/now")
def api_ttx_weather_now():
    WEATHER_WAKE.set()
    return {"success": True}


# -- LynxFax power cuts from UK Power Networks ----------------------------------

POWERCUTS = {"when": 0.0, "ok": None, "message": ""}
POWERCUTS_WAKE = threading.Event()
CENTRE_LINE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)[\s,]+(-?\d+(?:\.\d+)?)\s*$")


def ttx_powercuts_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_powercuts"], **(config.get("ttx_powercuts") or {})}


def _powercuts_centre_args(centre: str) -> list:
    """--centre LAT LON for "51.180 1.150", --locator for JO01HC."""
    m = CENTRE_LINE.match(centre or "")
    if m:
        return ["--centre", m.group(1), m.group(2)]
    return ["--locator", re.sub(r"[^A-Za-z0-9]", "", centre or "").upper()]


def powercuts_watch():
    """Every quarter of an hour, UK Power Networks' cuts near the repeater as
    a LynxFax page; sent only when it has changed (tools/ttx_powercuts.py)."""
    script = APP_DIR / "tools" / "ttx_powercuts.py"
    while True:
        s = ttx_powercuts_settings()
        wait = max(5, int(s.get("every_min") or 15)) * 60
        if s.get("on") and ((s.get("postcodes") or "").strip() or (s.get("centre") or "").strip()):
            op = s.get("operator") if s.get("operator") in POWERCUTS_KEYS else "ukpn"
            cmd = [sys.executable, str(script), "--page", s["page"], "--area", s.get("area") or "",
                   "--operator", op, "--key-file", str(POWERCUTS_KEYS[op]),
                   "--radius", str(s.get("radius_km") or 30), "--post", "http://127.0.0.1:8080"]
            if (s.get("postcodes") or "").strip():
                cmd += ["--postcodes", s["postcodes"]]
            if (s.get("centre") or "").strip():
                cmd += _powercuts_centre_args(s["centre"])
            w = ttx_weather_settings()
            if w.get("on") and METOFFICE_KEY_PATH.exists():
                cmd += ["--weather", str(w.get("first") or "800")]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                POWERCUTS.update(when=time.time(), ok=r.returncode == 0,
                                 message=out if r.returncode == 0 else (out or err))
            except Exception as e:
                POWERCUTS.update(when=time.time(), ok=False, message=str(e))
            if not POWERCUTS["ok"]:
                print(f"[powercuts] {POWERCUTS['message']}")
        POWERCUTS_WAKE.wait(wait)
        POWERCUTS_WAKE.clear()


class PowerCutsRequest(BaseModel):
    on: bool
    operator: str = "ukpn"
    page: str = "820"
    area: str = ""
    postcodes: str = ""
    centre: str = ""
    radius_km: float = 30
    every_min: int = 15
    key: str = ""               # empty: keep the key already set
    forget_key: bool = False


@app.get("/api/ttx-powercuts")
def api_ttx_powercuts():
    s = ttx_powercuts_settings()
    try:
        key = POWERCUTS_KEYS.get(s.get("operator"), UKPN_KEY_PATH).read_text().strip()
    except OSError:
        key = ""
    return {**s, "key_set": bool(key), "key": key,
            "ago_s": int(time.time() - POWERCUTS["when"]) if POWERCUTS["when"] else None,
            "ok": POWERCUTS["ok"], "message": POWERCUTS["message"]}


@app.post("/api/ttx-powercuts")
def api_ttx_powercuts_set(req: PowerCutsRequest):
    if req.operator not in POWERCUTS_KEYS:
        raise HTTPException(400, "the operator is ukpn, nged, ssen, npg, spen or enwl")
    key_path = POWERCUTS_KEYS[req.operator]
    page = req.page.strip().upper()
    if not re.match(r"^[1-8][0-9A-F]{2}$", page):
        raise HTTPException(400, "the page is 100 to 8FF")
    no = int(page, 16)
    if no in (0x100, 0x200, 0x300):
        raise HTTPException(400, "pages 100, 200 and 300 are LynxFax's own: choose another")
    centre = req.centre.strip()
    m = CENTRE_LINE.match(centre)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if not (49 <= lat <= 61 and -9 <= lon <= 3):
            raise HTTPException(400, "the centre is a latitude and longitude in Great Britain, such as 51.180 1.150")
        centre = f"{lat:.3f} {lon:.3f}"
    elif centre:
        loc = re.sub(r"[^A-Za-z0-9]", "", centre).upper()
        if not re.match(r"^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$", loc):
            raise HTTPException(400, "the centre is a latitude and longitude (51.180 1.150) or a locator (JO01HC)")
        centre = loc
    import importlib.util
    spec = importlib.util.spec_from_file_location("ttx_powercuts", APP_DIR / "tools" / "ttx_powercuts.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    postcodes = " ".join(req.postcodes.upper().replace(",", " ").split())
    try:
        mod.parse_area(postcodes)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if req.on and not postcodes and not centre:
        raise HTTPException(400, "give the area: postcode areas and districts (CT TN23-TN30), or a centre")
    if req.on and req.operator == "enwl" and not centre:
        raise HTTPException(400, "Electricity North West give no postcodes: set a centre and radius for the area")
    if not 2 <= req.radius_km <= 100:
        raise HTTPException(400, "the radius is 2 to 100 km")
    web = ttx_website_settings()
    if web.get("on"):
        for line in (web.get("map") or "").splitlines():
            ref = (line.split() or [""])[0]
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref) and int(ref, 16) == no:
                raise HTTPException(400, f"page {page} is a website page: choose another")
    for ref, _ in wiki_entries():
        if int(ref, 16) == no:
            raise HTTPException(400, f"page {page} is a wiki page: choose another")
    mic = ttx_mic_settings()
    if mic.get("on") and str(mic.get("page") or "").upper() == page:
        raise HTTPException(400, f"page {page} is the MIC page: choose another")
    rd = ttx_roads_settings()
    if rd.get("on") and str(rd.get("page") or "").upper() == page:
        raise HTTPException(400, f"page {page} is the road closures page: choose another")
    w = ttx_weather_settings()
    if w.get("on") and re.match(r"^[1-8][0-9]{2}$", str(w.get("first") or "")):
        towns = len([t for t in (w.get("towns") or "").splitlines() if t.strip()]) or 1
        if no in {int(str(int(str(w["first"])) + i), 16) for i in range(towns + 1)}:
            raise HTTPException(400, f"page {page} is a weather page: choose another")
    key = re.sub(r"\s+", "", req.key)
    if key and not re.match(r"^[\x21-\x7e]{16,4000}$", key):
        raise HTTPException(400, "that does not look like an API key or token")
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if req.forget_key:
        key_path.unlink(missing_ok=True)
    if key:
        tmp = key_path.with_suffix(".tmp")
        tmp.write_text(key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, key_path)
    old = ttx_powercuts_settings()
    config["ttx_powercuts"] = {"on": req.on, "operator": req.operator, "page": page,
                               "area": req.area.strip()[:24],
                               "postcodes": postcodes[:200], "centre": centre, "radius_km": round(req.radius_km, 1),
                               "every_min": max(5, min(req.every_min, 120))}
    save_config(config)
    if (not req.on and old.get("on")) or old.get("page") != page or old.get("operator") != req.operator:
        _powercuts_take_off()
    POWERCUTS_WAKE.set()        # look now
    return {"success": True, **api_ttx_powercuts()}


def _powercuts_take_off():
    """Power cuts turned off or moved: the old page leaves the air (and the
    index, as the page asked to be on it)."""
    for f in TTX_DIR.glob("PC[1-8]*.tti"):
        f.unlink(missing_ok=True)
    (APP_DIR / "config" / "ttx_powercuts.json").unlink(missing_ok=True)
    WEBSITE_WAKE.set()


@app.post("/api/ttx-powercuts/now")
def api_ttx_powercuts_now():
    POWERCUTS_WAKE.set()
    return {"success": True}


ROADS = {"when": 0.0, "ok": None, "message": ""}
ROADS_WAKE = threading.Event()


def ttx_roads_settings() -> dict:
    return {**DEFAULT_CONFIG["ttx_roads"], **(config.get("ttx_roads") or {})}


def lynxfax_rate_env():
    """Every LynxFax download is paced (tools/lynxfax_net.py), at the rate set
    on the road closures card: the tools inherit it from this environment."""
    os.environ["LYNXFAX_KBPS"] = str(int(ttx_roads_settings().get("rate_kbps") or 250))


def roads_watch():
    """Every quarter of an hour, National Highways' closures near the repeater
    as a LynxFax page (tools/ttx_roads.py); the 18 MB feed itself only every
    fetch_min, the page rebuilt from the area kept in between."""
    script = APP_DIR / "tools" / "ttx_roads.py"
    while True:
        s = ttx_roads_settings()
        wait = max(5, int(s.get("every_min") or 15)) * 60
        if s.get("on") and ((s.get("centre") or "").strip() or (s.get("roads") or "").strip()):
            cmd = [sys.executable, str(script), "--page", s["page"], "--area", s.get("area") or "",
                   "--key-file", str(NH_KEY_PATH), "--radius", str(s.get("radius_km") or 50),
                   "--fetch-min", str(int(s.get("fetch_min") or 240)),
                   "--rate", str(int(s.get("rate_kbps") or 250)), "--post", "http://127.0.0.1:8080"]
            cmd = ["nice", "-n", "19"] + cmd        # the 18 MB parse at the lowest priority
            if (s.get("centre") or "").strip():
                cmd += _powercuts_centre_args(s["centre"])
            if (s.get("roads") or "").strip():
                cmd += ["--roads", s["roads"]]
            if s.get("closures_only"):
                cmd.append("--closures-only")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, cwd=str(APP_DIR))
                out = (r.stdout.strip().splitlines() or [""])[-1]
                err = (r.stderr.strip().splitlines() or [""])[-1]
                ROADS.update(when=time.time(), ok=r.returncode == 0,
                             message=out if r.returncode == 0 else (out or err))
            except Exception as e:
                ROADS.update(when=time.time(), ok=False, message=str(e))
            if not ROADS["ok"]:
                print(f"[roads] {ROADS['message']}")
        ROADS_WAKE.wait(wait)
        ROADS_WAKE.clear()


class RoadsRequest(BaseModel):
    on: bool
    page: str = "830"
    area: str = ""
    centre: str = ""
    radius_km: float = 50
    roads: str = ""
    closures_only: bool = False
    every_min: int = 15
    fetch_min: int = 240
    rate_kbps: int = 250
    key: str = ""               # empty: keep the key already set
    forget_key: bool = False


@app.get("/api/ttx-roads")
def api_ttx_roads():
    s = ttx_roads_settings()
    try:
        key = NH_KEY_PATH.read_text().strip()
    except OSError:
        key = ""
    return {**s, "key_set": bool(key), "key": key,
            "ago_s": int(time.time() - ROADS["when"]) if ROADS["when"] else None,
            "ok": ROADS["ok"], "message": ROADS["message"]}


@app.post("/api/ttx-roads")
def api_ttx_roads_set(req: RoadsRequest):
    page = req.page.strip().upper()
    if not re.match(r"^[1-8][0-9A-F]{2}$", page):
        raise HTTPException(400, "the page is 100 to 8FF")
    no = int(page, 16)
    if no in (0x100, 0x200, 0x300):
        raise HTTPException(400, "pages 100, 200 and 300 are LynxFax's own: choose another")
    pc = ttx_powercuts_settings()
    if pc.get("on") and str(pc.get("page") or "").upper() == page:
        raise HTTPException(400, f"page {page} is the power cuts page: choose another")
    mic = ttx_mic_settings()
    if mic.get("on") and str(mic.get("page") or "").upper() == page:
        raise HTTPException(400, f"page {page} is the MIC page: choose another")
    web = ttx_website_settings()
    if web.get("on"):
        for line in (web.get("map") or "").splitlines():
            ref = (line.split() or [""])[0]
            if re.match(r"^[1-8][0-9A-Fa-f]{2}$", ref) and int(ref, 16) == no:
                raise HTTPException(400, f"page {page} is a website page: choose another")
    for ref, _ in wiki_entries():
        if int(ref, 16) == no:
            raise HTTPException(400, f"page {page} is a wiki page: choose another")
    w = ttx_weather_settings()
    if w.get("on") and re.match(r"^[1-8][0-9]{2}$", str(w.get("first") or "")):
        towns = len([t for t in (w.get("towns") or "").splitlines() if t.strip()]) or 1
        if no in {int(str(int(str(w["first"])) + i), 16) for i in range(towns + 1)}:
            raise HTTPException(400, f"page {page} is a weather page: choose another")
    centre = req.centre.strip()
    m = CENTRE_LINE.match(centre)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if not (49 <= lat <= 56 and -7 <= lon <= 2):
            raise HTTPException(400, "the centre is a latitude and longitude in England, such as 51.180 1.150")
        centre = f"{lat:.3f} {lon:.3f}"
    elif centre:
        loc = re.sub(r"[^A-Za-z0-9]", "", centre).upper()
        if not re.match(r"^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$", loc):
            raise HTTPException(400, "the centre is a latitude and longitude (51.180 1.150) or a locator (JO01NE)")
        centre = loc
    roads = " ".join(x.upper() for x in re.split(r"[\s,]+", req.roads) if x)
    for x in roads.split():
        if not re.match(r"^(M\d{1,3}|A\d{1,4}(\(M\))?)$", x):
            raise HTTPException(400, f"'{x}' is not a road number (M20, A2, A1(M))")
    if req.on and not centre and not roads:
        raise HTTPException(400, "give the area: a centre and radius, or a list of roads, or both")
    if not 5 <= req.radius_km <= 200:
        raise HTTPException(400, "the radius is 5 to 200 km")
    key = re.sub(r"\s+", "", req.key)
    if key and not re.match(r"^[0-9A-Za-z]{16,128}$", key):
        raise HTTPException(400, "that does not look like a National Highways subscription key")
    NH_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if req.forget_key:
        NH_KEY_PATH.unlink(missing_ok=True)
    if key:
        tmp = NH_KEY_PATH.with_suffix(".tmp")
        tmp.write_text(key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, NH_KEY_PATH)
    old = ttx_roads_settings()
    config["ttx_roads"] = {"on": req.on, "page": page, "area": req.area.strip()[:24], "centre": centre,
                           "radius_km": round(req.radius_km, 1), "roads": roads[:200],
                           "closures_only": bool(req.closures_only),
                           "every_min": max(5, min(req.every_min, 120)),
                           "fetch_min": max(30, min(req.fetch_min, 1440)),
                           "rate_kbps": max(50, min(req.rate_kbps, 10000))}
    save_config(config)
    lynxfax_rate_env()
    if (not req.on and old.get("on")) or old.get("page") != page:
        _roads_take_off()
    elif (old.get("centre"), old.get("radius_km"), old.get("roads")) != (centre, round(req.radius_km, 1), roads):
        (APP_DIR / "config" / "ttx_roads.json").unlink(missing_ok=True)    # a new area: fetch afresh
    ROADS_WAKE.set()            # look now
    return {"success": True, **api_ttx_roads()}


def _roads_take_off():
    """Road closures turned off or moved: the old page leaves the air."""
    for f in TTX_DIR.glob("RD[1-8]*.tti"):
        f.unlink(missing_ok=True)
    (APP_DIR / "config" / "ttx_roads.json").unlink(missing_ok=True)
    WEBSITE_WAKE.set()


@app.post("/api/ttx-roads/now")
def api_ttx_roads_now():
    ROADS_WAKE.set()
    return {"success": True}


class Rx2mRequest(BaseModel):
    on: bool
    device: str = "auto"
    channel: str = "stereo"
    band: str = "speech"
    gain_db: float = 0.0
    gate_db: float = -50.0


@app.get("/api/rx2m")
def api_rx2m():
    """The 2m receivers: settings, the input found, the sound cards there
    are, and what the mixer says of the input (live, or silence and why)."""
    r = rx2m_settings()
    why = rx2m_why_not(r) if r["on"] else ""
    live = None
    if r["on"] and not why:
        st = switcher_call("GET", "/status") or {}
        live = st.get("rx2m")
    return {**r, "card": rx2m_card(), "device_used": rx2m_device(r),
            "cards": rx2m_cards(), "why_not": why,
            "on_air": bool(rx2m_on()) and tx_running(), "input": live}


@app.post("/api/rx2m")
def api_rx2m_set(req: Rx2mRequest):
    if req.channel not in ("stereo", "left", "right", "both"):
        raise HTTPException(400, "channel is stereo, left, right or both")
    device = req.device.strip() or "auto"
    if device != "auto" and not re.match(r"^[A-Za-z0-9_:=,.-]+$", device):
        raise HTTPException(400, "the device is an ALSA name such as plughw:CARD=Device,DEV=0")
    old = rx2m_settings()
    if req.band not in ("speech", "wide"):
        raise HTTPException(400, "band is speech or wide")
    new = {**old, "on": req.on, "device": device, "channel": req.channel, "band": req.band,
           "gain_db": max(-30.0, min(float(req.gain_db), 30.0)),
           "gate_db": max(-96.0, min(float(req.gate_db), 0.0))}
    config["rx2m"] = new
    save_config(config)
    # Changed on air in the mixer itself: only the input's own pipeline is
    # rebuilt, never the programme (Justin, 21 Dec 2026: the Tx used to take
    # a nap at every change).
    applied = False
    if old != new and config.get("use_switcher", True) and mixer_running():
        r = rx2m_on()
        applied = switcher_call("POST", "/rx2m", {
            "device": r["dev"] if r else "", "channel": new["channel"], "band": new["band"],
            "gain_db": new["gain_db"], "gate_db": new["gate_db"],
            "amixer": [str(c) for c in (new.get("amixer") or []) if str(c).strip()]}) is not None
    return {"success": True, "applied": applied, **api_rx2m()}


@app.get("/api/teletext")
def api_teletext():
    t = {**DEFAULT_CONFIG["teletext"], **(config.get("teletext") or {})}
    why = ""
    if t["on"] and is_atsc3():
        why = "Not sent in ATSC 3.0 mode (teletext is DVB)"
    elif t["on"] and not teletext_on():
        why = "Needs sound priority (encoder.sound_priority) on"
    return {**t, "on_air": bool(teletext_on()) and tx_running(), "why_not": why,
            "folder": str(TTX_DIR), "pages": _ttx_pages()}


@app.post("/api/teletext")
def api_teletext_set(req: TeletextRequest):
    if not 0x20 <= req.pid <= 0x1FFE:
        raise HTTPException(400, "the PID is 0x20 to 0x1FFE")
    ident = config["identity"]
    taken = {int(ident[k]) for k in ("pmt_pid", "video_pid", "audio_pid")}
    if req.pid in taken:
        raise HTTPException(400, f"PID 0x{req.pid:X} is already in use in programme 1")
    initial = req.initial.strip().upper()
    if not re.match(r"^[1-8][0-9A-F]{2}$", initial):
        raise HTTPException(400, "the first page is 100 to 8FF")
    old = {**DEFAULT_CONFIG["teletext"], **(config.get("teletext") or {})}
    new = {"on": req.on, "pid": req.pid, "kbps": max(10, min(req.kbps, 400)),
           "initial": initial, "name": old.get("name") or "LynxFax"}
    config["teletext"] = new
    save_config(config)
    if req.on:
        teletext_pages_dir()
    restarted = False
    if old != new and tx_running() and (old["on"] or new["on"]):
        start_tx()          # tsprio takes its settings as it starts
        restarted = True
    return {"success": True, "restarted": restarted, **api_teletext()}


@app.post("/api/teletext/page/{name}")
async def api_teletext_page(name: str, request: Request):
    """Put one page on air: the body is a TTI file. It goes into
    config/teletext/ as NAME.tti, replacing any of that name, and is on air
    within a couple of seconds, without touching the transmission. How the
    logbook page arrives (tools/ttx_logbook.py)."""
    import teletext
    if not re.match(r"^[A-Za-z0-9_-]{1,40}$", name):
        raise HTTPException(400, "the name is letters, digits, - and _")
    body = await request.body()
    if len(body) > 64 * 1024:
        raise HTTPException(413, "a page is a few kB at most")
    teletext_pages_dir()
    tmp = TTX_DIR / f".{name}.check"
    tmp.write_bytes(body)
    try:
        no, subs = teletext.read_tti(str(tmp))
    except (OSError, ValueError) as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "not a TTI page: " + str(e).replace(str(tmp), name))
    os.replace(tmp, TTX_DIR / f"{name}.tti")
    if body[:200].lower().find(b"de,index:") >= 0:
        WEBSITE_WAKE.set()                        # onto the index straight away
    return {"success": True, "page": f"{no:03X}", "subpages": len(subs)}


@app.delete("/api/teletext/page/{name}")
def api_teletext_page_delete(name: str):
    if not re.match(r"^[A-Za-z0-9_-]{1,40}$", name):
        raise HTTPException(400, "the name is letters, digits, - and _")
    f = TTX_DIR / f"{name}.tti"
    if not f.exists():
        raise HTTPException(404, "no such page")
    f.unlink()
    WEBSITE_WAKE.set()                            # off the index too, if it was on it
    return {"success": True}


class ChatHideRequest(BaseModel):
    name: str
    hide: bool = True


@app.post("/api/chat/hide")
def api_chat_hide(req: ChatHideRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "name needed")
    from urllib.parse import quote
    if mixer_running() and switcher_call("POST", f"/chat/{'hide' if req.hide else 'show'}?name={quote(name)}"):
        return {"success": True, "live": True}
    # Mixer not running: change the list it reads when it starts.
    names = [n for n in _load_chat_hidden() if n.lower() != name.lower()]
    if req.hide:
        names.append(name)
    CHAT_HIDDEN.parent.mkdir(parents=True, exist_ok=True)
    CHAT_HIDDEN.write_text(json.dumps(sorted(names, key=str.lower)))
    return {"success": True, "live": False}


class TakeRequest(BaseModel):
    src: str


@app.post("/api/switcher/take")
def api_switcher_take(req: TakeRequest):
    """The programme bus. On air: a clean cut. Off air: what starts."""
    if req.src not in ("cam", "med"):
        raise HTTPException(400, "src must be cam or med")
    config["source"]["program"] = req.src
    save_config(config)
    live = mixer_running() and switcher_call("POST", f"/take?src={req.src}") is not None
    return {"success": True, "live": live}


class LoadRequest(BaseModel):
    file: str


@app.post("/api/switcher/load")
def api_switcher_load(req: LoadRequest):
    """The media player. On air it changes what the Media input carries."""
    n = _media_name(req.file)
    if not (MEDIA_DIR / n).is_file():
        raise HTTPException(404, "no such file")
    config["source"]["file"] = n
    save_config(config)
    from urllib.parse import quote
    live = mixer_running() and switcher_call("POST", f"/load?file={quote(n)}") is not None
    return {"success": True, "live": live}


@app.post("/api/source")
def api_source(req: SourceUpdate):
    if req.kind not in ("camera", "video", "still", "switcher"):
        raise HTTPException(400, "kind must be camera, video, still or switcher")
    config["source"] = {"kind": req.kind, "file": req.file}
    save_config(config)
    # The feeder first, so the loopback has a format before the encoder
    # opens it - the other order is a race that looks like the media
    # source simply not working.
    stop_feeder()
    if tx_running():
        start_tx()
    return {"success": True, "source": config["source"]}


@app.get("/api/command")
def api_command():
    """The pipeline as it would be built, for when something is wrong.

    Copy it, run it by hand, and whatever fails says why - which is
    considerably faster than guessing at a process that writes its
    errors to a pipe nobody is reading.
    """
    return {"command": build_pipeline(), "last": tx_last_command}


# ── The page ──────────────────────────────────────────────────

PAGE = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lynx-Tx</title>
<link href="/static/bootstrap.min.css" rel="stylesheet">
<style>
  body { background: #1a1a2e; color: #e0e0e0; }
  .card { background: #16213e; border: 1px solid #0f3460; }
  .card-header { background: #0f3460; color: #fff; font-weight: 600; }
  .status-value { font-family: monospace; color: #4ade80; }
  /* Bootstrap's table and muted text both assume a light page. */
  .table { --bs-table-bg: transparent; --bs-table-color: #e0e0e0; }
  .text-muted { color: #9fb3d1 !important; }
  label.small { color: #9fb3d1; }
  /* Tweak cards: each control explains its trade-off and shows the tested value. */
  .help { font-size: .78em; color: #9fb3d1; line-height: 1.35; }
  .tested { font-size: .72em; color: #6b7c99; }
  .tweaks label.small { display: flex; justify-content: space-between; width: 100%; }
  .tv { color: #4ade80; font-family: monospace; }
  .tweaks .form-range { margin-bottom: 0; }
  .status-off { color: #9ca3af; }
  .big-btn { font-size: 1.3em; padding: 0.6em; }
  /* Two views of one page (15 Dec 2026): the transmitter at /, LynxFax at
     /lynxfax. Both keep every card, so the scripts find all they look for. */
  body.v-lynxfax .tx-view { display: none; }
  body:not(.v-lynxfax) #view-lynxfax { display: none; }
</style>
</head><body class="%%VIEW%%">
<div class="container-fluid py-3">

  <div class="d-flex flex-wrap align-items-center gap-2 mb-3">
    <h4 class="mb-0 me-3">&#x1F4E1; Lynx-Tx</h4>
    %%NAV%%
    <span class="btn btn-sm" id="tx-badge"
          style="background:#3a4a63;color:#fff;cursor:default">IDLE</span>
    <span class="btn btn-sm" id="call-badge"
          style="background:#3a4a63;color:#fff;cursor:default">—</span>
    <span class="btn btn-sm" id="libre-badge"
          style="background:#3a4a63;color:#fff;cursor:default">LibreSDR ?</span>
    <span class="btn btn-sm" id="ref-badge"
          style="background:#3a4a63;color:#fff;cursor:default;display:none">10 MHz Reference</span>
    <span class="btn btn-sm" id="sdr-badge"
          style="background:#3a4a63;color:#fff;cursor:default">SDR idle</span>
    <span class="btn btn-sm" id="hdmi-badge"
          style="background:#3a4a63;color:#fff;cursor:default">HDMI ?</span>
    <span class="btn btn-sm" id="board-badge" title="Processor temperature and fan"
          style="background:#3a4a63;color:#fff;cursor:default;display:none">--</span>
    <span class="ms-auto d-flex gap-2 align-items-center">
      <span class="btn btn-sm" id="version-badge" title="Not yet checked: click Check updates"
            style="background:#3a4a63;color:#fff;cursor:default">version ?</span>
      <span class="btn btn-sm" id="snmp-badge" style="background:#b45309;color:#fff;cursor:help;display:none"
            title="">SNMP agent out of date</span>
      <span class="btn btn-sm" id="mem-badge" style="background:#b91c1c;color:#fff;cursor:help;display:none"
            title="">Memory above 4 GB</span>
      <span class="btn btn-sm" id="setup-badge" style="background:#b45309;color:#fff;cursor:help;display:none"
            title="">Run the installer</span>
      <span class="btn btn-sm" id="kernel-badge" onclick="kernelNow()" style="background:#b45309;color:#fff;cursor:help;display:none"
            title="">Kernel update</span>
      <button class="btn btn-sm btn-outline-light" id="update-check-btn" onclick="checkUpdates()">Check updates</button>
      <button class="btn btn-sm btn-warning" id="update-apply-btn" onclick="applyUpdate()" style="display:none">&#x2B06;&#xFE0F; Update</button>
    </span>
  </div>

  <div class="tx-view">
  <div class="row g-3">

    <div class="col-lg-4">
      <div class="card mb-3">
        <div class="card-header">&#x25B6;&#xFE0F; Transmit</div>
        <div class="card-body">
          <div class="small text-muted mb-1">Mode</div>
          <div class="btn-group w-100 mb-3" role="group">
            <button class="btn btn-outline-light" id="mode-dvbs2" onclick="setMode('dvbs2')">DVB-S2</button>
            <button class="btn btn-outline-light" id="mode-atsc3" onclick="setMode('atsc3')">ATSC 3.0</button>
          </div>
          <div class="small text-muted mb-1">SDR</div>
          <div class="d-flex gap-2 mb-1">
            <select class="form-select form-select-sm bg-dark text-light border-secondary"
                    id="sdr-select" onchange="setSdr(this.value)"></select>
            <button class="btn btn-sm btn-outline-light" onclick="scanSdr()">Scan</button>
          </div>
          <div class="d-flex gap-2 mb-1">
            <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                   id="sdr-add" placeholder="Another address, e.g. 192.168.1.50">
            <button class="btn btn-sm btn-outline-light" onclick="addSdr()">Use</button>
          </div>
          <div class="small text-muted mb-3" id="sdr-info">&mdash;</div>
          <div class="d-grid gap-2 mb-3">
            <button class="btn btn-secondary big-btn" id="btn-txon" onclick="startTx()">TX On</button>
            <button class="btn btn-secondary big-btn" id="btn-txoff" onclick="stopTx()">TX Off</button>
          </div>
          <table class="table table-sm table-borderless mb-0">
            <tr><td class="text-muted">Transport stream</td>
                <td class="status-value text-end" id="s-ts">—</td></tr>
            <tr><td class="text-muted">Modulator wants</td>
                <td class="status-value text-end" id="s-want">—</td></tr>
            <tr><td class="text-muted">Underflows</td>
                <td class="status-value text-end" id="s-under">—</td></tr>
            <tr><td class="text-muted">On air for</td>
                <td class="status-value text-end" id="s-up">—</td></tr>
            <tr id="s-fwd-row" style="display:none"><td class="text-muted">Forward power</td>
                <td class="status-value text-end" id="s-fwd">—</td></tr>
            <tr id="s-drive-row" style="display:none"><td class="text-muted">Drive</td>
                <td class="status-value text-end" id="s-drive">—</td></tr>
          </table>
          <div class="small mt-2" id="buffer-line" style="display:none">Buffer: &mdash;</div>
          <div id="buffer-graph" style="display:none;margin-top:4px">
            <div style="position:relative;height:14px;background:#0b0f1d;border:1px solid #0f3460;border-radius:4px;overflow:hidden">
              <div id="bb-fill" style="height:100%;width:0;background:#4ade80;transition:width .4s"></div>
              <div id="bb-min" title="lowest in the last minute"
                   style="position:absolute;top:0;bottom:0;width:2px;background:#fbbf24;left:0"></div>
            </div>
            <div id="bb-scale" style="position:relative;height:14px;font-size:.7em;color:#9fb3d1"></div>
            <canvas id="bb-hist" height="150" style="width:100%;display:block;margin-top:2px;background:#0b0f1d;border:1px solid #0f3460;border-radius:4px"></canvas>
          </div>
          <div class="small mt-2" id="libre-patch">LibreSDR script: checking&hellip;</div>
          <button class="btn btn-sm btn-outline-light mt-2" id="libre-check" onclick="checkLibre()">Check LibreSDR</button>
          <a href="/monitor" class="btn btn-sm btn-outline-light mt-2 ms-1">&#x1F4C8; TX monitor</a>
          <div class="d-flex gap-2 mt-3 pt-2" style="border-top:1px solid #0f3460">
            <button class="btn btn-sm btn-outline-warning flex-fill" onclick="system('restart')">&#x1F504; Restart ROCK</button>
            <button class="btn btn-sm btn-outline-danger flex-fill" onclick="system('shutdown')">&#x23FB; Shut down ROCK</button>
          </div>
        </div>
      </div>

      <div class="card mb-3">
        <div class="card-header">&#x1F50C; PA control</div>
        <div class="card-body">
          <div class="mb-2" id="pa-line">PA relays: not switched by Lynx-Tx</div>
          <div class="small text-muted mb-2">TX On: drive relay on, then the PA relay, a pause to settle,
            then the drive is brought up. TX Off: drive muted first, then the PA relay off, then the drive relay.</div>
          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="pa-en">
            <label class="form-check-label" for="pa-en" style="color:#e8eef9">Switch the PA relays with TX On/Off</label>
          </div>
          <div class="row g-2 mb-2">
            <div class="col-8">
              <label class="small text-muted">Modbus gateway address</label>
              <input class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="pa-host" placeholder="e.g. 192.168.60.75">
            </div>
            <div class="col-4">
              <label class="small text-muted">Port</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-port">
            </div>
          </div>
          <div class="row g-2 mb-3">
            <div class="col-3">
              <label class="small text-muted">Unit</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-unit">
            </div>
            <div class="col-3">
              <label class="small text-muted">Drive coil</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-drive">
            </div>
            <div class="col-3">
              <label class="small text-muted">PA coil</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-pa">
            </div>
            <div class="col-3">
              <label class="small text-muted">Settle (s)</label>
              <input type="number" step="0.1" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-settle">
            </div>
          </div>
          <div class="small text-muted mb-1">Forward power: an input register on the same board,
            0&ndash;10 V as 0&ndash;65535. Watts = (V &minus; zero)&sup2; &times; W per V&sup2;.</div>
          <div class="row g-2 mb-2">
            <div class="col-3">
              <label class="small text-muted">Register</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-fwdreg">
            </div>
            <div class="col-3">
              <label class="small text-muted">Zero (V)</label>
              <input type="number" step="0.0001" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-fwdzero">
            </div>
            <div class="col-3">
              <label class="small text-muted">W per V&sup2;</label>
              <input type="number" step="1" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-fwdk">
            </div>
            <div class="col-3">
              <label class="small text-muted">Minimum (W)</label>
              <input type="number" step="0.5" class="form-control form-control-sm bg-dark text-light border-secondary" id="pa-fwdmin">
            </div>
          </div>
          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="pa-fwdcheck">
            <label class="form-check-label small" for="pa-fwdcheck" style="color:#e8eef9">After key-up, check the
              forward power; if it is under the minimum, mute the drive and switch the PA off</label>
          </div>
          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="pa-confirm">
            <label class="form-check-label small" for="pa-confirm" style="color:#e8eef9">No drive unless the
              relays confirm they are on (refuse TX On otherwise)</label>
          </div>
          <div class="d-flex">
            <button class="btn btn-sm btn-warning flex-fill" onclick="savePa()">Save and check the gateway</button>
          </div>
          <div class="small mt-2 fw-semibold" id="pa-msg"></div>

          <hr class="border-secondary my-3">
          <div class="fw-semibold mb-1" style="color:#e8eef9">&#x1F321;&#xFE0F; Automatic Drive Control</div>
          <div class="mb-2" id="adc-line" style="color:#9fb3d1">Off</div>
          <div class="small text-muted mb-2">Holds the forward power at the target as the PA warms and cools.
            The power slider becomes the <b>maximum</b> drive: the loop only trims below it, never above.
            Slow on purpose, and it holds the drive (and says why) on a sudden drop in power or a lost reading,
            rather than chase a fault. ROCK-made DVB-S2 and ATSC 3.0 only.</div>
          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="adc-en">
            <label class="form-check-label" for="adc-en" style="color:#e8eef9">Trim the drive to hold the forward power</label>
          </div>
          <div class="row g-2 mb-2">
            <div class="col-4">
              <label class="small text-muted">Target (W)</label>
              <input type="number" step="0.5" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-target">
            </div>
            <div class="col-4">
              <label class="small text-muted">Time constant (s)</label>
              <input type="number" step="10" min="60" max="300" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-tau">
            </div>
            <div class="col-4">
              <label class="small text-muted">Range (dB)</label>
              <input type="number" step="0.5" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-range">
            </div>
          </div>
          <div class="row g-2 mb-2">
            <div class="col-4">
              <label class="small text-muted">Hold on drop (dB)</label>
              <input type="number" step="0.5" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-drop">
            </div>
            <div class="col-4">
              <label class="small text-muted">Reflected register</label>
              <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-rlreg" placeholder="-1 = none">
            </div>
            <div class="col-4">
              <label class="small text-muted">Min return loss (dB)</label>
              <input type="number" step="1" class="form-control form-control-sm bg-dark text-light border-secondary" id="adc-rlmin">
            </div>
          </div>
          <div class="d-flex gap-2">
            <button class="btn btn-sm btn-warning flex-fill" onclick="saveAdc()">Save drive control</button>
            <button class="btn btn-sm btn-outline-warning" id="adc-resume" style="display:none"
                    onclick="resumeAdc()">Resume</button>
          </div>
          <div class="small mt-2 fw-semibold" id="adc-msg"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">&#x1F4FB; Modulation</div>
        <div class="card-body">
          <label class="small text-muted">Frequency (MHz)</label>
          <input type="number" step="0.001" class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                 id="m-freq" onchange="saveMod()">
          <div id="mod-atsc3" style="display:none">
            <div class="row g-2 mb-2">
              <div class="col-6">
                <label class="small text-muted">Constellation</label>
                <select class="form-select form-select-sm bg-dark text-light border-secondary"
                        id="a-const" onchange="saveMod()">
                  <option>QPSK</option><option>16QAM</option>
                  <option>64QAM</option><option>256QAM</option>
                </select>
              </div>
              <div class="col-6">
                <label class="small text-muted">Code rate</label>
                <select class="form-select form-select-sm bg-dark text-light border-secondary"
                        id="a-rate" onchange="saveMod()">
                  <option>2/15</option><option>3/15</option><option>4/15</option>
                  <option>5/15</option><option>6/15</option><option>7/15</option>
                  <option>8/15</option><option>9/15</option><option>10/15</option>
                  <option>11/15</option><option>12/15</option><option>13/15</option>
                </select>
              </div>
            </div>
            <div class="small mb-2">TS rate: <span class="status-value" id="a-tsrate">&mdash;</span></div>
            <label class="small text-muted">Output filter</label>
            <select class="form-select form-select-sm bg-dark text-light border-secondary mb-1"
                    id="a-os" onchange="saveMod()">
              <option value="2">2&times; oversample &mdash; DAC at 13.824 MS/s (recommended)</option>
              <option value="1">Off &mdash; DAC at 6.912 MS/s</option>
            </select>
            <div class="text-muted small mb-2">
              The DAC's first image sits at the sample rate less the band edge,
              &plusmn;4.0 MHz from the carrier. Oversampling moves it out to
              about &plusmn;10.9 MHz, where the LibreSDR's own filter removes it.
            </div>
            <div class="text-muted small mb-2">
              6 MHz channel, 8K FFT, guard interval 1024, pilots SP3_4: the structure
              proven on air. Ron Economos W6RZ's gr-atsc3 on the ROCK; the LibreSDR
              transmits the IQ.
            </div>
          </div>
          <div id="mod-dvbs2">
          <label class="small text-muted">Modulator</label>
          <select class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                  id="m-engine" onchange="setEngine(this.value)">
            <option value="rock">ROCK: Ron Economos W6RZ's gr-dtv (any SDR)</option>
            <option value="board">LibreSDR on board: DL1JM's firmware</option>
          </select>
          <label class="small text-muted">Symbol rate (kS/s)</label>
          <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary mb-1"
                 id="m-sr" onchange="saveMod()">
          <div class="small mb-2" style="color:#e8a33d" id="sr-warning" hidden>
            Above about 2000 the spectrum grows notches rather than
            degrading gracefully. Performance-Mode helps, at the cost of
            heat on a board that may run unattended.
          </div>
          <div class="row g-2 mb-2">
            <div class="col-6">
              <label class="small text-muted">Constellation</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary"
                      id="m-const" onchange="saveMod()">
                <option>QPSK</option><option>8PSK</option>
                <option>16APSK</option><option>32APSK</option>
              </select>
            </div>
            <div class="col-6">
              <label class="small text-muted">FEC</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary"
                      id="m-fec" onchange="saveMod()">
                <option>1/2</option><option>3/5</option><option>2/3</option>
                <option>3/4</option><option>4/5</option><option>5/6</option>
                <option>8/9</option><option>9/10</option>
              </select>
            </div>
          </div>
          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="m-pilots"
                   onchange="saveMod()">
            <label class="form-check-label small" for="m-pilots">Pilots</label>
          </div>
          <div id="m-rock-only">
            <label class="small text-muted">Roll-off</label>
            <select class="form-select form-select-sm bg-dark text-light border-secondary mb-1"
                    id="m-rolloff" onchange="saveMod()">
              <option>0.35</option><option>0.25</option><option>0.20</option>
            </select>
            <div class="text-muted small mb-1">The Picotuner's Serit tuner does not take 0.20.</div>
            <div class="small mb-2">TS rate: <span class="status-value" id="m-tsrate">&mdash;</span>
              &middot; DAC <span class="status-value" id="m-dac">&mdash;</span></div>
          </div>
          </div>
          <div class="d-flex justify-content-between align-items-center">
            <label class="small text-muted mb-0">Power (dB)</label>
            <button class="btn btn-sm btn-outline-light py-0" id="p-lock" onclick="togglePowerLock()"
                    title="Lock the power so it cannot be changed by accident">&#x1F513; Unlocked</button>
          </div>
          <input type="range" class="form-range" id="m-power" min="-40" max="0"
                 step="0.5" oninput="document.getElementById('m-power-v').textContent=this.value+' dB'"
                 onchange="saveMod()">
          <div class="text-end status-value" id="m-power-v">—</div>
          <div class="text-muted small" id="m-power-note">
            Below &minus;40 dB this firmware drops PTT, which is how TX Off
            leaves the carrier off.
          </div>
        </div>
      </div>
    </div>

    <div class="col-lg-4">
      <div class="card">
        <div class="card-header">&#x1F3A5; Source</div>
        <div class="card-body">
          <div class="d-flex align-items-center gap-2 mb-2">
            <label class="small text-muted mb-0 text-nowrap" for="e-psize">Programme size</label>
            <select class="form-select form-select-sm bg-dark text-light border-secondary"
                    id="e-psize" onchange="savePsize()"
                    title="Follow HDMI: the size the camera sends at TX On (4K with none). Always 4K: clips and stills at full 4K, a 1080 camera scaled up. Changing it on air restarts the transmission.">
              <option value="auto">Follow HDMI</option>
              <option value="1080">Always 1080</option>
              <option value="2160">Always 4K</option>
            </select>
          </div>
          <div class="small text-muted mb-1">Programme</div>
          <div class="d-flex gap-2 mb-1">
            <button class="btn btn-lg btn-outline-light flex-fill" id="pgm-cam"
                    onclick="takeSrc('cam')">&#x1F4F9; Camera</button>
            <button class="btn btn-lg btn-outline-light flex-fill" id="pgm-med"
                    onclick="takeSrc('med')">&#x1F39E;&#xFE0F; Media</button>
          </div>
          <div class="small mb-1" id="pgm-info">&mdash;</div>
          <div class="text-muted small mb-2" id="hdmi-info">&mdash;</div>
          <div class="small text-muted mb-1">Media player &mdash; click a clip to load it</div>
          <div id="media-list"></div>
          <a href="/media" class="btn btn-sm btn-outline-light w-100 mt-2">&#x1F4C1; Manage media &mdash; upload, check, delete</a>
          <div class="text-muted small mt-2">
            Cuts are clean &mdash; the carrier stays up. Loading a clip while
            Media is on air changes the picture straight away, like a HyperDeck
            on an ATEM. Off air, these choose what starts at key-up.
            Files live in /srv/lynxdeck/media, shared with Lynx-Deck.
          </div>
        </div>
      </div>
      <div class="card mt-3 tweaks">
        <div class="card-header">&#x1F39A;&#xFE0F; Source tweaks</div>
        <div class="card-body">
          <label class="small text-muted">Content &mdash; what you are sending</label>
          <div class="btn-group w-100 mb-1" role="group">
            <button class="btn btn-sm btn-outline-light" id="c-talking" onclick="preset('talking')">&#x1F5E3;&#xFE0F; Talking heads</button>
            <button class="btn btn-sm btn-outline-light" id="c-balanced" onclick="preset('balanced')">&#x2696;&#xFE0F; Balanced</button>
            <button class="btn btn-sm btn-outline-light" id="c-action" onclick="preset('action')">&#x1F3B8; Action</button>
          </div>
          <div class="help mb-3" id="c-help">&mdash;</div>

          <label class="small text-muted">Look-ahead <span class="tv" id="v-look"></span></label>
          <input type="range" class="form-range" id="t-look" min="0" max="1" step="0.1" oninput="tweakChanged()">
          <div class="help mb-1">The controller scores each picture this far ahead of the encoder, so it
            can ease off <i>before</i> a strobe or a burst of motion arrives. Costs the same delay end to
            end &mdash; fine for playout, noticeable on a live camera with talkback. 0 = react only.</div>
          <div class="tested">Tested: <span id="d-look"></span></div>

          <div class="d-flex gap-2 mt-3">
            <button class="btn btn-sm btn-warning flex-fill apply-btn" onclick="applyTweaks()" disabled>Apply</button>
            <button class="btn btn-sm btn-outline-light" onclick="resetTweaks()">Reset to tested</button>
          </div>
          <div class="help mt-1 apply-note"></div>
        </div>
      </div>
    </div>

    <div class="col-lg-4">
      <div class="card">
        <div class="card-header">&#x1F39E;&#xFE0F; Encoder</div>
        <div class="card-body">
          <!-- Camera: shown, not chosen. v4l2src hands the HDMI
               input straight to the encoder with no scaler between
               them, which is why this path costs 44% of a core where
               a converted one costs 135%. A control that is silently
               overwritten is worse than no control at all. -->
          <div id="camera-format" style="display:none">
            <label class="small text-muted">Picture</label>
            <div class="status-value mb-2" id="camera-format-value">&mdash;</div>
            <div class="text-muted small mb-3">
              Resolution and frame rate both follow the HDMI input,
              which takes its format from whatever is plugged in. The
              receiver reports its resolution but not its timings,
              which is why only the one figure appears here.
            </div>
          </div>

          <div id="media-format">
            <label class="small text-muted">Picture</label>
            <select class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                    id="e-format" onchange="saveEnc()">
              <option value="3840x2160">4K UHD &mdash; 3840&times;2160</option>
              <option value="1920x1080">1080p FHD &mdash; 1920&times;1080</option>
              <option value="1280x720">720p HD &mdash; 1280&times;720</option>
              <option value="1024x576">576p SD &mdash; 1024&times;576</option>
            </select>
            <label class="small text-muted">Frame rate</label>
            <select class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                    id="e-fps" onchange="saveEnc()">
              <option value="25">25</option>
              <option value="50">50</option>
            </select>
          </div>

          <div class="form-check form-switch mb-2">
            <input class="form-check-input" type="checkbox" id="e-audio"
                   onchange="saveEnc()">
            <label class="form-check-label small" for="e-audio">Audio</label>
          </div>
          <label class="small text-muted">Sound</label>
          <select class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                  id="e-afmt" onchange="saveEnc()">
            <option value="stereo">Stereo (AAC)</option>
            <option value="5.1">5.1 surround (Dolby Digital AC-3)</option>
          </select>
          <label class="small text-muted">Audio bitrate</label>
          <select class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                  id="e-abr" onchange="saveEnc()">
            <option value="64000">64 kb/s</option>
            <option value="96000">96 kb/s</option>
            <option value="128000">128 kb/s</option>
            <option value="192000">192 kb/s</option>
            <option value="256000">256 kb/s (5.1)</option>
            <option value="384000">384 kb/s (5.1)</option>
            <option value="448000">448 kb/s (5.1)</option>
          </select>
          <div class="text-muted small mb-2">
            Below about 96 kb/s AAC sounds broken in a way easily
            mistaken for a reception problem.
          </div>

        </div>
      </div>
      <div class="card mt-3 tweaks">
        <div class="card-header">&#x1F527; Encoder tweaks &mdash; very advanced</div>
        <div class="card-body">
          <div class="help mb-3" style="color:#e8a33d">Every setting here is a compromise. The tested
            values are what ran 16 minutes of the hardest clip at QPSK 3/4 with nothing late.</div>

          <label class="small text-muted">Rate control</label>
          <select class="form-select form-select-sm bg-dark text-light border-secondary mb-1"
                  id="t-rc" onchange="tweakChanged()">
            <option value="hybrid">Hybrid &mdash; encoder&rsquo;s own control, guarded floor</option>
            <option value="cbr">CBR &mdash; encoder alone</option>
          </select>
          <div class="help mb-1" id="rc-help"></div>
          <div class="tested mb-3">Tested: <span id="d-rc"></span></div>

          <label class="small text-muted">Receiver buffer <span class="tv" id="v-slack"></span></label>
          <input type="range" class="form-range" id="t-slack" min="0.3" max="1.0" step="0.05" oninput="tweakChanged()">
          <div class="help mb-1">How far ahead of need pictures are sent. More rides out bigger bursts,
            but every receiver must hold it: the spec limit is 1.0 s; the Sony KD-65X850B is happy at
            0.9 s. Keep 0.6 s for an unknown receiver.</div>
          <div class="tested mb-3">Tested: <span id="d-slack"></span></div>

          <label class="small text-muted">Finest QP <span class="tv" id="v-qp"></span></label>
          <input type="range" class="form-range" id="t-qp" min="20" max="40" step="1" oninput="tweakChanged()">
          <div class="help mb-1">The sharpest the encoder may go. Lower = crisper stills, faces and
            text, using spare channel in calm scenes &mdash; but bigger keyframes (QP 30: ~0.27 s of
            channel each). Hard scenes are unaffected: the floor rises there anyway.</div>
          <div class="tested mb-3">Tested: <span id="d-qp"></span></div>

          <label class="small text-muted">Keyframe interval</label>
          <select class="form-select form-select-sm bg-dark text-light border-secondary mb-1"
                  id="t-gop" onchange="tweakChanged()">
            <option value="25">1 s</option><option value="50">2 s</option>
            <option value="75">3 s</option><option value="100">4 s</option>
            <option value="150">6 s</option>
          </select>
          <div class="help mb-1">Longer spends fewer bits on keyframes and more on the pictures
            between them &mdash; but a receiver tuning in, or recovering from a dropout, waits up to
            this long for a picture.</div>
          <div class="tested mb-3">Tested: <span id="d-gop"></span></div>

          <div id="hy-only">
            <label class="small text-muted">Floor reacts <span class="tv" id="v-tgt"></span></label>
            <input type="range" class="form-range" id="t-tgt" min="0.1" max="0.6" step="0.05" oninput="tweakChanged()">
            <div class="d-flex justify-content-between help"><span>&larr; early: softer, smooth</span><span>late: sharper, riskier &rarr;</span></div>
            <div class="help mb-1">How full the buffer may get before the floor starts rising.</div>
            <div class="tested mb-3">Tested: <span id="d-tgt"></span></div>

            <label class="small text-muted">Encoder aim <span class="tv" id="v-aim"></span></label>
            <input type="range" class="form-range" id="t-aim" min="0.85" max="1.0" step="0.01" oninput="tweakChanged()">
            <div class="help mb-1">The encoder&rsquo;s own target, as a share of the picture&rsquo;s real
              channel. Keep it under 100%: above, the encoder and the floor fight and the floor sticks high.</div>
            <div class="tested mb-3">Tested: <span id="d-aim"></span></div>
          </div>

          <div id="cbr-only">
            <label class="small text-muted">Picture share <span class="tv" id="v-share"></span></label>
            <input type="range" class="form-range" id="t-share" min="0.5" max="0.97" step="0.01" oninput="tweakChanged()">
            <div class="help mb-1">CBR only: the encoder&rsquo;s target as a share of what sound and tables
              leave. The rest is headroom for its overshoots &mdash; with nothing to guard them, keep it
              at 0.85 or below.</div>
            <div class="tested mb-3">Tested: <span id="d-share"></span></div>
          </div>

          <div class="form-check form-switch mb-1">
            <input class="form-check-input" type="checkbox" id="t-prio" onchange="tweakChanged()">
            <label class="form-check-label small" for="t-prio">Sound priority</label>
          </div>
          <div class="help mb-3">Sound always goes before pictures in the multiplex, so a burst of
            picture can never make the sound drop out. Leave on.</div>

          <div class="d-flex gap-2">
            <button class="btn btn-sm btn-warning flex-fill apply-btn" onclick="applyTweaks()" disabled>Apply</button>
            <button class="btn btn-sm btn-outline-light" onclick="resetTweaks()">Reset to tested</button>
          </div>
          <div class="help mt-1 apply-note"></div>
        </div>
      </div>
    </div>

  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F3F7;&#xFE0F; Identity &mdash; what receivers are told</div>
        <div class="card-body">
          <div class="small mb-3" style="color:#e8a33d">
            A TV remembers a channel by three numbers &mdash; <b>Original network ID</b>,
            <b>Transport stream ID</b> and <b>Service ID</b>. Change any of them and every
            viewer has to rescan. The names are only what it displays. Hierarchy:
            network &rarr; multiplex (carrier) &rarr; provider &rarr; service.
          </div>
          <div class="row g-3">
            <div class="col-md-4">
              <label class="small text-muted">Service name</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-call" maxlength="32" onchange="saveIdent()">
              <div class="text-muted small">The channel viewers see, e.g. <i>GB3OO HD</i>.
                One per programme. Carried in the SDT.</div>
            </div>
            <div class="col-md-4">
              <label class="small text-muted">Provider name</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-prov" maxlength="32" onchange="saveIdent()">
              <div class="text-muted small">Who makes the service, e.g. <i>GB3OO Folkestone</i>.
                In the SDT; many TVs only show it in channel info.</div>
            </div>
            <div class="col-md-4">
              <label class="small text-muted">Network name</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-netname" maxlength="32" onchange="saveIdent()">
              <div class="text-muted small">The whole family of repeaters, e.g.
                <i>Kent DATV Repeaters</i> &mdash; the same on every site. In the NIT;
                what most TVs show as the network.</div>
            </div>

            <div class="col-md-3">
              <label class="small text-muted">Network ID</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-netid" onchange="saveIdent()">
              <div class="text-muted small">Identifies the network in the NIT. Same on every
                site. 0xFF01&ndash;0xFFFF are for private use and never clash with a broadcaster.</div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Original network ID <span style="color:#e8a33d">&#9679;</span></label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-onid" onchange="saveIdent()">
              <div class="text-muted small">Who originated the stream &mdash; normally the same as
                Network ID. Part of the triplet.</div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Transport stream ID <span style="color:#e8a33d">&#9679;</span></label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-tsid" onchange="saveIdent()">
              <div class="text-muted small">One per carrier (multiplex), not per site: a second
                mux on the same site gets its own. Part of the triplet.</div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Service ID <span style="color:#e8a33d">&#9679;</span></label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-sid" onchange="saveIdent()">
              <div class="text-muted small">One per programme, unique across the whole network.
                Part of the triplet. Also called Program ID.</div>
            </div>

            <div class="col-md-3">
              <label class="small text-muted">Service type</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary"
                      id="i-stype" onchange="saveIdent()">
                <option value="digital_tv">Digital TV (0x01)</option>
                <option value="advanced_codec_digital_hdtv">Advanced codec HD (0x19)</option>
                <option value="hevc_digital_hdtv">HEVC HD/UHD (0x1F)</option>
              </select>
              <div class="text-muted small">How the service is labelled. Most sets accept 0x01;
                a few only play HEVC labelled 0x1F.</div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Logical channel number</label>
              <input type="number" min="0" max="1023"
                     class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="i-lcn" onchange="saveIdent()">
              <div class="form-check form-switch mt-1">
                <input class="form-check-input" type="checkbox" id="i-lcnvis" onchange="saveIdent()">
                <label class="form-check-label small" for="i-lcnvis">Visible</label>
              </div>
              <div class="text-muted small">Position in the TV's channel list. In the NIT (EACEM
                descriptor). 0 sends none.</div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">PIDs &mdash; PMT / video / audio</label>
              <div class="d-flex gap-1">
                <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                       id="i-pmt" onchange="saveIdent()">
                <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                       id="i-vpid" onchange="saveIdent()">
                <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                       id="i-apid" onchange="saveIdent()">
              </div>
              <div class="text-muted small">Where each stream sits inside the multiplex. House
                standard 0x100 / 0x101 / 0x102. The PCR travels on the video PID.</div>
            </div>
            <div class="col-md-3">
              <div class="form-check form-switch mt-4">
                <input class="form-check-input" type="checkbox" id="i-nit" onchange="saveIdent()">
                <label class="form-check-label small" for="i-nit">Send NIT</label>
              </div>
              <div class="text-muted small">Network name, the carrier's own tuning parameters
                (from Modulation) and the LCN.</div>
              <div class="small mt-1" id="i-nit-status">&mdash;</div>
            </div>
          </div>
          <div class="small mt-2" style="color:#f87171" id="i-error"></div>
        </div>
      </div>
    </div>
  </div>
  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F310; Network &mdash; this board's own address</div>
        <div class="card-body">
          <div class="small mb-2" id="n-now" style="color:#9fb3d1">&mdash;</div>
          <div class="row g-3 align-items-end">
            <div class="col-md-2">
              <label class="small text-muted">Address from</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary"
                      id="n-method" onchange="netShow()">
                <option value="auto">DHCP (the router)</option>
                <option value="manual">Fixed (set here)</option>
              </select>
            </div>
            <div class="col-md-3 n-fixed">
              <label class="small text-muted">Address / prefix</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="n-addr" placeholder="192.168.0.50/24">
            </div>
            <div class="col-md-2 n-fixed">
              <label class="small text-muted">Gateway</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="n-gw" placeholder="192.168.0.1">
            </div>
            <div class="col-md-2 n-fixed">
              <label class="small text-muted">DNS</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="n-dns" placeholder="192.168.0.1">
            </div>
            <div class="col-md-3 d-flex gap-2">
              <button class="btn btn-sm btn-outline-light n-fixed" onclick="netUseNow()"
                      title="Fill in what DHCP gave it now">Use current</button>
              <button class="btn btn-sm btn-warning" onclick="netApply()">Apply</button>
            </div>
          </div>
          <div class="text-muted small mt-2">A fixed address keeps the ROCK reachable when it
            starts before the router (after a power cut). Use the same address as any
            reservation in the router. If the gateway does not answer within 30 s of a
            change, the old setting comes back by itself. The SDR's own port is not touched.</div>
          <div class="small mt-1" style="color:#f87171" id="n-error"></div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4DD; Logging &mdash; send the logs to a syslog server</div>
        <div class="card-body">
          <div class="row g-3 align-items-end">
            <div class="col-md-4">
              <label class="small text-muted">Syslog server (empty = off)</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="sl-server" placeholder="off">
            </div>
            <div class="col-md-3 d-flex gap-2">
              <button class="btn btn-sm btn-warning" onclick="syslogApply()">Apply</button>
            </div>
          </div>
          <div class="text-muted small mt-2">The Tx's log and the mixer's go to this server as they
            happen (UDP, port 514 unless given as address:port), so they survive a reboot and can be
            read beside a Lynx Deck's. A Synology's Log Center, or any syslog server, will take them.
            Nothing is kept on the ROCK.</div>
          <div class="small mt-1" id="sl-msg"></div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F5BC;&#xFE0F; Programme 2 &mdash; 4K stills carousel</div>
        <div class="card-body">
          <div class="row g-3 align-items-end">
            <div class="col-md-2">
              <div class="form-check form-switch">
                <input class="form-check-input" type="checkbox" id="p2-on" onchange="carSave()">
                <label class="form-check-label small" for="p2-on">On</label>
              </div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Service name</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-name" maxlength="32" onchange="carSave()">
            </div>
            <div class="col-md-2">
              <label class="small text-muted">Service ID</label>
              <input type="number" min="1" max="65535" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-sid" onchange="carSave()">
            </div>
            <div class="col-md-2">
              <label class="small text-muted">LCN</label>
              <input type="number" min="0" max="1023" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-lcn" onchange="carSave()">
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Each still on screen (s)</label>
              <input type="number" min="5" max="3600" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-secs" onchange="carSave()">
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Room reserved (kb/s)</label>
              <input type="number" min="0" max="5000" step="50" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-res" onchange="carSave()">
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Keyframe every (s)</label>
              <input type="number" min="1" max="60" step="1" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-key" onchange="carSave()">
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Picture quality (QP)</label>
              <input type="number" min="20" max="51" step="1" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="p2-qp" onchange="carSave()">
            </div>
          </div>
          <div class="small mt-2" id="p2-status">&mdash;</div>
          <div class="text-muted small mt-1">A second programme in the same carrier: the stills in
            the media library, in name order (01_, 02_ ... set the sequence), shown in 4K HEVC. It
            travels in the packets the channel would otherwise fill with stuffing. Room reserved
            takes that much off the live picture while programme 2 is on, so its stills always
            find space: raise it if programme 2's picture drops out on detailed stills, 0 for none.
            Picture quality: lower is sharper and bigger. Each still has to reach the receiver
            within about 4 s through the spare packets, so a 4K keyframe should stay well under
            half a megabyte: QP 40 suits photographs (34 gave 1 to 1.4 MB, and stills arrived with
            their bottoms missing or not at all, 10 Nov 2026). The carousel log
            (/tmp/lynx-carousel.log) gives its rate each minute.
            Keyframe every: how long a viewer switching over may wait for a picture. Halving it
            about doubles programme 2's rate, so give it more room reserved to match.
            Takes effect at the next TX On.</div>
          <div class="small mt-1" style="color:#f87171" id="p2-error"></div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4AC; BATC chat on air</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-4">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="c-on" onchange="saveChat()">
                <label class="form-check-label" style="color:#e8eef9" for="c-on">Show BATC chat on the programme</label>
              </div>
              <label class="small text-muted">BATC stream</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="c-room" maxlength="40" onchange="saveChat()">
              <div class="text-muted small">Whose chat: the end of its BATC address
                (batc.org.uk/live/<i>gb3oo</i>). Empty: the one named after your callsign.
                New messages appear as blue bubbles on the right, between a third and three quarters of the way down (clear of a receiver's MER display), newest at the bottom, 15 s each, on Camera
                and Media alike. Changing this never interrupts the transmission.</div>
              <div class="small mt-2" id="c-status">&mdash;</div>
            </div>
            <div class="col-md-5">
              <label class="small text-muted">Last 50 messages, newest first &mdash; Hide keeps a sender off air</label>
              <div id="c-recent" class="small" style="max-height:22rem;overflow-y:auto"></div>
            </div>
            <div class="col-md-3">
              <label class="small text-muted">Hidden senders</label>
              <div id="c-hidden" class="small"></div>
              <div class="text-muted small mt-2">To report a message to BATC:
                <a href="https://batc.org.uk/incident-report-form/" target="_blank" rel="noopener">incident
                report form</a>, choose <i>BATC Streamer chat</i>.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F399;&#xFE0F; Analogue input (mixed into the programme sound)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="rx-on" onchange="saveRx()">
                <label class="form-check-label" style="color:#e8eef9" for="rx-on">Mix the analogue input into the programme sound</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-8">
                  <label class="small text-muted">Input</label>
                  <input type="text" id="rx-device" maxlength="60" style="color:#fff" placeholder="auto"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Channel</label>
                  <select id="rx-channel" class="form-select form-select-sm bg-dark text-light border-secondary">
                    <option value="stereo">Stereo pair (two receivers)</option><option value="left">Mono to the left</option><option value="right">Mono to the right</option><option value="both">Mono to both</option>
                  </select>
                </div>
                <div class="col-12">
                  <label class="small text-muted">Bandwidth</label>
                  <select id="rx-band" class="form-select form-select-sm bg-dark text-light border-secondary">
                    <option value="speech">250 Hz to 4 kHz (2m receivers)</option><option value="wide">20 Hz to 15 kHz (announcements)</option>
                  </select>
                </div>
                <div class="col-4">
                  <label class="small text-muted">Gate (dBFS; -96 off)</label>
                  <input type="number" min="-96" max="0" step="1" id="rx-gate"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Trim (dB)</label>
                  <input type="number" min="-30" max="30" step="1" id="rx-gain"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <button class="btn btn-outline-light btn-sm" onclick="saveRx()">Save</button>
              <span class="small ms-2" id="rx-status"></span>
            </div>
            <div class="col-md-7">
              <div class="small mb-2" id="rx-input">&mdash;</div>
              <div class="text-muted small">An analogue input mixed into the programme's own sound, always heard:
                2m receivers (<i>250 Hz to 4 kHz</i>) or announcements (<i>20 Hz to 15 kHz</i>). <i>Stereo pair</i>: the input's left on the programme's left and its
                right on the right (front left and right in 5.1), so two receivers can be heard at once.
                One receiver on the jack (mono): <i>Mono to the left</i>, <i>to the right</i> or <i>to both</i>.
                Input <i>auto</i> is the board's 3.5 mm jack (the ring nearest the sleeve: one mic input, so one
                receiver) at line level, about +2 dBu full scale; two receivers want a USB stereo line input,
                named here as an ALSA device such as plughw:CARD=Device,DEV=0 (the cards found are listed above).
                Feed it the rig's own audio, squelched by the rig (CTCSS and RF squelch); line-up 0 dBu (PPM 4) at -18 dBFS wants
                about 20 dB of pad. Each side is processed as Justin's ATEM has its 2m input: the band's filters, a noise gate
                (60 dB down below the gate level, to keep out any hiss left between overs), a 2:1
                compressor from -30 dBFS, +10 dB make-up and a limiter at -12 dBFS. Changes take effect on air at once,
                without stopping the transmission (the receivers drop out for a second).</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4E1; Stream out (RTMP)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="so-on" onchange="saveStream()">
                <label class="form-check-label" style="color:#e8eef9" for="so-on">Stream</label>
              </div>
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="so-always" onchange="saveStream()">
                <label class="form-check-label" style="color:#e8eef9" for="so-always">Also while the transmitter is off</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-5">
                  <label class="small text-muted">Video</label>
                  <select class="form-select form-select-sm bg-dark text-light border-secondary" id="so-video" onchange="saveStream()">
                    <option value="h265">H.265 as transmitted</option>
                    <option value="h264">H.264 (hardware)</option>
                  </select>
                </div>
                <div class="col-4">
                  <label class="small text-muted">H.264 size</label>
                  <select class="form-select form-select-sm bg-dark text-light border-secondary" id="so-height" onchange="saveStream()">
                    <option value="720">720p</option>
                    <option value="1080">1080p</option>
                    <option value="2160">2160p (4K)</option>
                  </select>
                </div>
                <div class="col-3">
                  <label class="small text-muted">kb/s</label>
                  <input type="number" min="500" max="40000" step="100" id="so-kbps" onchange="saveStream()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Server</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                     id="so-url" maxlength="200" onchange="saveStream()" placeholder="rtmp://rtmp.batc.org.uk/live">
              <label class="small text-muted">Stream key</label>
              <input type="password" class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                     id="so-key" maxlength="200" autocomplete="off">
              <button class="btn btn-outline-light btn-sm" onclick="saveStream()">Save</button>
              <span class="small ms-2" id="so-keyst"></span>
            </div>
            <div class="col-md-7">
              <div class="small mb-2" id="so-status">&mdash;</div>
              <div class="text-muted small"><b>H.264:</b> For the BATC streamer, which keeps the sound but
                drops H.265 pictures. Decoded and re-encoded on the ROCK's video hardware (almost no CPU),
                sharing the encoder with the on-air picture: watch the Transmit card's slack and late count
                when you first try it. About 2,500 kb/s suits 720p, 4,000 to 6,000 1080p; 4K needs 15,000 or
                more and an upload to match.<br>
                <b>H.265:</b> Goes out exactly as transmitted, with no second encode,
                as Enhanced RTMP. Needs ffmpeg 6.1 or later (in use: <span id="so-ff">?</span>; Debian's 5.1 is too old, so
                stream out has its own: sudo bash tools/install-stream-ffmpeg.sh), and a server
                that accepts H.265: classic RTMP servers take only H.264, and refuse it. Stereo sound is
                copied; 5.1 becomes stereo AAC. With the transmitter off (and the second switch on) the
                same programme is encoded and streamed with no RF at all: the SDR and PA are left
                alone. TX On and TX Off each interrupt the stream for a few seconds. It runs apart from the transmitter: if the internet or the
                server goes, only the stream stops, and it retries on its own (5 s, doubling to a minute).
                The key is kept on the ROCK and never shown; leave the box empty to keep the saved one.
                Log: /tmp/lynx-stream.log.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F310; SRT out (as transmitted, to an edge server)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="srt-on" onchange="saveSrt()">
                <label class="form-check-label" style="color:#e8eef9" for="srt-on">Send</label>
              </div>
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="srt-always" onchange="saveSrt()">
                <label class="form-check-label" style="color:#e8eef9" for="srt-always">Also while the transmitter is off</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-8">
                  <label class="small text-muted">Far end (host or IP)</label>
                  <input type="text" id="srt-host" maxlength="120" onchange="saveSrt()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Port</label>
                  <input type="number" min="1" max="65535" id="srt-port" onchange="saveSrt()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-3">
                  <label class="small text-muted">Latency (ms)</label>
                  <input type="number" min="20" max="8000" step="10" id="srt-lat" onchange="saveSrt()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Rate cap (Mb/s)</label>
                  <input type="number" min="0" max="1000" step="1" id="srt-cap" onchange="saveSrt()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-6">
                  <label class="small text-muted">Stream ID (if the far end wants one)</label>
                  <input type="text" id="srt-sid" maxlength="200" onchange="saveSrt()"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Passphrase (10 to 79 characters; optional)</label>
              <input type="password" id="srt-pw" maxlength="79" autocomplete="off"
                     class="form-control form-control-sm bg-dark text-light border-secondary mb-2">
              <button class="btn btn-outline-light btn-sm" onclick="saveSrt()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="saveSrt(true)">Clear passphrase</button>
              <span class="small ms-2" id="srt-pwst"></span>
            </div>
            <div class="col-md-7">
              <div class="small mb-2" id="srt-status">&mdash;</div>
              <div class="text-muted small">The transport stream exactly as transmitted (both programmes, the
                EPG, the NIT and the time), with the modulator's padding left out: no encoding at all. Lynx-Tx
                calls the far end (SRT caller), so nothing needs opening at the site. Point it at an edge
                server that serves the viewers; never at viewers directly. Latency: about four times the
                round trip to the far end, 500 ms to be safe on the internet. Rate cap: the fastest a burst
                may leave, so a slow upload does not clip it; under a quarter of the upload speed (12 for a
                50 Mb/s line), latency 400 with 12; 0 for none. It runs apart from the
                transmitter: if the far end or the internet goes, only this stops, and it retries on its own.
                The passphrase is kept on the ROCK and never shown; leave the box empty to keep the saved
                one. Log: /tmp/lynx-srt.log.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  </div>

  <div id="view-lynxfax">
  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4FA; LynxFax teletext (press the red button)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="ttx-on" onchange="saveTtx()">
                <label class="form-check-label" style="color:#e8eef9" for="ttx-on">Send teletext</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-4">
                  <label class="small text-muted">Rate (kb/s)</label>
                  <input type="number" min="10" max="400" step="10" id="ttx-kbps"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">PID</label>
                  <input type="text" id="ttx-pid" maxlength="6"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">First page</label>
                  <input type="text" id="ttx-initial" maxlength="3"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <button class="btn btn-outline-light btn-sm" onclick="saveTtx()">Save</button>
              <span class="small ms-2" id="ttx-status"></span>
            </div>
            <div class="col-md-7">
              <div class="small mb-2" id="ttx-pages">&mdash;</div>
              <div class="text-muted small">EBU teletext in programme 1, to the DVB standard (EN 300 472): VLC,
                Enigma2 boxes such as the Zgemma, and TVs with a DVB tuner show it on the teletext key, with
                the coloured keys jumping between pages. The pages are TTI files (draw them in edit.tf) in
                <span id="ttx-folder">config/teletext</span> on the ROCK; a changed file is on air within a couple
                of seconds. Other machines send pages with POST /api/teletext/page/NAME (the logbook:
                tools/ttx_logbook.py). The rate is taken off the picture while teletext is on: 50 kb/s sends
                a page about every quarter of a second. Changing these settings restarts the transmission
                for a moment. Needs sound priority on; not sent in ATSC 3.0.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F310; LynxFax website (pages from the repeater's website)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="ws-on" onchange="saveWebsite()">
                <label class="form-check-label" style="color:#e8eef9" for="ws-on">Keep the website pages up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-8">
                  <label class="small text-muted">Website</label>
                  <input type="text" id="ws-site" style="color:#fff" placeholder="https://gb3jt.co.uk"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="2" max="120" id="ws-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Pages, one a line: the page's address (numbered from 400 in turn), or page number, address and title, such as 500 https://gb3jt.co.uk/1805-2/ Technical</label>
              <textarea id="ws-map" rows="6" placeholder="110 6 About GB3JT&#10;500 1805 Technical"
                        class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                        style="font-family:monospace;color:#fff"></textarea>
              <div class="form-check mb-2">
                <input class="form-check-input" type="checkbox" id="ws-index">
                <label class="form-check-label small" style="color:#e8eef9" for="ws-index">Write the index (page 100) from these</label>
              </div>
              <button class="btn btn-outline-light btn-sm" id="ws-save" onclick="saveWebsite()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="websiteNow()">Look now</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="websitePages()">List the website's pages</button>
              <div class="small mt-2" id="ws-status"></div>
            </div>
            <div class="col-md-6">
              <div class="small mb-2" id="ws-pages"></div>
              <div class="text-muted small">Lynx-Tx asks the website (WordPress) every few minutes when each
                page last changed, and rebuilds only the ones that have: English only, fitted to teletext's 40
                columns, long pages as rotating subpages (1/3, 2/3...). Pages that need a log-in are never
                sent. To decide exactly what goes on air, add a hidden LynxFax block to a website page,
                <code>&lt;div class="lynxfax" style="display:none"&gt;</code> with &lt;h2&gt; (a new screen),
                &lt;h3&gt;, &lt;p&gt; and &lt;ul&gt;: visitors never see it, and LynxFax uses only that.
                A page without one is converted whole, and may run on to the next numbers (500, 501...).</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4D6; LynxFax wiki (sections of your repeater's wiki page)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="wk-on" onchange="saveWiki()">
                <label class="form-check-label" style="color:#e8eef9" for="wk-on">Keep the wiki pages up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-8">
                  <label class="small text-muted">Wiki page</label>
                  <input type="text" id="wk-page" style="color:#fff" placeholder="https://wiki.batc.org.uk/My_Repeater"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="10" max="1440" id="wk-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Sections, one a line: page number and the section's heading as on the wiki; add " = " and a shorter title for the banner if you like</label>
              <textarea id="wk-map" rows="6" placeholder="610 How it all fits together = How it fits&#10;611 Watch it now"
                        class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                        style="font-family:monospace;color:#fff"></textarea>
              <button class="btn btn-outline-light btn-sm" id="wk-save" onclick="saveWiki()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="wikiNow()">Look now</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="wikiSections()">List the page's sections</button>
              <div class="small mt-2" id="wk-status"></div>
            </div>
            <div class="col-md-6">
              <div class="small mb-2" id="wk-sections"></div>
              <div class="text-muted small">Point this at your repeater's own page on the BATC wiki, or any
                MediaWiki wiki, and choose the sections to put on air: each becomes one teletext page, its
                sub-sections starting new screens, long ones as rotating subpages (up to 9). Lynx-Tx asks the
                wiki only for the page's revision number each time and rebuilds when it has been edited, so
                editing the wiki updates the teletext. Tables become lists; diagrams are left out. A
                sub-section given a page of its own is left out of its parent's page. The website card's
                index (page 100) lists these pages too.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4DF; LynxFax MIC (Monitoring &amp; Information Centre)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="mic-on" onchange="saveMic()">
                <label class="form-check-label" style="color:#e8eef9" for="mic-on">Keep the MIC page up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-6">
                  <label class="small text-muted">Page</label>
                  <input type="text" id="mic-page" maxlength="3" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-6">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="1" max="60" id="mic-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Other units, one a line: the address, then the SNMP community if it is not lynx (Lynx-Edge's own agent uses public). An APC UPS's network card is found by itself (SNMP v1, community public unless given)</label>
              <textarea id="mic-units" rows="4" placeholder="192.168.40.117&#10;192.168.40.103 public&#10;192.168.60.11"
                        class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                        style="font-family:monospace;color:#fff"></textarea>
              <button class="btn btn-outline-light btn-sm" id="mic-save" onclick="saveMic()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="micNow()">Look now</button>
              <div class="small mt-2" id="mic-status"></div>
            </div>
            <div class="col-md-6">
              <div class="text-muted small">MIC, after the BBC's Monitoring &amp; Information Centre: every SNMP
                status point of this transmitter and of the Lynx units listed (Lynx Deck, Lynx-Edge, and later
                Lynx-Rx and the combiner), a unit to a subpage, read from the Lynx MIB in the same words and
                units as Home Assistant's. This transmitter always comes first. A unit that does not answer
                says so in red. Each unit needs its SNMP agent on (Lynx-Edge: Config, Monitoring) and the
                ROCK allowed to reach it on UDP 161. The index lists the page.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4D2; LynxFax logbook (page 200 from QRZ)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="lb-on" onchange="saveLogbook()">
                <label class="form-check-label" style="color:#e8eef9" for="lb-on">Keep page 200 up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-4">
                  <label class="small text-muted">Logbook callsign</label>
                  <input type="text" id="lb-station" maxlength="12" placeholder="GB3JT" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="2" max="60" id="lb-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-5">
                  <label class="small text-muted">QRZ logbook API key</label>
                  <div class="input-group input-group-sm">
                    <input type="password" id="lb-key" autocomplete="off" style="color:#fff"
                           class="form-control form-control-sm bg-dark border-secondary">
                    <button class="btn btn-outline-secondary" type="button" title="Show or hide the key"
                            onclick="const k = document.getElementById('lb-key'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
                  </div>
                </div>
              </div>
              <button class="btn btn-outline-light btn-sm" id="lb-save" onclick="saveLogbook()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="logbookNow()">Look now</button>
              <button class="btn btn-outline-danger btn-sm ms-1" onclick="forgetLogbookKey()">Forget key</button>
              <div class="small mt-2" id="lb-status"></div>
            </div>
            <div class="col-md-7">
              <div class="text-muted small">Page 200 shows the latest stations in this repeater's QRZ logbook,
                as fresh as QRZ's own logbook page: every few minutes Lynx-Tx asks QRZ only for the QSOs
                logged since it last looked, and changes the page only when there is something new. The API
                key is under Logbook, Settings on QRZ.com (the repeater's logbook, not your own). It is kept
                on the ROCK in config/qrz_logbook_key, readable by this user only, is hidden here unless you
                press the eye, and is sent nowhere but QRZ.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F4E1; TropoSpot (new contacts on the map)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-5">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="ts-on" onchange="saveTropoSpot()">
                <label class="form-check-label" style="color:#e8eef9" for="ts-on">Send new contacts to TropoSpot</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-3">
                  <label class="small text-muted">Repeater callsign</label>
                  <input type="text" id="ts-call" maxlength="12" placeholder="GB3OO" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Input (MHz)</label>
                  <input type="text" id="ts-mhz" maxlength="60" placeholder="437" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-2">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="2" max="60" id="ts-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">TropoSpot API key</label>
                  <div class="input-group input-group-sm">
                    <input type="password" id="ts-key" autocomplete="new-password" style="color:#fff"
                           class="form-control form-control-sm bg-dark border-secondary">
                    <button class="btn btn-outline-secondary" type="button" title="Show or hide the key"
                            onclick="const k = document.getElementById('ts-key'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
                  </div>
                </div>
              </div>
              <details class="mb-2" id="ts-old">
                <summary class="small text-muted">No API key: use the account's password</summary>
                <div class="row g-2 mt-1">
                  <div class="col-3">
                    <label class="small text-muted">Report as</label>
                    <select id="ts-kind" class="form-select form-select-sm bg-dark text-light border-secondary">
                      <option>Reception</option><option>QSO</option>
                    </select>
                  </div>
                  <div class="col-5">
                    <label class="small text-muted">TropoSpot password</label>
                    <div class="input-group input-group-sm">
                      <input type="password" id="ts-pw" autocomplete="new-password" style="color:#fff"
                             class="form-control form-control-sm bg-dark border-secondary">
                      <button class="btn btn-outline-secondary" type="button" title="Show or hide the password"
                              onclick="const k = document.getElementById('ts-pw'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
                    </div>
                  </div>
                  <div class="col-4 d-flex align-items-end">
                    <button class="btn btn-outline-danger btn-sm" onclick="forgetTropoSpot('password')">Forget password</button>
                  </div>
                </div>
              </details>
              <button class="btn btn-outline-light btn-sm" id="ts-save" onclick="saveTropoSpot()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="tropoSpotNow()">Send now</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="tropoSpotTry('preview')"
                      title="Shows what the next look would send. Sends nothing.">Preview</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="tropoSpotTry('resend')"
                      title="Sends the last contact once more, to see TropoSpot refuse the duplicate">Send last again</button>
              <button class="btn btn-outline-danger btn-sm ms-1" onclick="forgetTropoSpot('key')">Forget key</button>
              <div class="small mt-2" id="ts-status"></div>
              <pre class="small mt-2 mb-0" id="ts-try" style="display:none;white-space:pre-wrap;color:#e8eef9"></pre>
            </div>
            <div class="col-md-7">
              <div class="text-muted small">Every 15 minutes (or as set), each new contact in this repeater's QRZ logbook
                (the last 24 hours, once each) goes on <a href="https://tropospot.m0cke.co.uk" target="_blank"
                rel="noopener">TropoSpot</a>, M0CKE's map of VHF, UHF, microwave and ATV activity, as heard by
                this repeater: its input frequency (not the output), the station's locator and the time in the
                log. With more than one input, put commas between them; the one in the contact's band is used.
                A contact with no locator, or logged on a band with no input here, is held back and named below
                the buttons, and goes once the log is put right. The repeater's own entries and test calls are
                left out. It uses the QRZ logbook key from the LynxFax logbook card; with that card off, the
                logbook is still read but page 200 is not changed. It runs beside the transmitter, never in its
                way: with no internet a look just fails and the next one sends what was missed. The API key
                comes from M0CKE. It is kept on the ROCK in config/tropospot_key, readable by this user only,
                hidden here unless you press the eye, and sent nowhere but TropoSpot (over HTTPS).</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x26C5; LynxFax weather (Met Office forecasts)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="wx-on" onchange="saveWeather()">
                <label class="form-check-label" style="color:#e8eef9" for="wx-on">Keep the weather pages up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-3">
                  <label class="small text-muted">First page</label>
                  <input type="text" id="wx-first" maxlength="3" placeholder="800" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Area</label>
                  <input type="text" id="wx-area" maxlength="24" placeholder="East Kent" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Locator</label>
                  <input type="text" id="wx-locator" maxlength="10" placeholder="JO01HC" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="30" max="720" id="wx-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Towns, one a line: a name (found for you, nearest the locator), or name, latitude, longitude; each gets its own page, in this order.
                None: one page for the locator. Examples:
                <a href="#" style="color:#facc15" onclick="return weatherExample('east')">East Kent</a>,
                <a href="#" style="color:#facc15" onclick="return weatherExample('mid')">Mid Kent</a></label>
              <textarea id="wx-towns" rows="8" placeholder="Dover 51.126 1.313"
                        class="form-control form-control-sm bg-dark text-light border-secondary mb-2"
                        style="font-family:monospace;color:#fff"></textarea>
              <label class="small text-muted">Met Office DataHub API key</label>
              <div class="input-group input-group-sm mb-2">
                <input type="password" id="wx-key" autocomplete="off" style="color:#fff"
                       class="form-control form-control-sm bg-dark border-secondary">
                <button class="btn btn-outline-secondary" type="button" title="Show or hide the key"
                        onclick="const k = document.getElementById('wx-key'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
              </div>
              <button class="btn btn-outline-light btn-sm" id="wx-save" onclick="saveWeather()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="weatherNow()">Look now</button>
              <button class="btn btn-outline-danger btn-sm ms-1" onclick="forgetWeatherKey()">Forget key</button>
              <div class="small mt-2" id="wx-status"></div>
            </div>
            <div class="col-md-6">
              <div class="text-muted small">The first page shows the area, today and tomorrow, one town a line,
                with each town's page number; each town then has its own page (801, 802...): the next 24
                hours three-hourly, then the next few days. Forecasts from the Met Office's Weather DataHub
                (a free Site-specific Global Spot plan at datahub.metoffice.gov.uk), credited on every page.
                Each look costs two calls a town: eight towns every four hours (recommended) is 96 a day, inside the free
                plan's 360, and Lynx-Tx stops short of the limit by itself. Use a key of its own, not one
                Home Assistant uses, so neither runs the other out. The key is kept on the ROCK in
                config/metoffice_key, readable by this user only, is hidden here unless you press the eye,
                and is sent nowhere but the Met Office. With the website card writing the index, page 100
                lists the weather too.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x26A1; LynxFax power cuts (from your electricity network operator)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="pc-on" onchange="savePowerCuts()">
                <label class="form-check-label" style="color:#e8eef9" for="pc-on">Keep the power cuts page up to date</label>
              </div>
              <label class="small text-muted">Network operator</label>
              <select id="pc-operator" class="form-select form-select-sm bg-dark text-light border-secondary mb-2"
                      style="color:#fff" onchange="pcTyped = true; powerCutsOperator()">
                <option value="ukpn">UK Power Networks (London, South East, East of England)</option>
                <option value="nged">National Grid Electricity Distribution (Midlands, South West, Wales)</option>
                <option value="ssen">SSEN Distribution (north Scotland, central southern England)</option>
                <option value="npg">Northern Powergrid (North East, Yorkshire)</option>
                <option value="spen">SP Energy Networks (central and southern Scotland, Merseyside, North Wales)</option>
                <option value="enwl">Electricity North West (North West England; set a centre, no postcodes)</option>
              </select>
              <div class="row g-2 mb-2">
                <div class="col-2">
                  <label class="small text-muted">Page</label>
                  <input type="text" id="pc-page" maxlength="3" placeholder="820" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Area</label>
                  <input type="text" id="pc-area" maxlength="24" placeholder="East Kent" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Centre (optional)</label>
                  <input type="text" id="pc-centre" maxlength="24" placeholder="51.180 1.150" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-2">
                  <label class="small text-muted">Radius km</label>
                  <input type="number" min="2" max="100" id="pc-radius" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-2">
                  <label class="small text-muted">Every (min)</label>
                  <input type="number" min="5" max="120" id="pc-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Postcode areas and districts: an area (CT) takes all its districts; a run (TN23-TN30) or one district (ME13) also works</label>
              <input type="text" id="pc-postcodes" maxlength="200" placeholder="CT TN23-TN30" style="color:#fff"
                     class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase mb-1">
              <label class="small text-muted mb-2">Centre and radius catch cuts UKPN have no postcode for yet: a latitude and longitude, or a locator. Examples:
                <a href="#" style="color:#facc15" onclick="return powerCutsExample('east')">East Kent</a>,
                <a href="#" style="color:#facc15" onclick="return powerCutsExample('mid')">Mid Kent</a></label>
              <label class="small text-muted d-block" id="pc-key-label">UKPN open data API key</label>
              <div class="input-group input-group-sm mb-2">
                <input type="password" id="pc-key" autocomplete="off" style="color:#fff"
                       class="form-control form-control-sm bg-dark border-secondary">
                <button class="btn btn-outline-secondary" type="button" title="Show or hide the key"
                        onclick="const k = document.getElementById('pc-key'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
              </div>
              <button class="btn btn-outline-light btn-sm" id="pc-save" onclick="savePowerCuts()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="powerCutsNow()">Look now</button>
              <button class="btn btn-outline-danger btn-sm ms-1" onclick="forgetPowerCutsKey()">Forget key</button>
              <div class="small mt-2" id="pc-status"></div>
            </div>
            <div class="col-md-6">
              <div class="text-muted small">One page of the power cuts now in the area: postcode district
                and place, customers off, since when, and when supply is expected back; planned work in the
                next two days follows on a subpage. From your network operator's open data: UK Power Networks
                (National Energy Outage, CC BY 4.0), National Grid Electricity Distribution (Live Power
                Cuts), SSEN (PowerTrack, no key needed), Northern Powergrid, SP Energy Networks or
                Electricity North West (no postcodes: set a centre and radius), credited on the page,
                refreshed every 15 minutes. Each operator's key is kept
                separately. Not every cut is
                there: operators leave out faults of five customers or fewer, so the page says so and gives 105,
                the national power cut number. If the data cannot be fetched for an hour, the page says
                the information is not available rather than showing old cuts as current. Places are named
                from postcodes.io; the repeater site is never named. The page puts itself on the index.
                Each operator's key is kept on the ROCK in its own file under config/ (ukpn_key, nged_key, npg_key, spen_key, enwl_key), readable by this user only.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F6A7; LynxFax road closures (National Highways, England)</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-6">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="rd-on" onchange="saveRoads()">
                <label class="form-check-label" style="color:#e8eef9" for="rd-on">Keep the road closures page up to date</label>
              </div>
              <div class="row g-2 mb-2">
                <div class="col-2">
                  <label class="small text-muted">Page</label>
                  <input type="text" id="rd-page" maxlength="3" placeholder="830" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Area</label>
                  <input type="text" id="rd-area" maxlength="24" placeholder="Kent" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-4">
                  <label class="small text-muted">Centre</label>
                  <input type="text" id="rd-centre" maxlength="24" placeholder="51.180 1.150" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Radius km</label>
                  <input type="number" min="5" max="200" id="rd-radius" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
              </div>
              <label class="small text-muted">Only these roads (optional; blank: every National Highways road within the radius)</label>
              <input type="text" id="rd-roads" maxlength="200" placeholder="M20 M2 M25 A282 A2 A20 A299 A249" style="color:#fff"
                     class="form-control form-control-sm bg-dark text-light border-secondary text-uppercase mb-2">
              <div class="row g-2 mb-2">
                <div class="col-3">
                  <label class="small text-muted">Page every (min)</label>
                  <input type="number" min="5" max="120" id="rd-every" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted">Download every (min)</label>
                  <input type="number" min="30" max="1440" id="rd-fetch" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3">
                  <label class="small text-muted" title="Every LynxFax download, not only this one">All downloads kB/s</label>
                  <input type="number" min="50" max="10000" id="rd-rate" style="color:#fff"
                         class="form-control form-control-sm bg-dark text-light border-secondary">
                </div>
                <div class="col-3 d-flex align-items-end">
                  <div class="form-check mb-1">
                    <input class="form-check-input" type="checkbox" id="rd-closures">
                    <label class="form-check-label small" style="color:#e8eef9" for="rd-closures">Full closures only</label>
                  </div>
                </div>
              </div>
              <label class="small text-muted d-block">National Highways subscription key (Road and Lane Closures v2.0)</label>
              <div class="input-group input-group-sm mb-2">
                <input type="password" id="rd-key" autocomplete="off" style="color:#fff"
                       class="form-control form-control-sm bg-dark border-secondary">
                <button class="btn btn-outline-secondary" type="button" title="Show or hide the key"
                        onclick="const k = document.getElementById('rd-key'); k.type = k.type === 'password' ? 'text' : 'password'">&#x1F441;</button>
              </div>
              <button class="btn btn-outline-light btn-sm" id="rd-save" onclick="saveRoads()">Save</button>
              <button class="btn btn-outline-secondary btn-sm ms-1" onclick="roadsNow()">Look now</button>
              <button class="btn btn-outline-danger btn-sm ms-1" onclick="forgetRoadsKey()">Forget key</button>
              <div class="small mt-2" id="rd-status"></div>
            </div>
            <div class="col-md-6">
              <div class="text-muted small">One page of the closures on National Highways roads in the area
                now and in the next 24 hours: full closures of carriageways, slip and link roads and tunnels
                first (CLOSED, in red), then lane closures. Each gives the road, direction and when, then
                National Highways' own description. At the top, closures set on the motorway signs now
                (an accident, a breakdown, debris: "Now, unplanned"), checked every quarter of an hour, a
                few kB each time. England only: the M25 and Dartford Crossing and both Severn
                bridges are there; local roads, Scotland and the rest of Wales are not. Planned works, and
                unplanned closures where the gantry signs are set. The feed is the whole of England in one
                go, about 18 MB, and cannot be asked for one area, so it is downloaded every four hours (about
                108 MB a day), read at the lowest priority. Every LynxFax download (this one, weather, power
                cuts, logbook, website and wiki pages) comes in no faster than All downloads kB/s (250 kB/s,
                2 Mb/s: about 75 seconds for this feed), so a refresh never arrives as a burst that upsets
                the streams coming in to the repeater. and the page rebuilt every quarter of an hour from
                the area kept. If a download fails it is tried again after half an hour; the last good page
                stands for ten hours, then says the information is not available.
                The key is free from developer.data.nationalhighways.co.uk (subscribe to Road and Lane
                Closures v2.0); it is kept on the ROCK in config/nh_key, readable by this user only. The page
                carries "Powered by National Highways' Transport Data Feeds", as their licence asks, and
                puts itself on the index.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  </div>

  <div class="tx-view">
  <div class="row g-3 mt-1">
    <div class="col-12">
      <div class="card">
        <div class="card-header">&#x1F552; EPG and time</div>
        <div class="card-body">
          <div class="row g-3">
            <div class="col-md-4">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="e-time" onchange="saveEpg()">
                <label class="form-check-label" style="color:#e8eef9" for="e-time">Send the time (TDT and TOT)</label>
              </div>
              <label class="small text-muted">Time zone</label>
              <input type="text" list="e-zones" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="e-tz" maxlength="40" onchange="saveEpg()">
              <datalist id="e-zones"></datalist>
              <label class="small text-muted mt-2">Country</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary"
                      id="e-country" onchange="saveEpg()">
                <option value="">Automatic (from the time zone)</option>
                <option value="GBR">United Kingdom (GBR)</option>
                <option value="IRL">Ireland (IRL)</option>
                <option value="FRA">France (FRA)</option>
                <option value="BEL">Belgium (BEL)</option>
                <option value="NLD">Netherlands (NLD)</option>
                <option value="DEU">Germany (DEU)</option>
                <option value="ESP">Spain (ESP)</option>
                <option value="ITA">Italy (ITA)</option>
                <option value="USA">United States (USA)</option>
                <option value="AUS">Australia (AUS)</option>
                <option value="NZL">New Zealand (NZL)</option>
              </select>
              <div class="text-muted small mt-1">Sent with the local time so receivers know which
                country's clock it is. The three letters are the ISO country code, as printed on a
                passport (GBR for the UK); not the telephone code. Leave on Automatic unless the
                time zone and the country differ.</div>
              <div class="text-muted small mt-1">Receivers set their clocks from the time: UTC every
                5 s, and every 10 s the local offset and when it next changes (BST in the UK), so
                they switch by themselves. The ROCK's clock is the source; chrony keeps it true.
                Changing these restarts the transmission (a few seconds off air).</div>
              <div class="small mt-2" style="color:#f87171" id="e-error"></div>
            </div>
            <div class="col-md-4">
              <label class="small text-muted">What receivers are told</label>
              <div class="small text-light" id="e-clock">&mdash;</div>
            </div>
            <div class="col-md-4">
              <div class="form-check form-switch mb-2">
                <input class="form-check-input" type="checkbox" id="e-guide" onchange="saveEpg()">
                <label class="form-check-label" style="color:#e8eef9" for="e-guide">Programme guide (EIT)</label>
              </div>
              <label class="small text-muted">Guide from</label>
              <select class="form-select form-select-sm bg-dark text-light border-secondary mb-1"
                      id="e-source" onchange="saveEpg()">
                <option value="companion">Bitfocus Companion ("EPG:" triggers)</option>
                <option value="deck">Lynx Deck (its Schedule page)</option>
              </select>
              <div class="input-group input-group-sm">
                <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                       id="e-companion" maxlength="80" placeholder="192.168.40.103:8000" onchange="saveEpg()">
                <button class="btn btn-outline-secondary" type="button" onclick="refreshEpg()">Refresh</button>
              </div>
              <div class="text-muted small mt-1">Now, next and 8 days ahead, from one source. From
                Companion: the triggers whose names start with "EPG:" (for example "EPG: Morse Course",
                "EPG: Film Night (2h)"; an hour unless the name says otherwise), at Companion's
                address (e.g. 192.168.40.103:8000). From a Lynx Deck: the entries ticked "In the
                guide" on its Schedule page, at the Deck's address (e.g. 192.168.40.117:8080).
                Asked again every 30 minutes (a Lynx Deck every 5); if the source does not answer, the last guide stays
                on air. Needs the time switched on.</div>
              <div class="small mt-2" id="e-guide-status">&mdash;</div>
              <div class="small mt-2" id="e-preview" style="max-height:14rem;overflow-y:auto"></div>
            </div>
          </div>
          <hr class="border-secondary">
          <div class="row g-3">
            <div class="col-md-4">
              <div class="fw-semibold mb-1" style="color:#e8eef9">On air now</div>
              <div class="row g-2">
                <div class="col-6">
                  <label class="small text-muted" for="oa-call">Callsign</label>
                  <input type="text" list="oa-calls" class="form-control form-control-sm bg-dark text-light border-secondary"
                         id="oa-call" maxlength="40" placeholder="e.g. G8YTZ" style="text-transform:uppercase"
                         oninput="onAirFill()" onkeydown="if(event.key==='Enter')setOnAir()">
                </div>
                <div class="col-6">
                  <label class="small text-muted" for="oa-name">First name (optional)</label>
                  <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                         id="oa-name" maxlength="24" placeholder="e.g. Justin" onkeydown="if(event.key==='Enter')setOnAir()">
                </div>
              </div>
              <div class="mt-2">
                <button class="btn btn-sm btn-success" type="button" onclick="setOnAir()">Put on air</button>
                <button class="btn btn-sm btn-outline-secondary" type="button" onclick="clearOnAir()">Clear</button>
              </div>
              <datalist id="oa-calls"></datalist>
              <div class="small mt-2" style="color:#f87171" id="oa-error"></div>
            </div>
            <div class="col-md-4">
              <label class="small text-muted">In the guide</label>
              <div class="small text-light" id="oa-status">&mdash;</div>
            </div>
            <div class="col-md-4">
              <label class="small text-muted">From the receiver (its web address)</label>
              <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                     id="oa-rx" maxlength="120" placeholder="192.168.40.120:8080" onchange="saveOnAirRx()">
              <div class="small mt-1" id="oa-rx-status">&mdash;</div>
              <div class="text-muted small mt-1">For a receiver whose pictures come in by an ATEM or
                the like: the Lynx DATV Receiver's address (its /api/snmp is read every 2 s), or any
                web address giving JSON with "callsign" and "operator". Its station, with the
                first name it has from QRZ, goes on the guide as it locks, and comes off 30 s after
                it is lost; a new station from the receiver replaces one typed in. Empty: not
                read.</div>
              <div class="text-muted small mt-2">Each station on the repeater becomes a programme of its own in
                programme 1's guide ("G8YTZ Justin", marked running), as live sport runs into extra
                time: it is extended a few minutes at a time while the station is on, Next moves
                later to follow it, and receivers see a new programme start with each callsign. It shows while the
                station is on air and for 30 s after (a callsign typed in: until Clear, or 30 s after
                the Tx goes off air); the next callsign to arrive replaces it at once. A name typed
                once is remembered for that callsign. From a Companion button: POST to /api/on-air
                with {"callsign": "G8YTZ"}, or {"callsign": ""} to clear. Needs the programme
                guide on.</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
  </div>
</div>

<script>
let cfg = null;

// ---- Network card --------------------------------------------------------
let NET = null;
function netShow() {
  const fixed = document.getElementById('n-method').value === 'manual';
  document.querySelectorAll('.n-fixed').forEach(e => e.style.display = fixed ? '' : 'none');
}
async function netLoad() {
  const r = await fetch('/api/network'); NET = await r.json();
  if (!NET.device) { setText('n-now', 'No LAN connection found.'); return; }
  const n = NET.now;
  setText('n-now', `Now: ${n.address || 'no address'} on ${NET.device}, gateway ${n.gateway}, `
    + `DNS ${n.dns || '\u2014'} (${NET.method === 'manual' ? 'fixed' : 'DHCP'})`
    + (NET.helper ? '' : '. To change it here, run the installer again first.'));
  document.getElementById('n-method').value = NET.method === 'manual' ? 'manual' : 'auto';
  if (NET.method === 'manual') {
    document.getElementById('n-addr').value = NET.address;
    document.getElementById('n-gw').value = NET.gateway;
    document.getElementById('n-dns').value = NET.dns;
  }
  netShow();
}
function netUseNow() {
  if (!NET || !NET.now) return;
  document.getElementById('n-addr').value = NET.now.address;
  document.getElementById('n-gw').value = NET.now.gateway;
  document.getElementById('n-dns').value = NET.now.dns || NET.now.gateway;
}
async function syslogLoad() {
  try {
    const r = await fetch('/api/syslog'); const d = await r.json();
    document.getElementById('sl-server').value = d.server || '';
    document.getElementById('sl-msg').textContent = d.server ? 'Sending to ' + d.server : 'Off';
  } catch (e) {}
}

async function syslogApply() {
  const server = document.getElementById('sl-server').value.trim();
  const m = document.getElementById('sl-msg');
  const r = await fetch('/api/syslog', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                        body: JSON.stringify({server})});
  const d = await r.json();
  if (!r.ok) { m.style.color = '#f87171'; m.textContent = d.detail || 'Not saved'; return; }
  m.style.color = '#4ade80';
  m.textContent = d.server ? 'Sending to ' + d.server + ': look for a "logging to" line there' : 'Off';
}
syslogLoad();

async function netApply() {
  const body = {method: document.getElementById('n-method').value,
                address: document.getElementById('n-addr').value.trim(),
                gateway: document.getElementById('n-gw').value.trim(),
                dns: document.getElementById('n-dns').value.trim()};
  const to = body.method === 'manual' ? body.address.split('/')[0] : 'whatever the router gives it';
  if (!confirm(`Change the ROCK's address to ${to}? The page may need reloading at the new address.`)) return;
  setText('n-error', '');
  const r = await fetch('/api/network', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { setText('n-error', j.detail || ('error ' + r.status)); return; }
  setText('n-error', 'Applied. Checking the gateway answers (30 s)...');
  setTimeout(() => { netLoad(); setText('n-error', ''); }, 8000);
}
netLoad();

// ---- Programme 2 card ------------------------------------------------------
async function carLoad() {
  const r = await fetch('/api/carousel'); const j = await r.json();
  const c = j.carousel || {};
  document.getElementById('p2-on').checked = !!c.enabled;
  const nm = document.getElementById('p2-name');
  nm.value = c.name || ''; nm.placeholder = j.default_name;
  document.getElementById('p2-sid').value = c.service_id;
  document.getElementById('p2-lcn').value = c.lcn;
  document.getElementById('p2-secs').value = c.seconds;
  document.getElementById('p2-res').value = c.reserve_kbps ?? 300;
  document.getElementById('p2-key').value = c.keyframe_s ?? 10;
  document.getElementById('p2-qp').value = c.qp ?? 34;
  const n = j.stills.length;
  let st = n ? `${n} still${n > 1 ? 's' : ''}: ${j.stills.slice(0, 6).join(', ')}${n > 6 ? ' ...' : ''}`
             : 'No stills in the media library yet: colour bars until there are.';
  if (c.enabled) st += j.running ? ' · On air.' : ' · Goes out at the next TX On.';
  setText('p2-status', st);
}
async function carSave() {
  setText('p2-error', '');
  const body = {enabled: document.getElementById('p2-on').checked,
                name: document.getElementById('p2-name').value,
                service_id: parseInt(document.getElementById('p2-sid').value, 10),
                lcn: parseInt(document.getElementById('p2-lcn').value || '0', 10),
                seconds: parseFloat(document.getElementById('p2-secs').value),
                reserve_kbps: parseInt(document.getElementById('p2-res').value || '0', 10),
                keyframe_s: parseFloat(document.getElementById('p2-key').value || '10'),
                qp: parseInt(document.getElementById('p2-qp').value || '34', 10)};
  const r = await fetch('/api/carousel', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) setText('p2-error', j.detail || ('error ' + r.status));
  carLoad();
}
carLoad();


function esc(t) {
  return String(t).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
}

let chatTyping = false;
async function chatPoll() {
  let j;
  try { j = await (await fetch('/api/chat')).json(); } catch (e) { return; }
  const on = document.getElementById('c-on'), room = document.getElementById('c-room');
  if (document.activeElement !== room && !chatTyping) {
    on.checked = !!j.on;
    room.value = j.room || '';
    room.placeholder = j.default_room || 'gb3oo';
  }
  const st = document.getElementById('c-status');
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (!j.live) st.innerHTML = '<span style="color:#e8a33d">On; starts with the mixer</span>';
  else if (j.error) st.innerHTML = '<span style="color:#f87171">' + esc(j.error) + '</span>';
  else st.innerHTML = '<span style="color:#4ade80">Following ' + esc(j.following || '?') + '</span>';
  const rec = document.getElementById('c-recent');
  rec.innerHTML = (j.recent || []).length ? j.recent.map(m =>
    '<div class="d-flex justify-content-between align-items-start border-bottom border-secondary py-1">' +
    '<div><span class="text-muted">' + esc(m.time) + '</span> <b style="color:#d6e8ff">' + esc(m.name) +
    '</b> <span class="text-light">' + esc(m.text) + '</span></div>' +
    '<button class="btn btn-outline-danger btn-sm py-0 ms-2" data-n="' + esc(m.name) +
    '" onclick="hideChat(this.dataset.n, true)">Hide</button></div>').join('')
    : '<span class="text-light">Nothing heard yet.</span>';
  const hid = document.getElementById('c-hidden');
  hid.innerHTML = (j.hidden || []).length ? j.hidden.map(h =>
    '<div class="d-flex justify-content-between align-items-center py-1"><span style="color:#d6e8ff"><b>' + esc(h.name) + '</b>' +
    (h.held ? ' <span class="text-muted">(' + h.held + (h.held === 1 ? ' message' : ' messages') + ' held back)</span>' : '') + '</span>' +
    '<button class="btn btn-outline-secondary btn-sm py-0 ms-2" data-n="' + esc(h.name) +
    '" onclick="hideChat(this.dataset.n, false)">Show</button></div>').join('')
    : '<span class="text-light">None.</span>';
}

async function saveChat() {
  await api('POST', '/api/chat', {on: document.getElementById('c-on').checked,
                                  room: document.getElementById('c-room').value.trim()});
  setTimeout(chatPoll, 800);
}

async function hideChat(name, hide) {
  await api('POST', '/api/chat/hide', {name, hide});
  setTimeout(chatPoll, 300);
}

chatPoll();
setInterval(chatPoll, 4000);

// A field typed in is never overwritten by the poll until it is saved: a
// port changed and then left (no Enter) came back as the old one before
// Save was pressed (G8YTZ, 18 Dec 2026). The stream fields now also save
// when left.
const edited = new Set();
document.addEventListener('input', e => { if (e.target && e.target.id) edited.add(e.target.id); });
let streamTyping = false, streamSaved = 0;
async function streamPoll() {
  let j;
  try { j = await (await fetch('/api/stream')).json(); } catch (e) { return; }
  const url = document.getElementById('so-url'), key = document.getElementById('so-key');
  // Never overwrite a control while it is being used (an open menu included).
  const busy = ['so-url', 'so-key', 'so-video', 'so-height', 'so-kbps', 'so-on', 'so-always']
    .some(id => document.activeElement === document.getElementById(id) || edited.has(id));
  if (!busy && Date.now() - streamSaved > 4000) {
    document.getElementById('so-on').checked = !!j.on;
    document.getElementById('so-always').checked = !!j.always;
    document.getElementById('so-video').value = j.video || 'h265';
    document.getElementById('so-height').value = String(j.height || 1080);
    document.getElementById('so-kbps').value = j.kbps || 4000;
    url.value = j.url || '';
    key.placeholder = j.has_key ? 'Saved (type to replace)' : 'From your BATC account';
  }
  document.getElementById('so-ff').textContent = j.ffmpeg;
  document.getElementById('so-keyst').innerHTML = j.has_key
    ? '<span style="color:#4ade80">&#x2714; Stream key saved</span>'
    : '<span style="color:#e8a33d">No stream key saved</span>';
  const st = document.getElementById('so-status');
  const mins = s => s < 120 ? s + ' s' : Math.round(s / 60) + ' min';
  if (j.state === 'off') st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.state === 'waiting') st.innerHTML = '<span style="color:#e8a33d">' + (j.always ? 'On; starting the feed&hellip;' : 'On; starts when the transmitter is on') + '</span>';
  else if (j.state === 'connecting') st.innerHTML = '<span style="color:#e8a33d">Connecting&hellip;</span>';
  else if (j.state === 'streaming') st.innerHTML = '<span style="color:#4ade80">Streaming ' + (j.video === 'h264' ? 'H.264 ' + j.height + 'p' : 'H.265 as transmitted') + ', ' + j.rate_kbps + ' kb/s, for ' + mins(j.for_s) + (j.tx_on ? '' : ' (transmitter off)') + '</span>';
  else st.innerHTML = '<span style="color:#f87171">' + esc(j.detail || j.state) + '</span>';
}

async function saveStream() {
  streamSaved = Date.now();
  ['so-url', 'so-key', 'so-video', 'so-height', 'so-kbps', 'so-on', 'so-always'].forEach(id => edited.delete(id));
  const key = document.getElementById('so-key');
  await api('POST', '/api/stream', {on: document.getElementById('so-on').checked,
                                    always: document.getElementById('so-always').checked,
                                    video: document.getElementById('so-video').value,
                                    height: parseInt(document.getElementById('so-height').value),
                                    kbps: parseInt(document.getElementById('so-kbps').value) || 4000,
                                    url: document.getElementById('so-url').value.trim(),
                                    key: key.value.trim()});
  key.value = '';
  streamPoll();
  setTimeout(streamPoll, 1500);
}

streamPoll();
setInterval(streamPoll, 3000);

let srtSaved = 0;
async function srtPoll() {
  let j;
  try { j = await (await fetch('/api/srt')).json(); } catch (e) { return; }
  const ids = ['srt-on', 'srt-always', 'srt-host', 'srt-port', 'srt-lat', 'srt-cap', 'srt-sid', 'srt-pw'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id) || edited.has(id));
  if (!busy && Date.now() - srtSaved > 4000) {
    document.getElementById('srt-on').checked = !!j.on;
    document.getElementById('srt-always').checked = !!j.always;
    document.getElementById('srt-host').value = j.host || '';
    document.getElementById('srt-port').value = j.port || 9000;
    document.getElementById('srt-lat').value = j.latency_ms || 500;
    document.getElementById('srt-cap').value = (j.cap_mbps ?? 12);
    document.getElementById('srt-sid').value = j.streamid || '';
  }
  document.getElementById('srt-pwst').innerHTML = j.has_passphrase
    ? '<span style="color:#4ade80">&#x2714; Passphrase saved</span>'
    : '<span class="text-muted">No passphrase (unencrypted)</span>';
  const st = document.getElementById('srt-status');
  const mins = s => s < 120 ? s + ' s' : Math.round(s / 60) + ' min';
  const via = j.tool ? ' (' + esc(j.tool) + ')' : '';
  if (j.state === 'off') st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.state === 'waiting') st.innerHTML = '<span style="color:#e8a33d">' + (j.always ? 'On; starting the feed&hellip;' : 'On; starts when the transmitter is on') + '</span>';
  else if (j.state === 'connecting') st.innerHTML = '<span style="color:#e8a33d">Connecting&hellip;</span>';
  else if (j.state === 'streaming') st.innerHTML = '<span style="color:#4ade80">Sending to ' + esc(j.host) + ':' + j.port +
    (j.rate_kbps ? ', ' + j.rate_kbps + ' kb/s' : '') + ', for ' + mins(j.for_s) + (j.tx_on ? '' : ' (transmitter off)') + via + '</span>';
  else st.innerHTML = '<span style="color:#f87171">' + esc(j.detail || j.state) + '</span>';
}

async function saveSrt(clearPw) {
  srtSaved = Date.now();
  ['srt-on', 'srt-always', 'srt-host', 'srt-port', 'srt-lat', 'srt-cap', 'srt-sid', 'srt-pw'].forEach(id => edited.delete(id));
  const pw = document.getElementById('srt-pw');
  await api('POST', '/api/srt', {on: document.getElementById('srt-on').checked,
                                 always: document.getElementById('srt-always').checked,
                                 host: document.getElementById('srt-host').value.trim(),
                                 port: parseInt(document.getElementById('srt-port').value) || 9000,
                                 latency_ms: parseInt(document.getElementById('srt-lat').value) || 500,
                                 cap_mbps: Math.max(0, parseInt(document.getElementById('srt-cap').value) || 0),
                                 streamid: document.getElementById('srt-sid').value.trim(),
                                 passphrase: pw.value.trim(), clear_passphrase: !!clearPw});
  pw.value = '';
  srtPoll();
  setTimeout(srtPoll, 1500);
}

srtPoll();
setInterval(srtPoll, 3000);

let rxSaved = 0, rxTyped = false;
async function rxPoll() {
  let j;
  try { j = await (await fetch('/api/rx2m')).json(); } catch (e) { return; }
  const ids = ['rx-on', 'rx-device', 'rx-channel', 'rx-band', 'rx-gain', 'rx-gate'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !rxTyped && Date.now() - rxSaved > 4000) {
    document.getElementById('rx-on').checked = !!j.on;
    document.getElementById('rx-device').value = j.device || 'auto';
    document.getElementById('rx-channel').value = j.channel || 'stereo';
    document.getElementById('rx-band').value = j.band || 'speech';
    document.getElementById('rx-gain').value = j.gain_db || 0;
    document.getElementById('rx-gate').value = (j.gate_db === undefined) ? -50 : j.gate_db;
  }
  const st = document.getElementById('rx-status');
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.why_not) st.innerHTML = '<span style="color:#f87171">' + esc(j.why_not) + '</span>';
  else if (j.on_air) st.innerHTML = '<span style="color:#4ade80">On air</span>';
  else st.innerHTML = '<span style="color:#e8a33d">On; goes out with the transmitter</span>';
  let info = 'Input: ' + esc(j.device_used || 'none found');
  if (j.input) info += j.input.live
    ? ' &middot; <span style="color:#4ade80">sound arriving</span>'
    : ' &middot; <span style="color:#f87171">silence: ' + esc(j.input.why || 'no sound') + '</span>';
  const one = j.input && j.input.sides && j.input.sides.filter(x => x).length === 1;
  if (j.input && j.input.live && j.input.sides) info += '<br>' + j.input.sides.map((sd, n) => !sd ? '' :
    (one ? 'Input ' : n ? 'Right ' : 'Left ') + sd.peak.toFixed(0) + ' dBFS ' +
    (sd.open ? '<span style="color:#4ade80">open</span>' : '<span class="text-muted">gated</span>')).filter(x => x).join(' &middot; ');
  if (j.cards && j.cards.length) info += '<br><span class="text-muted">Sound cards: ' + j.cards.map(esc).join('; ') + '</span>';
  document.getElementById('rx-input').innerHTML = info;
}

async function saveRx() {
  rxSaved = Date.now();
  await api('POST', '/api/rx2m', {on: document.getElementById('rx-on').checked,
                                  device: document.getElementById('rx-device').value.trim() || 'auto',
                                  channel: document.getElementById('rx-channel').value,
                                  band: document.getElementById('rx-band').value,
                                  gain_db: parseFloat(document.getElementById('rx-gain').value) || 0,
                                  gate_db: (v => isNaN(v) ? -50 : v)(parseFloat(document.getElementById('rx-gate').value))});
  rxTyped = false;
  rxPoll();
}

['rx-device', 'rx-gain', 'rx-gate'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { rxTyped = true; }));
rxPoll();
setInterval(rxPoll, 5000);

let ttxSaved = 0, ttxTyped = false;
async function ttxPoll() {
  let j;
  try { j = await (await fetch('/api/teletext')).json(); } catch (e) { return; }
  const ids = ['ttx-on', 'ttx-kbps', 'ttx-pid', 'ttx-initial'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !ttxTyped && Date.now() - ttxSaved > 4000) {
    document.getElementById('ttx-on').checked = !!j.on;
    document.getElementById('ttx-kbps').value = j.kbps || 50;
    document.getElementById('ttx-pid').value = '0x' + (j.pid || 0x103).toString(16).toUpperCase();
    document.getElementById('ttx-initial').value = j.initial || '100';
  }
  document.getElementById('ttx-folder').textContent = j.folder || 'config/teletext';
  const st = document.getElementById('ttx-status');
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.why_not) st.innerHTML = '<span style="color:#f87171">' + esc(j.why_not) + '</span>';
  else if (j.on_air) st.innerHTML = '<span style="color:#4ade80">On air</span>';
  else st.innerHTML = '<span style="color:#e8a33d">On; goes out with the transmitter</span>';
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  const rows = (j.pages || []).map(p => p.error
    ? '<div><span style="color:#f87171">' + esc(p.file) + ': ' + esc(p.error) + '</span></div>'
    : '<div><span style="color:#facc15;font-family:monospace">' + esc(p.page) + '</span> <span style="color:#e8eef9">' + esc(p.title || '') + '</span>' +
      (p.subpages > 1 ? ' <span class="text-muted">(' + p.subpages + ' subpages)</span>' : '') +
      ' <span class="text-muted">' + ago(p.age_s) + '</span></div>');
  document.getElementById('ttx-pages').innerHTML = rows.length ? rows.join('') : '<span class="text-muted">No pages</span>';
}

async function saveTtx() {
  ttxSaved = Date.now();
  const pidText = document.getElementById('ttx-pid').value.trim();
  await api('POST', '/api/teletext', {on: document.getElementById('ttx-on').checked,
                                      kbps: parseInt(document.getElementById('ttx-kbps').value) || 50,
                                      pid: parseInt(pidText, pidText.toLowerCase().startsWith('0x') ? 16 : 10) || 0x103,
                                      initial: document.getElementById('ttx-initial').value.trim() || '100'});
  ttxTyped = false;
  ttxPoll();
}

// A change typed but not yet saved is kept: the poll had put the old first
// page back before Save was pressed (GB3OO, 10 Dec 2026).
['ttx-kbps', 'ttx-pid', 'ttx-initial'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { ttxTyped = true; }));
ttxPoll();
setInterval(ttxPoll, 5000);

let lbSaved = 0, lbTyped = false;
async function logbookPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-logbook')).json(); } catch (e) { return; }
  const ids = ['lb-on', 'lb-station', 'lb-every', 'lb-key'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && Date.now() - lbSaved > 4000 && !lbTyped) {
    document.getElementById('lb-on').checked = !!j.on;
    document.getElementById('lb-station').value = j.station || '';
    document.getElementById('lb-every').value = j.every_min || 5;
    document.getElementById('lb-key').value = j.key || '';
    document.getElementById('lb-key').placeholder = 'Not set';
  }
  const st = document.getElementById('lb-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveLogbook(extra) {
  lbSaved = Date.now();
  const key = document.getElementById('lb-key');
  const r = await withSaving('lb-save', () => api('POST', '/api/ttx-logbook', Object.assign({
    on: document.getElementById('lb-on').checked,
    station: document.getElementById('lb-station').value.trim(),
    every_min: parseInt(document.getElementById('lb-every').value) || 5,
    key: key.value.trim()}, extra || {})));
  if (r && r.success) lbTyped = false;     // a refusal keeps what was typed
  setTimeout(logbookPoll, 1500);
}

async function logbookNow() { await api('POST', '/api/ttx-logbook/now', {}); setTimeout(logbookPoll, 3000); }
async function forgetLogbookKey() {
  if (!confirm('Forget the QRZ logbook key on this ROCK?')) return;
  document.getElementById('lb-on').checked = false;
  saveLogbook({forget_key: true});
}

['lb-on', 'lb-station', 'lb-every', 'lb-key'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { lbTyped = true; }));
logbookPoll();
setInterval(logbookPoll, 10000);

let tsSaved = 0, tsTyped = false;
async function tropoSpotPoll() {
  let j;
  try { j = await (await fetch('/api/tropospot')).json(); } catch (e) { return; }
  const ids = ['ts-on', 'ts-call', 'ts-kind', 'ts-every', 'ts-pw', 'ts-key', 'ts-mhz'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && Date.now() - tsSaved > 4000 && !tsTyped) {
    document.getElementById('ts-on').checked = !!j.on;
    document.getElementById('ts-call').value = j.call || '';
    document.getElementById('ts-kind').value = j.kind || 'Reception';
    document.getElementById('ts-every').value = j.every_min || 15;
    document.getElementById('ts-mhz').value = j.input_mhz || '';
    document.getElementById('ts-key').value = j.key || '';
    document.getElementById('ts-key').placeholder = 'Not set';
    document.getElementById('ts-pw').value = j.password || '';
    document.getElementById('ts-pw').placeholder = 'Not set';
  }
  const st = document.getElementById('ts-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (!j.qrz_key_set) st.innerHTML = '<span style="color:#e8a33d">Needs the QRZ logbook key (LynxFax logbook card)</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveTropoSpot(extra) {
  tsSaved = Date.now();
  const r = await withSaving('ts-save', () => api('POST', '/api/tropospot', Object.assign({
    on: document.getElementById('ts-on').checked,
    call: document.getElementById('ts-call').value.trim(),
    kind: document.getElementById('ts-kind').value,
    every_min: parseInt(document.getElementById('ts-every').value) || 15,
    input_mhz: document.getElementById('ts-mhz').value.trim(),
    key: document.getElementById('ts-key').value.trim(),
    password: document.getElementById('ts-pw').value}, extra || {})));
  if (r && r.success) tsTyped = false;     // a refusal keeps what was typed
  setTimeout(tropoSpotPoll, 1500);
}

async function tropoSpotNow() { await api('POST', '/api/tropospot/now', {}); setTimeout(tropoSpotPoll, 5000); }
async function tropoSpotTry(what) {
  const box = document.getElementById('ts-try');
  box.style.display = 'block';
  box.textContent = what === 'preview' ? 'Reading the logbook...' : 'Sending the last contact again...';
  const r = await api('POST', '/api/tropospot/' + what, {});
  box.textContent = r && r.success ? r.text : 'That did not work';
}
async function forgetTropoSpot(what) {
  if (!confirm('Forget the TropoSpot ' + (what === 'key' ? 'API key' : 'password') + ' on this ROCK?')) return;
  document.getElementById('ts-on').checked = false;
  saveTropoSpot(what === 'key' ? {forget_key: true, key: ''} : {forget_password: true, password: ''});
}

['ts-on', 'ts-call', 'ts-kind', 'ts-every', 'ts-pw', 'ts-key', 'ts-mhz'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { tsTyped = true; }));
tropoSpotPoll();
setInterval(tropoSpotPoll, 10000);

let wxSaved = 0, wxTyped = false;
async function weatherPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-weather')).json(); } catch (e) { return; }
  const ids = ['wx-on', 'wx-first', 'wx-area', 'wx-locator', 'wx-every', 'wx-towns', 'wx-key'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !wxTyped && Date.now() - wxSaved > 4000) {
    document.getElementById('wx-on').checked = !!j.on;
    document.getElementById('wx-first').value = j.first || '800';
    document.getElementById('wx-area').value = j.area || '';
    document.getElementById('wx-locator').value = j.locator || '';
    document.getElementById('wx-every').value = j.every_min || 240;
    document.getElementById('wx-towns').value = j.towns || '';
    document.getElementById('wx-key').value = j.key || '';
    document.getElementById('wx-key').placeholder = 'Not set';
  }
  const st = document.getElementById('wx-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveWeather(extra) {
  wxSaved = Date.now();
  const r = await withSaving('wx-save', () => api('POST', '/api/ttx-weather', Object.assign({
    on: document.getElementById('wx-on').checked,
    first: document.getElementById('wx-first').value.trim() || '800',
    area: document.getElementById('wx-area').value.trim(),
    locator: document.getElementById('wx-locator').value.trim(),
    every_min: parseInt(document.getElementById('wx-every').value) || 240,
    towns: document.getElementById('wx-towns').value,
    key: document.getElementById('wx-key').value.trim()}, extra || {})));
  if (r && r.success) wxTyped = false;     // a refusal keeps what was typed
  setTimeout(weatherPoll, 1500);
}

async function weatherNow() { await api('POST', '/api/ttx-weather/now', {}); setTimeout(weatherPoll, 8000); }
async function forgetWeatherKey() {
  if (!confirm('Forget the Met Office key on this ROCK?')) return;
  document.getElementById('wx-on').checked = false;
  saveWeather({forget_key: true});
}

const WX_EXAMPLES = {
  east: ['East Kent', 'Folkestone 51.081 1.166', 'Dover 51.126 1.313', 'Deal 51.223 1.402',
         'Ramsgate 51.335 1.420', 'Margate 51.389 1.386', 'Canterbury 51.280 1.079',
         'Ashford 51.146 0.875', 'Maidstone 51.272 0.522'],
  mid: ['Mid Kent', 'Maidstone 51.272 0.522', 'Rochester 51.388 0.506', 'Gillingham 51.389 0.549',
        'Sittingbourne 51.340 0.733', 'Faversham 51.316 0.891', 'Ashford 51.146 0.875',
        'Tonbridge 51.195 0.275', 'Tunbridge Wells 51.132 0.263']};
function weatherExample(which) {
  const e = WX_EXAMPLES[which];
  document.getElementById('wx-area').value = e[0];
  document.getElementById('wx-towns').value = e.slice(1).join('\\n');
  wxTyped = true;
  return false;
}

['wx-on', 'wx-first', 'wx-area', 'wx-locator', 'wx-every', 'wx-towns', 'wx-key'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { wxTyped = true; }));
weatherPoll();
setInterval(weatherPoll, 10000);

let pcSaved = 0, pcTyped = false;
const PC_IDS = ['pc-on', 'pc-operator', 'pc-page', 'pc-area', 'pc-postcodes', 'pc-centre', 'pc-radius', 'pc-every', 'pc-key'];
async function powerCutsPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-powercuts')).json(); } catch (e) { return; }
  const busy = PC_IDS.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !pcTyped && Date.now() - pcSaved > 4000) {
    document.getElementById('pc-on').checked = !!j.on;
    document.getElementById('pc-operator').value = j.operator || 'ukpn';
    powerCutsOperator();
    document.getElementById('pc-page').value = j.page || '820';
    document.getElementById('pc-area').value = j.area || '';
    document.getElementById('pc-postcodes').value = j.postcodes || '';
    document.getElementById('pc-centre').value = j.centre || '';
    document.getElementById('pc-radius').value = j.radius_km || 30;
    document.getElementById('pc-every').value = j.every_min || 15;
    document.getElementById('pc-key').value = j.key || '';
    document.getElementById('pc-key').placeholder = 'Not set';
  }
  const st = document.getElementById('pc-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function savePowerCuts(extra) {
  pcSaved = Date.now();
  const r = await withSaving('pc-save', () => api('POST', '/api/ttx-powercuts', Object.assign({
    on: document.getElementById('pc-on').checked,
    operator: document.getElementById('pc-operator').value,
    page: document.getElementById('pc-page').value.trim() || '820',
    area: document.getElementById('pc-area').value.trim(),
    postcodes: document.getElementById('pc-postcodes').value.trim(),
    centre: document.getElementById('pc-centre').value.trim(),
    radius_km: parseFloat(document.getElementById('pc-radius').value) || 30,
    every_min: parseInt(document.getElementById('pc-every').value) || 15,
    key: document.getElementById('pc-key').value.trim()}, extra || {})));
  if (r && r.success) pcTyped = false;     // a refusal keeps what was typed
  setTimeout(powerCutsPoll, 1500);
}

function powerCutsOperator() {
  const op = document.getElementById('pc-operator').value;
  document.getElementById('pc-key-label').textContent = {
    nged: 'National Grid Connected Data API token (your profile, API Tokens)',
    ssen: 'No key needed: SSEN\u2019s PowerTrack data is open',
    npg: 'Northern Powergrid open data API key (Portal Settings, API keys; optional)',
    spen: 'SP Energy Networks open data API key (Portal Settings, API keys)',
    enwl: 'Electricity North West open data API key (Portal Settings, API keys)',
    ukpn: 'UKPN open data API key (Portal Settings, API keys)'}[op] || 'API key';
}

async function powerCutsNow() { await api('POST', '/api/ttx-powercuts/now', {}); setTimeout(powerCutsPoll, 8000); }
async function forgetPowerCutsKey() {
  if (!confirm('Forget the key for this operator on this ROCK?')) return;
  savePowerCuts({forget_key: true});
}

const PC_EXAMPLES = {east: ['East Kent', 'CT TN23-TN30', '51.180 1.150', 30],
                     mid: ['Mid Kent', 'ME TN9-TN12 TN15', '51.290 0.600', 25]};
function powerCutsExample(which) {
  const e = PC_EXAMPLES[which];
  document.getElementById('pc-area').value = e[0];
  document.getElementById('pc-postcodes').value = e[1];
  document.getElementById('pc-centre').value = e[2];
  document.getElementById('pc-radius').value = e[3];
  pcTyped = true;
  return false;
}

PC_IDS.forEach(id => document.getElementById(id).addEventListener('input', () => { pcTyped = true; }));
powerCutsPoll();
setInterval(powerCutsPoll, 10000);

let rdSaved = 0, rdTyped = false;
const RD_IDS = ['rd-on', 'rd-page', 'rd-area', 'rd-centre', 'rd-radius', 'rd-roads', 'rd-every', 'rd-fetch', 'rd-rate', 'rd-closures', 'rd-key'];
async function roadsPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-roads')).json(); } catch (e) { return; }
  const busy = RD_IDS.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !rdTyped && Date.now() - rdSaved > 4000) {
    document.getElementById('rd-on').checked = !!j.on;
    document.getElementById('rd-page').value = j.page || '830';
    document.getElementById('rd-area').value = j.area || '';
    document.getElementById('rd-centre').value = j.centre || '';
    document.getElementById('rd-radius').value = j.radius_km || 50;
    document.getElementById('rd-roads').value = j.roads || '';
    document.getElementById('rd-every').value = j.every_min || 15;
    document.getElementById('rd-fetch').value = j.fetch_min || 240;
    document.getElementById('rd-rate').value = j.rate_kbps || 250;
    document.getElementById('rd-closures').checked = !!j.closures_only;
    document.getElementById('rd-key').value = j.key || '';
    document.getElementById('rd-key').placeholder = 'Not set';
  }
  const st = document.getElementById('rd-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveRoads(extra) {
  rdSaved = Date.now();
  const r = await withSaving('rd-save', () => api('POST', '/api/ttx-roads', Object.assign({
    on: document.getElementById('rd-on').checked,
    page: document.getElementById('rd-page').value.trim() || '830',
    area: document.getElementById('rd-area').value.trim(),
    centre: document.getElementById('rd-centre').value.trim(),
    radius_km: parseFloat(document.getElementById('rd-radius').value) || 50,
    roads: document.getElementById('rd-roads').value.trim(),
    closures_only: document.getElementById('rd-closures').checked,
    every_min: parseInt(document.getElementById('rd-every').value) || 15,
    fetch_min: parseInt(document.getElementById('rd-fetch').value) || 240,
    rate_kbps: parseInt(document.getElementById('rd-rate').value) || 250,
    key: document.getElementById('rd-key').value.trim()}, extra || {})));
  if (r && r.success) rdTyped = false;     // a refusal keeps what was typed
  setTimeout(roadsPoll, 1500);
}

async function roadsNow() { await api('POST', '/api/ttx-roads/now', {}); setTimeout(roadsPoll, 30000); }
async function forgetRoadsKey() {
  if (!confirm('Forget the National Highways key on this ROCK?')) return;
  saveRoads({forget_key: true});
}

RD_IDS.forEach(id => document.getElementById(id).addEventListener('input', () => { rdTyped = true; }));
roadsPoll();
setInterval(roadsPoll, 10000);

let wsSaved = 0, wsTyped = false;
async function websitePoll() {
  let j;
  try { j = await (await fetch('/api/ttx-website')).json(); } catch (e) { return; }
  const ids = ['ws-on', 'ws-site', 'ws-every', 'ws-map', 'ws-index'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !wsTyped && Date.now() - wsSaved > 4000) {
    document.getElementById('ws-on').checked = !!j.on;
    document.getElementById('ws-site').value = j.site || '';
    document.getElementById('ws-every').value = j.every_min || 10;
    document.getElementById('ws-map').value = j.map || '';
    document.getElementById('ws-index').checked = j.index !== false;
  }
  const st = document.getElementById('ws-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveWebsite() {
  wsSaved = Date.now();
  const r = await withSaving('ws-save', () => api('POST', '/api/ttx-website', {
    on: document.getElementById('ws-on').checked,
    site: document.getElementById('ws-site').value.trim(),
    map: document.getElementById('ws-map').value,
    index: document.getElementById('ws-index').checked,
    every_min: parseInt(document.getElementById('ws-every').value) || 10}));
  if (r && r.success) wsTyped = false;     // a refusal keeps what was typed
  setTimeout(websitePoll, 1500);
}

async function websiteNow() { await api('POST', '/api/ttx-website/now', {}); setTimeout(websitePoll, 5000); }

async function websitePages() {
  const site = document.getElementById('ws-site').value.trim();
  const box = document.getElementById('ws-pages');
  if (!site) { box.innerHTML = '<span style="color:#f87171">Enter the website first</span>'; return; }
  box.innerHTML = '<span class="text-muted">Asking ' + esc(site) + '...</span>';
  const r = await fetch('/api/ttx-website/pages?site=' + encodeURIComponent(site));
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { box.innerHTML = '<span style="color:#f87171">' + esc(j.detail || ('error ' + r.status)) + '</span>'; return; }
  box.innerHTML = '<div class="text-muted mb-1">Public pages (id, title): click one to add it</div>' +
    j.map(p => '<div><a href="#" style="color:#facc15;font-family:monospace;text-decoration:none" ' +
      'data-id="' + p.id + '" data-title="' + esc(p.title) + '" onclick="return websiteAdd(this)">' +
      p.id + '</a> <span style="color:#e8eef9">' + esc(p.title) + '</span></div>').join('');
}

function websiteAdd(a) {
  const id = a.dataset.id, title = a.dataset.title;
  const m = document.getElementById('ws-map');
  const used = (m.value.match(/^\\s*([1-8][0-9A-Fa-f]{2})/gm) || []).map(x => parseInt(x, 16));
  let no = 0x400;
  while (used.includes(no) || [0x100, 0x200, 0x300].includes(no)) no += 0x100;
  if (no > 0x800) no = 0x110;
  m.value = (m.value.trim() ? m.value.trim() + '\\n' : '') + no.toString(16).toUpperCase() + ' ' + id + ' ' + title;
  wsTyped = true;
  return false;
}

['ws-on', 'ws-site', 'ws-every', 'ws-map', 'ws-index'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { wsTyped = true; }));
websitePoll();
setInterval(websitePoll, 10000);

let wkSaved = 0, wkTyped = false;
async function wikiPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-wiki')).json(); } catch (e) { return; }
  const ids = ['wk-on', 'wk-page', 'wk-every', 'wk-map'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !wkTyped && Date.now() - wkSaved > 4000) {
    document.getElementById('wk-on').checked = !!j.on;
    document.getElementById('wk-page').value = j.page || '';
    document.getElementById('wk-every').value = j.every_min || 60;
    document.getElementById('wk-map').value = j.map || '';
  }
  const st = document.getElementById('wk-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveWiki() {
  wkSaved = Date.now();
  const r = await withSaving('wk-save', () => api('POST', '/api/ttx-wiki', {
    on: document.getElementById('wk-on').checked,
    page: document.getElementById('wk-page').value.trim(),
    map: document.getElementById('wk-map').value,
    every_min: parseInt(document.getElementById('wk-every').value) || 60}));
  if (r && r.success) wkTyped = false;     // a refusal keeps what was typed
  setTimeout(wikiPoll, 1500);
}

async function wikiNow() { await api('POST', '/api/ttx-wiki/now', {}); setTimeout(wikiPoll, 5000); }

async function wikiSections() {
  const page = document.getElementById('wk-page').value.trim();
  const box = document.getElementById('wk-sections');
  if (!page) { box.innerHTML = '<span style="color:#f87171">Enter the wiki page first</span>'; return; }
  box.innerHTML = '<span class="text-muted">Asking the wiki...</span>';
  const r = await fetch('/api/ttx-wiki/sections?page=' + encodeURIComponent(page));
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { box.innerHTML = '<span style="color:#f87171">' + esc(j.detail || ('error ' + r.status)) + '</span>'; return; }
  box.innerHTML = '<div class="text-muted mb-1">Sections: click one to add it</div>' +
    j.map(x => '<div style="padding-left:' + (x.level * 14) + 'px"><a href="#" style="color:#facc15;text-decoration:none" ' +
      'data-heading="' + esc(x.heading) + '" onclick="return wikiAdd(this)">' + esc(x.heading) + '</a></div>').join('');
}

function wikiAdd(a) {
  const m = document.getElementById('wk-map');
  const used = (m.value.match(/^\\s*([1-8][0-9A-Fa-f]{2})/gm) || []).map(x => parseInt(x, 16));
  let no = used.length ? Math.max(...used) + 1 : 0x610;
  while ([0x100, 0x200, 0x300].includes(no) || (no & 0xFF) > 0x99) no = (no & 0xF00) + 0x100;
  m.value = (m.value.trim() ? m.value.trim() + '\\n' : '') + no.toString(16).toUpperCase() + ' ' + a.dataset.heading;
  wkTyped = true;
  return false;
}

['wk-on', 'wk-page', 'wk-every', 'wk-map'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { wkTyped = true; }));
wikiPoll();
setInterval(wikiPoll, 10000);

let micSaved = 0, micTyped = false;
async function micPoll() {
  let j;
  try { j = await (await fetch('/api/ttx-mic')).json(); } catch (e) { return; }
  const ids = ['mic-on', 'mic-page', 'mic-every', 'mic-units'];
  const busy = ids.some(id => document.activeElement === document.getElementById(id));
  if (!busy && !micTyped && Date.now() - micSaved > 4000) {
    document.getElementById('mic-on').checked = !!j.on;
    document.getElementById('mic-page').value = j.page || '642';
    document.getElementById('mic-every').value = j.every_min || 1;
    document.getElementById('mic-units').value = j.units || '';
  }
  const st = document.getElementById('mic-status');
  const ago = s => s < 120 ? s + ' s ago' : s < 7200 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
  if (!j.on) st.innerHTML = '<span class="text-muted">Off</span>';
  else if (j.ago_s === null) st.innerHTML = '<span style="color:#e8a33d">Waiting for the first look</span>';
  else st.innerHTML = '<span style="color:' + (j.ok ? '#4ade80' : '#f87171') + '">' + esc(j.message || '') +
    '</span> <span class="text-muted">' + ago(j.ago_s) + '</span>';
}

async function saveMic() {
  micSaved = Date.now();
  const r = await withSaving('mic-save', () => api('POST', '/api/ttx-mic', {
    on: document.getElementById('mic-on').checked,
    page: document.getElementById('mic-page').value.trim() || '642',
    units: document.getElementById('mic-units').value,
    every_min: parseInt(document.getElementById('mic-every').value) || 1}));
  if (r && r.success) micTyped = false;
  setTimeout(micPoll, 1500);
}

async function micNow() { await api('POST', '/api/ttx-mic/now', {}); setTimeout(micPoll, 5000); }

['mic-on', 'mic-page', 'mic-every', 'mic-units'].forEach(id =>
  document.getElementById(id).addEventListener('input', () => { micTyped = true; }));
micPoll();
setInterval(micPoll, 10000);

let epgTyping = false;
async function epgPoll() {
  let j;
  try { j = await (await fetch('/api/epg')).json(); } catch (e) { return; }
  const tz = document.getElementById('e-tz'), co = document.getElementById('e-country');
  const dl = document.getElementById('e-zones');
  if (!dl.options.length) dl.innerHTML = (j.zones || []).map(z => '<option value="' + esc(z) + '">').join('');
  const cp = document.getElementById('e-companion');
  if (document.activeElement !== tz && document.activeElement !== co &&
      document.activeElement !== cp && !epgTyping) {
    document.getElementById('e-time').checked = !!j.time;
    tz.value = j.tz || '';
    if (j.country && ![...co.options].some(o => o.value === j.country))
      co.add(new Option(j.country, j.country));
    co.value = j.country || '';
    document.getElementById('e-guide').checked = !!j.guide;
    cp.value = j.companion || '';
    document.getElementById('e-source').value = j.source || 'companion';
    cp.placeholder = (j.source === 'deck') ? '192.168.40.117:8080' : '192.168.40.103:8000';
  }
  const gs = j.guide_status || {}, gel = document.getElementById('e-guide-status');
  if (!j.guide) gel.innerHTML = '<span class="text-muted">Off</span>';
  else if (!j.time) gel.innerHTML = '<span style="color:#e8a33d">Needs the time switched on</span>';
  else {
    const age = gs.when ? Math.round((Date.now() / 1000 - gs.when) / 60) : null;
    const asked = age === null ? '' : ' (asked ' + (age < 1 ? 'just now' : age + ' min ago') + ')';
    const air = gs.on_air ? 'On air' : 'Not on air yet';
    if (gs.ok) gel.innerHTML = '<span style="color:#4ade80">' + air + ': ' + gs.programmes +
      ' programme slots, ' + gs.events + ' events' + asked + '</span>';
    else if (gs.programmes) gel.innerHTML = '<span style="color:#e8a33d">' + air + ' with the last guide (' +
      gs.programmes + ' slots); ' + esc(gs.source || 'Companion') + ': ' + esc(gs.detail || '?') + asked + '</span>';
    else gel.innerHTML = '<span style="color:#f87171">' + esc(gs.detail || 'No programmes yet') + asked + '</span>';
  }
  const pv = document.getElementById('e-preview');
  pv.innerHTML = (j.preview || []).map((e, i) =>
    '<div class="' + (i === 0 ? 'text-light' : 'text-muted') + '">' + esc(e.start) + ' &nbsp;' +
    esc(e.title) + (e.minutes !== 60 ? ' <span class="text-muted">(' + e.minutes + ' min)</span>' : '') +
    (i === 0 ? ' <span style="color:#4ade80">now</span>' : '') + '</div>').join('');
  const c = j.clock || {}, el = document.getElementById('e-clock');
  if (!j.time) el.innerHTML = '<span class="text-muted">No time sent.</span>';
  else if (c.error) el.innerHTML = '<span style="color:#f87171">' + esc(c.error) + '</span>';
  else el.innerHTML = 'Now ' + esc(c.local) + ' (' + esc(c.offset) + ')<br>' +
    (c.change ? 'Changes to ' + esc(c.next_offset) + ' on ' + esc(c.change)
              : 'No change in the coming year');
}

async function saveEpg() {
  const err = document.getElementById('e-error');
  err.textContent = '';
  try {
    const r = await fetch('/api/epg', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({time: document.getElementById('e-time').checked,
                            tz: document.getElementById('e-tz').value.trim(),
                            country: document.getElementById('e-country').value.trim(),
                            guide: document.getElementById('e-guide').checked,
                            companion: document.getElementById('e-companion').value.trim(),
                            source: document.getElementById('e-source').value})});
    const j = await r.json();
    if (!r.ok) err.textContent = j.detail || 'Not saved';
  } catch (e) { err.textContent = 'Not saved: ' + e; }
  epgPoll();
}

async function refreshEpg() {
  document.getElementById('e-guide-status').innerHTML = '<span class="text-muted">Asking...</span>';
  try { await fetch('/api/epg/refresh', {method: 'POST'}); } catch (e) {}
  epgPoll();
}

epgPoll();
setInterval(epgPoll, 30000);

let onAirNames = {};
function onAirShow(j) {
  onAirNames = j.names || {};
  const dl = document.getElementById('oa-calls');
  dl.innerHTML = Object.keys(onAirNames).sort().map(c =>
    '<option value="' + esc(c) + '">' + esc(onAirNames[c]) + '</option>').join('');
  const rx = document.getElementById('oa-rx');
  if (document.activeElement !== rx) rx.value = j.receiver || '';
  const rs = j.receiver_status || {}, rel = document.getElementById('oa-rx-status');
  if (!j.receiver) rel.innerHTML = '<span class="text-muted">Not read</span>';
  else if (rs.ok === null || rs.ok === undefined) rel.innerHTML = '<span class="text-muted">Reading&hellip;</span>';
  else if (!rs.ok) rel.innerHTML = '<span style="color:#f87171">' + esc(rs.detail || 'No answer') + '</span>';
  else rel.innerHTML = '<span style="color:#4ade80">' + (rs.callsign ? 'Receiving ' +
    esc((rs.callsign + ' ' + (rs.name || '')).trim()) : 'Answering; no station now') + '</span>';
  const el = document.getElementById('oa-status');
  if (!j.title) { el.innerHTML = '<span class="text-muted">Nobody set: the schedule as usual</span>'; return; }
  const t = s => new Date(s * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  el.innerHTML = '<span style="color:#4ade80">Now: ' + esc(j.title) + '</span> since ' + t(j.since) +
    (j.source === 'receiver' ? ', from the receiver' : '') +
    (j.until ? ', going at ' + t(j.until) + ' (its station has gone)' : '') +
    (j.guide_on_air ? '' : '<br><span style="color:#e8a33d">The guide is not on air yet: it goes out at the next TX on</span>');
}
async function onAirPoll() {
  try { onAirShow(await (await fetch('/api/on-air')).json()); } catch (e) {}
}
function onAirFill() {
  const c = document.getElementById('oa-call').value.trim().toUpperCase();
  if (onAirNames[c]) document.getElementById('oa-name').value = onAirNames[c];
  document.getElementById('oa-error').textContent = '';
}
async function postOnAir(body) {
  const err = document.getElementById('oa-error');
  err.textContent = '';
  try {
    const r = await fetch('/api/on-air', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify(body)});
    const j = await r.json();
    if (!r.ok) { err.textContent = j.detail || 'Not set'; return; }
    onAirShow(j);
  } catch (e) { err.textContent = 'Not set: ' + e; }
}
function setOnAir() {
  const call = document.getElementById('oa-call').value.trim();
  if (!call) { document.getElementById('oa-error').textContent = 'Type a callsign first'; return; }
  postOnAir({callsign: call, name: document.getElementById('oa-name').value.trim()});
}
async function saveOnAirRx() {
  const err = document.getElementById('oa-error');
  err.textContent = '';
  try {
    const r = await fetch('/api/on-air/receiver', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({receiver: document.getElementById('oa-rx').value.trim()})});
    const j = await r.json();
    if (!r.ok) { err.textContent = j.detail || 'Not saved'; return; }
    onAirShow(j);
  } catch (e) { err.textContent = 'Not saved: ' + e; }
}
function clearOnAir() {
  document.getElementById('oa-call').value = '';
  document.getElementById('oa-name').value = '';
  postOnAir({callsign: ''});
}
onAirPoll();
setInterval(onAirPoll, 5000);

async function api(method, path, body) {
  const opts = {method, headers: {'Content-Type': 'application/json'}};
  if (body) opts.body = JSON.stringify(body);
  const r = await fetch(path, opts);
  const j = await r.json().catch(() => ({}));
  // A refusal must be seen: a key-up that silently does nothing is the
  // worst kind of fault.
  if (!r.ok) alert('Lynx-Tx: ' + (j.detail || ('error ' + r.status)));
  return j;
}

// A Save button that shows it was pressed (Justin, 11 Dec 2026): "Saving..."
// while Lynx-Tx works (the weather looks up its towns), then "Saved" or
// "Not saved" for two seconds.
async function withSaving(id, work) {
  const b = document.getElementById(id);
  const label = b ? b.textContent : '';
  if (b) { b.disabled = true; b.textContent = 'Saving...'; }
  let r;
  try { r = await work(); } finally {
    if (b) {
      const ok = r && r.success;
      b.textContent = ok ? 'Saved \u2713' : 'Not saved';
      b.classList.add(ok ? 'btn-success' : 'btn-danger');
      setTimeout(() => {
        b.textContent = label; b.disabled = false;
        b.classList.remove('btn-success', 'btn-danger');
      }, 2000);
    }
  }
  return r;
}

async function startTx() { await api('POST', '/api/start'); poll(); }
function fillPa(c) {
  const p = c.pa || {}, coils = {};
  (p.coils || []).forEach(x => coils[x.name] = x.coil);
  document.getElementById('pa-en').checked = !!p.enabled;
  document.getElementById('pa-host').value = p.host || '';
  document.getElementById('pa-port').value = p.port || 502;
  document.getElementById('pa-unit').value = p.unit || 1;
  document.getElementById('pa-drive').value = coils.Drive ?? 0;
  document.getElementById('pa-pa').value = coils.PA ?? 1;
  document.getElementById('pa-settle').value = p.settle_s ?? 1;
  document.getElementById('pa-confirm').checked = p.require_confirm !== false;
  document.getElementById('pa-fwdreg').value = p.fwd_register ?? 4;
  document.getElementById('pa-fwdzero').value = p.fwd_zero_v ?? 0.0375;
  document.getElementById('pa-fwdk').value = p.fwd_w_per_v2 ?? 200;
  document.getElementById('pa-fwdmin').value = p.fwd_min_w ?? 2;
  document.getElementById('pa-fwdcheck').checked = p.fwd_check !== false;
}
async function savePa() {
  const n = id => parseFloat(document.getElementById(id).value);
  const msg = document.getElementById('pa-msg');
  const say = (t, c) => { msg.textContent = t; msg.style.color = c; };
  say('Saving and asking the gateway\u2026', '#fbbf24');
  let r, j;
  try {
    r = await fetch('/api/pa', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: document.getElementById('pa-en').checked,
        host: document.getElementById('pa-host').value.trim(), port: n('pa-port'), unit: n('pa-unit'),
        drive_coil: n('pa-drive'), pa_coil: n('pa-pa'), settle_s: n('pa-settle'),
        require_confirm: document.getElementById('pa-confirm').checked,
        fwd_register: n('pa-fwdreg'), fwd_zero_v: n('pa-fwdzero'), fwd_w_per_v2: n('pa-fwdk'),
        fwd_min_w: n('pa-fwdmin'), fwd_check: document.getElementById('pa-fwdcheck').checked})});
    j = await r.json();
  } catch (e) { say('Not saved: ' + e, '#f87171'); return; }
  const s = j.state || {};
  if (!r.ok) say('Not saved: ' + (typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail)), '#f87171');
  else if (s.ok === false) say('Saved, but the gateway did not answer: ' + (s.error || 'no reply'), '#f87171');
  else if (s.ok) say('Saved. The gateway answered: ' +
      Object.entries(s.coils || {}).map(([k, v]) => k + ' ' + (v ? 'on' : 'off')).join(', '), '#4ade80');
  else say('Saved. PA switching is off, so the gateway was not asked.', '#9fb3d1');
  poll();
}
function fillAdc(c) {
  const d = c.drive_control || {};
  document.getElementById('adc-en').checked = !!d.enabled;
  document.getElementById('adc-target').value = d.target_w || '';
  document.getElementById('adc-tau').value = d.tau_s ?? 120;
  document.getElementById('adc-range').value = d.range_db ?? 6;
  document.getElementById('adc-drop').value = d.drop_db ?? 2;
  document.getElementById('adc-rlreg').value = d.rl_register ?? -1;
  document.getElementById('adc-rlmin').value = d.rl_min_db ?? 14;
}
async function saveAdc() {
  const n = id => parseFloat(document.getElementById(id).value);
  const msg = document.getElementById('adc-msg');
  const say = (t, c) => { msg.textContent = t; msg.style.color = c; };
  say('Saving\u2026', '#fbbf24');
  let r, j;
  try {
    r = await fetch('/api/drive_control', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: document.getElementById('adc-en').checked,
        target_w: n('adc-target') || 0, tau_s: n('adc-tau'), range_db: n('adc-range'),
        drop_db: n('adc-drop'), rl_register: Math.round(n('adc-rlreg')), rl_min_db: n('adc-rlmin')})});
    j = await r.json();
  } catch (e) { say('Not saved: ' + e, '#f87171'); return; }
  if (!r.ok) { say('Not saved: ' + (typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail)), '#f87171'); return; }
  const d = j.drive_control;
  fillAdc({drive_control: d});
  say(d.enabled ? 'Saved. Holding ' + d.target_w + ' W, time constant ' + d.tau_s + ' s'
                  + (j.status && j.status.running ? '.' : ', from the next TX On.')
                : 'Saved. Drive control is off: the drive is the slider setting.', '#4ade80');
  poll();
}
async function resumeAdc() { await api('POST', '/api/drive_control/resume'); poll(); }
async function togglePowerLock() {
  const locked = !(cfg && cfg.power_lock && cfg.power_lock.locked);
  await api('POST', '/api/power_lock', {locked});
  poll();
}
async function stopTx()  { await api('POST', '/api/stop');  poll(); }

async function setSource(kind, file) {
  await api('POST', '/api/source', {kind, file});
  poll();
}

async function takeSrc(src) {
  await api('POST', '/api/switcher/take', {src});
  setTimeout(poll, 200);
}

async function loadMedia(file) {
  await api('POST', '/api/switcher/load', {file});
  setTimeout(poll, 400);
}

let mediaKey = null;
function showMedia() {
  const el = document.getElementById('media-list');
  if (!cfg) return;
  const files = cfg.media || [];
  const key = JSON.stringify([files, cfg.config.source.file]);
  if (key === mediaKey) return;                 // nothing changed: leave it alone
  mediaKey = key;
  if (!files.length) {
    el.innerHTML = '<div class="text-muted small">Nothing in /srv/lynxdeck/media</div>';
    return;
  }
  const loaded = cfg.config.source.file;
  el.innerHTML = files.map(f =>
    `<button class="btn btn-sm ${f.name === loaded ? 'btn-light' : 'btn-outline-light'} w-100 mb-1 text-start"
             onclick="loadMedia('${f.name}')">
       ${f.kind === 'still' ? '&#x1F5BC;&#xFE0F;' : '&#x1F3AC;'} ${f.name}
       ${f.name === loaded ? '<span class="float-end small">loaded</span>' : ''}
     </button>`).join('');
}

function hex4(v) { return '0x' + Number(v).toString(16).toUpperCase().padStart(4, '0'); }
function num(id) {
  // Accepts 0x-prefixed hex or decimal.
  const v = document.getElementById(id).value.trim();
  return /^0x/i.test(v) ? parseInt(v, 16) : parseInt(v, 10);
}

async function saveIdent() {
  const r = await fetch('/api/ident', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      callsign: document.getElementById('i-call').value.trim(),
      provider: document.getElementById('i-prov').value.trim(),
      network_name: document.getElementById('i-netname').value.trim(),
      network_id: num('i-netid'),
      original_network_id: num('i-onid'),
      ts_id: num('i-tsid'),
      service_id: num('i-sid'),
      service_type: document.getElementById('i-stype').value,
      lcn: num('i-lcn') || 0,
      lcn_visible: document.getElementById('i-lcnvis').checked,
      nit: document.getElementById('i-nit').checked,
      pmt_pid: num('i-pmt'),
      video_pid: num('i-vpid'),
      audio_pid: num('i-apid'),
    })});
  const j = await r.json();
  document.getElementById('i-error').textContent = r.ok ? '' : (j.detail || 'Not saved');
  if (r.ok) fillIdent(j.identity, null);
  poll();
}

function fillIdent(i, c) {
  if (c) {
    document.getElementById('i-call').value = c.callsign;
    document.getElementById('i-prov').value = c.provider;
  }
  document.getElementById('i-netname').value = i.network_name;
  document.getElementById('i-netid').value = hex4(i.network_id);
  document.getElementById('i-onid').value = hex4(i.original_network_id);
  document.getElementById('i-tsid').value = hex4(i.ts_id);
  document.getElementById('i-sid').value = hex4(i.service_id);
  document.getElementById('i-stype').value = i.service_type;
  document.getElementById('i-lcn').value = i.lcn;
  document.getElementById('i-lcnvis').checked = i.lcn_visible;
  document.getElementById('i-nit').checked = i.nit;
  document.getElementById('i-pmt').value = hex4(i.pmt_pid);
  document.getElementById('i-vpid').value = hex4(i.video_pid);
  document.getElementById('i-apid').value = hex4(i.audio_pid);
}

async function checkLibre() {
  document.getElementById('libre-patch').textContent = 'LibreSDR script: checking\u2026';
  await api('POST', '/api/libre/check');
  poll();
}

async function saveMod() {
  const freq = parseFloat(document.getElementById('m-freq').value);
  const power = parseFloat(document.getElementById('m-power').value);
  if (cfg && cfg.mode === 'atsc3') {
    await api('POST', '/api/atsc3', {
      frequency_mhz: freq, power_db: power,
      constellation: document.getElementById('a-const').value,
      rate: document.getElementById('a-rate').value,
      oversample: parseInt(document.getElementById('a-os').value, 10),
    });
  } else {
    await api('POST', '/api/modulation', {
      frequency_mhz: freq,
      symbol_rate_ks: parseInt(document.getElementById('m-sr').value, 10),
      constellation: document.getElementById('m-const').value,
      fec: document.getElementById('m-fec').value,
      pilots: document.getElementById('m-pilots').checked,
      rolloff: document.getElementById('m-rolloff').value,
      power_db: power
    });
  }
  poll();
}

// The Modulation card's values for the current mode. Each mode keeps its
// own frequency and power: DVB-S2 at 1304 MHz and ATSC 3.0 on 70cm into
// the HDHomeRun are both normal.
function fillMod(c, mode) {
  const m = c.modulation, a = c.atsc3 || {};
  const at = mode === 'atsc3';
  document.getElementById('m-freq').value = at ? a.frequency_mhz : m.frequency_mhz;
  const p = at ? a.power_db : m.power_db;
  document.getElementById('m-power').value = p;
  document.getElementById('m-power-v').textContent = p + ' dB';
  document.getElementById('m-sr').value = m.symbol_rate_ks;
  document.getElementById('m-const').value = m.constellation;
  document.getElementById('m-fec').value = m.fec;
  document.getElementById('m-pilots').checked = m.pilots;
  document.getElementById('m-rolloff').value = m.rolloff || '0.35';
  document.getElementById('a-const').value = a.constellation;
  document.getElementById('a-rate').value = a.rate;
  document.getElementById('a-os').value = String(a.oversample || 2);
}

async function setSdr(uri) {
  const sel = document.getElementById('sdr-select');
  sel.blur(); sdrKey = null;
  if (cfg && cfg.transmitting &&
      !confirm('Changing the SDR takes the transmitter off air. Carry on?')) { poll(); return; }
  await api('POST', '/api/sdr', {uri});
  sdrKey = null;
  poll();
}

async function addSdr() {
  const v = document.getElementById('sdr-add').value.trim();
  if (!v) return;
  if (cfg && cfg.transmitting &&
      !confirm('Changing the SDR takes the transmitter off air. Carry on?')) return;
  setText('sdr-info', 'Asking ' + v + '...');
  const j = await api('POST', '/api/sdr', {uri: v});
  if (j.success) { document.getElementById('sdr-add').value = ''; await api('POST', '/api/sdr/scan'); }
  sdrKey = null;
  poll();
}

async function scanSdr() {
  setText('sdr-info', 'Looking for SDRs on the direct link, the LAN and mDNS...');
  await api('POST', '/api/sdr/scan');
  sdrKey = null;
  poll();
}

async function setEngine(engine) {
  if (cfg && engine === cfg.dvbs2_engine) return;
  if (cfg && cfg.transmitting &&
      !confirm('Changing the modulator takes the transmitter off air. Carry on?')) { poll(); return; }
  await api('POST', '/api/dvbs2_engine', {engine});
  poll();
}

// The SDR list: the configured LibreSDR, then whatever the scan found.
// Rebuilt only when what was found changes, so an open list is not shut.
let sdrKey = null;
function fillSdr(S) {
  const sel = document.getElementById('sdr-select');
  const found = S.found || [];
  const key = JSON.stringify([S.chosen, S.uri, found.map(d => d.uri + d.firmware)]);
  if (key === sdrKey || document.activeElement === sel) return;
  sdrKey = key;
  sel.innerHTML = '';
  const add = (value, label) => {
    const o = document.createElement('option');
    o.value = value; o.textContent = label; sel.appendChild(o);
  };
  const label = d => d.model + (d.firmware ? ', ' + d.firmware : '') + ' at ' + d.host;
  const auto = found.find(d => d.uri === S.uri);
  add('', 'Automatic: ' + (auto ? label(auto) : 'none found yet, press Scan'));
  for (const d of found) add(d.uri, label(d));
  if (S.chosen && !found.some(d => d.uri === S.chosen)) add(S.chosen, S.chosen + ' (not answering)');
  sel.value = S.chosen || '';
}

let shownMode = null;
async function setMode(mode) {
  if (cfg && mode === cfg.mode) return;
  if (cfg && cfg.transmitting &&
      !confirm('Changing mode takes the transmitter off air. Carry on?')) return;
  await api('POST', '/api/mode', {mode});
  poll();
}

async function system(action) {
  const what = action === 'restart' ? 'Restart the ROCK' : 'Shut down the ROCK';
  const more = action === 'shutdown'
    ? '\\n\\nIt will stay off until it is powered again: at a remote site that means a visit, or the mains relay.'
    : '\\n\\nThe page comes back in about a minute.';
  if (!confirm(what + '? The transmitter goes off air first.' + more)) return;
  const j = await api('POST', '/api/system/' + action);
  if (j.success) setText('tx-badge', action === 'restart' ? 'RESTARTING' : 'SHUTTING DOWN');
}

function renderUpdate(u) {
  const b = $('version-badge'), apply = $('update-apply-btn');
  b.textContent = (u.version || '?') + (u.branch && u.branch !== 'main' ? ' (' + u.branch + ')' : '');
  apply.style.display = 'none';
  const sb = $('snmp-badge');
  if (sb) {
    sb.style.display = u.snmp_agent === 'stale' ? '' : 'none';
    sb.title = 'An update does not refresh the SNMP agent (it runs as root), so Home Assistant '
      + 'may be missing the newest objects. On the ROCK:\\n\\n'
      + 'cd ~/lynx-tx\\n'
      + 'sudo install -D -m 755 tools/lynx-snmp-agent.py /usr/local/lib/lynx-tx/lynx-snmp-agent.py\\n'
      + 'sudo install -D -m 644 mibs/LYNX-MIB.txt /usr/share/snmp/mibs/LYNX-MIB.txt\\n'
      + 'sudo systemctl restart snmpd\\n\\n'
      + 'or run the installer again.';
  }
  const mb = $('mem-badge');
  if (mb) {
    mb.style.display = u.memory === 'high' ? '' : 'none';
    mb.title = 'Some RAM sits above 4 GB. The 2D engine (RGA) cannot reach it, and when it is '
      + 'handed some the ROCK can crash or freeze. On the RK3588 the RAM below 4 GB ends at '
      + '3.75 GB, so mem=4G is not enough: use 3584M (Lynx-Tx needs under 1 GB). On the ROCK:\\n\\n'
      + "sudo sed -i -E '1{s/ mem=[^ ]*//g; s/$/ mem=3584M/}' /etc/kernel/cmdline\\n"
      + 'sudo u-boot-update\\n'
      + 'sudo reboot\\n\\n'
      + 'or run the installer again.';
  }
  const setb = $('setup-badge');
  if (setb) {
    const miss = u.setup_missing || [];
    setb.style.display = miss.length ? '' : 'none';
    setb.title = 'This version needs pieces an Update cannot add (they need the installer):\\n\\n- '
      + miss.join('\\n- ') + '\\n\\nOn the ROCK, once:\\n\\ncd ~/lynx-tx && ./install.sh\\n\\n'
      + '(safe to run again: it keeps your settings), then restart Lynx-Tx.';
  }
  const kb = $('kernel-badge');
  if (kb) {
    kb.style.display = (u.kernel === 'old' || u.kernel === 'reboot') ? '' : 'none';
    kb.textContent = u.kernel === 'reboot' ? 'Restart for new kernel' : 'Kernel update';
    kb.dataset.auto = (u.kernel === 'old' && u.kernel_helper) ? '1' : '';
    kb.style.cursor = kb.dataset.auto === '1' ? 'pointer' : 'help';
    kb.title = u.kernel === 'reboot'
      ? 'A newer kernel is installed: restart the board to run it (5.1 over HDMI needs it).'
      : "A newer kernel fixes 5.1 sound over the HDMI input. "
        + (u.kernel_helper ? 'Click to install it now (TX off first): a few minutes, then the ROCK restarts. '
             + '(An Update also installs it.)'
           : 'Run the installer again:\\n\\ncd ~/lynx-tx && ./install.sh');
  }
  if (u.error) {
    b.style.background = '#b45309'; b.title = u.error;
  } else if (u.behind > 0) {
    b.style.background = '#b45309';
    b.title = u.behind + ' update' + (u.behind > 1 ? 's' : '') + ' available:\\n' + u.commits.join('\\n');
    b.textContent += ': update available';
    apply.style.display = '';
  } else if (u.checked_at) {
    b.style.background = '#1a9850'; b.title = 'Up to date. Last checked ' + u.checked_at;
  }
}

async function kernelNow() {
  const kb = $('kernel-badge');
  if (!kb || kb.dataset.auto !== '1') return;
  if (cfg && cfg.transmitting) { alert('Take the transmitter off air first (TX Off).'); return; }
  if (!confirm("Install the newer kernel now? It takes a few minutes, then the board restarts "
               + 'by itself (about a minute). Do not switch it off meanwhile.')) return;
  const j = await api('POST', '/api/kernel/upgrade');     // a refusal is shown by api()
  if (j.success) { kb.textContent = 'Installing kernel...'; kb.style.cursor = 'wait'; kb.dataset.auto = ''; }
}

async function checkUpdates() {
  const btn = $('update-check-btn'); btn.disabled = true; btn.textContent = 'Checking...';
  try { renderUpdate(await api('POST', '/api/update/check')); }
  finally { btn.disabled = false; btn.textContent = 'Check updates'; }
}

async function applyUpdate() {
  if (cfg && cfg.transmitting) { alert('Take the transmitter off air first (TX Off), then update.'); return; }
  const list = $('version-badge').title;
  const kmsg = ($('kernel-badge') && $('kernel-badge').dataset.auto === '1')
    ? "Update Lynx-Tx and its kernel now? The kernel takes a few minutes, then the board restarts: "
      + 'the page comes back in about 5 minutes.\\n\\n'
    : 'Update Lynx-Tx now? It restarts, and the page comes back in about 20 seconds.\\n\\n';
  if (!confirm(kmsg + list)) return;
  const btn = $('update-apply-btn'); btn.disabled = true; btn.textContent = 'Updating...';
  const j = await api('POST', '/api/update/apply');
  if (!j.success) { btn.disabled = false; btn.innerHTML = '&#x2B06;&#xFE0F; Update'; return; }
  btn.textContent = 'Restarting...';
  setTimeout(function wait() {
    fetch('/api/status').then(r => r.ok ? location.reload() : setTimeout(wait, 2000))
                        .catch(() => setTimeout(wait, 2000));
  }, 5000);
}

async function saveEnc() {
  const j = await api('POST', '/api/encoder', {
    width: parseInt(document.getElementById('e-format').value.split('x')[0], 10),
    height: parseInt(document.getElementById('e-format').value.split('x')[1], 10),
    fps: parseInt(document.getElementById('e-fps').value, 10),
    audio: document.getElementById('e-audio').checked,
    audio_bitrate: parseInt(document.getElementById('e-abr').value, 10),
    audio_format: document.getElementById('e-afmt').value,
  });
  // The server moves the bitrate to suit the format: show what it chose.
  if (j && j.config) document.getElementById('e-abr').value = j.config.audio_bitrate;
  poll();
}

async function savePsize() {
  const v = document.getElementById('e-psize').value;
  if (cfg && cfg.transmitting && !confirm('Change the programme size now? The transmission restarts (a few seconds off air).')) {
    document.getElementById('e-psize').value = (cfg.config.encoder.programme_size || 'auto');
    return;
  }
  await api('POST', '/api/encoder', {programme_size: v});
  poll();
}

let firstLoad = true;

// ---- Tweaks ---------------------------------------------------------------
// Both tweak cards edit one set of settings, sent together by Apply - one
// restart on air, not one per control.
const $ = id => document.getElementById(id);
let PRESETS = {}, TESTED = {}, twDirty = false;
const PRESET_HELP = {
  talking: 'Presenters, slides, test cards, stills: finest QP 26 for crisp faces and text, ' +
           'keyframes every 4 s, floor reacts late.',
  balanced: 'The tested all-rounder: finest QP 30, keyframes every 2 s, floor reacts at 30%.',
  action: 'Fast motion, strobes, concerts: finest QP 32 and the floor reacts early, ' +
          'so pans stay smooth at the cost of some softness.',
  custom: 'Custom \u2014 your own mix of finest QP, keyframe interval and floor reaction.',
};
const gopText = g => (g / 25) + ' s';
const pc = v => Math.round(v * 100) + '%';

function currentContent() {
  const q = +$('t-qp').value, g = +$('t-gop').value, t = +$('t-tgt').value;
  for (const [k, p] of Object.entries(PRESETS))
    if (p.qp_floor === q && p.gop === g && Math.abs(p.rc_target - t) < 1e-6) return k;
  return 'custom';
}

function showTweakValues() {
  $('v-look').textContent = (+$('t-look').value).toFixed(1) + ' s';
  $('v-slack').textContent = (+$('t-slack').value).toFixed(2) + ' s';
  $('v-qp').textContent = $('t-qp').value;
  $('v-tgt').textContent = pc(+$('t-tgt').value) + ' of the buffer';
  $('v-aim').textContent = pc(+$('t-aim').value);
  $('v-share').textContent = pc(+$('t-share').value);
  const c = currentContent();
  for (const k of ['talking', 'balanced', 'action'])
    $('c-' + k).className = 'btn btn-sm ' + (k === c ? 'btn-light' : 'btn-outline-light');
  $('c-help').textContent = PRESET_HELP[c];
  const hy = $('t-rc').value === 'hybrid';
  $('hy-only').style.display = hy ? '' : 'none';
  $('cbr-only').style.display = hy ? 'none' : '';
  const capable = cfg && cfg.tweaks && cfg.tweaks.hybrid_capable;
  const rh = $('rc-help');
  if (hy && !capable) {
    rh.innerHTML = '<span style="color:#f87171">The patched encoder plugin is not installed, so ' +
      'Hybrid runs as plain CBR. See patches/ in the repository.</span>';
  } else {
    rh.textContent = hy
      ? 'The encoder keeps its own rate control and adaptive quantisation; a controller with ' +
        'look-ahead raises its QP floor frame by frame only when the receiver\u2019s buffer is threatened.'
      : 'The encoder alone. It overshoots its target by 25\u201340% for seconds at a time, so it ' +
        'needs a low picture share for headroom. For comparison, or a stock plugin.';
  }
}

function fillTweaks(e) {
  $('t-look').value = e.look_ahead;
  $('t-rc').value = e.rate_control === 'cbr' ? 'cbr' : 'hybrid';
  $('t-slack').value = e.slack;
  $('t-qp').value = e.qp_floor;
  if (![...$('t-gop').options].some(o => +o.value === +e.gop))
    $('t-gop').add(new Option(gopText(e.gop), e.gop));
  $('t-gop').value = e.gop;
  $('t-tgt').value = e.rc_target;
  $('t-aim').value = e.hybrid_aim;
  $('t-share').value = e.picture_share;
  $('t-prio').checked = e.sound_priority !== false;
  showTweakValues();
  setDirty(false);
}

function showTested() {
  const T = TESTED;
  $('d-look').textContent = T.look_ahead + ' s';
  $('d-rc').textContent = T.rate_control === 'hybrid' ? 'Hybrid' : 'CBR';
  $('d-slack').textContent = T.slack + ' s';
  $('d-qp').textContent = T.qp_floor;
  $('d-gop').textContent = gopText(T.gop);
  $('d-tgt').textContent = pc(T.rc_target);
  $('d-aim').textContent = pc(T.hybrid_aim);
  $('d-share').textContent = pc(T.picture_share);
}

function setDirty(d) {
  twDirty = d;
  document.querySelectorAll('.apply-btn').forEach(b => b.disabled = !d);
  const note = !d ? '' : (cfg && cfg.transmitting
    ? 'Not applied yet. On air, Apply restarts the transmitter \u2014 a few seconds off air.'
    : 'Not applied yet. Takes effect at the next Start.');
  document.querySelectorAll('.apply-note').forEach(n => n.textContent = note);
}

function tweakChanged() { showTweakValues(); setDirty(true); }

function preset(k) {
  const p = PRESETS[k];
  $('t-qp').value = p.qp_floor; $('t-gop').value = p.gop; $('t-tgt').value = p.rc_target;
  tweakChanged();
}

function readTweaks() {
  return {
    content: currentContent(), rate_control: $('t-rc').value,
    slack: +$('t-slack').value, qp_floor: +$('t-qp').value, gop: +$('t-gop').value,
    rc_target: +$('t-tgt').value, look_ahead: +$('t-look').value,
    hybrid_aim: +$('t-aim').value, picture_share: +$('t-share').value,
    sound_priority: $('t-prio').checked,
  };
}

async function applyTweaks() {
  const j = await api('POST', '/api/tweaks', readTweaks());
  if (j.config) fillTweaks(j.config);
  poll();
}

async function resetTweaks() {
  const j = await api('POST', '/api/tweaks/reset');
  if (j.config) fillTweaks(j.config);
  poll();
}

// Redraw only what changed. The page polls every 2 s; rewriting every
// element (and rebuilding the media list) each time made the whole page
// flicker, and is needless work for the browser.
function setText(id, v) {
  const e = typeof id === 'string' ? document.getElementById(id) : id;
  v = String(v);
  if (e && e.textContent !== v) e.textContent = v;
}
function setStyle(e, k, v) {
  if (typeof e === 'string') e = document.getElementById(e);
  if (e && e.dataset['s_' + k] !== v) { e.dataset['s_' + k] = v; e.style[k] = v; }
}
function setAttr(e, k, v) {
  if (typeof e === 'string') e = document.getElementById(e);
  if (e && e.getAttribute(k) !== v) e.setAttribute(k, v);
}
function setClass(e, v) {
  if (typeof e === 'string') e = document.getElementById(e);
  if (e && e.className !== v) e.className = v;
}

// Processor temperature and fan, as on the Lynx Receiver: "38°C fan 50%".
// Amber from 60 C (where the kernel starts stepping the fan), red from 80 C
// (the CPU throttles at 85), red with STALLED if a fan with a speed sensor
// is asked to run but reports 0 rpm.
function renderBoardBadge(b) {
  const el = document.getElementById('board-badge');
  if (!el) return;
  if (!b || b.temp_c === null || b.temp_c === undefined) { el.style.display = 'none'; return; }
  el.style.display = '';
  const deg = String.fromCharCode(176);
  let stalled = false;
  let txt = Math.round(b.temp_c) + deg + 'C';
  let tip = 'Processor ' + b.temp_c + deg + 'C (' + b.sensor + ')';
  if (b.fan_pct !== null && b.fan_pct !== undefined) {
    txt += b.fan_pct > 0 ? ' fan ' + b.fan_pct + '%' : ' fan off';
    tip += '. Fan ' + (b.fan_pct > 0 ? b.fan_pct + '% (PWM ' + b.fan_pwm + ')' : 'off');
    if (b.fan_pct > 0 && b.fan_rpm !== null && b.fan_rpm !== undefined) {
      if (b.fan_rpm === 0) { stalled = true; txt += ' STALLED'; tip += ', but not turning (0 rpm)'; }
      else { txt += ' ' + b.fan_rpm + 'rpm'; tip += ', ' + b.fan_rpm + ' rpm'; }
    }
  }
  tip += '. Held at 40' + deg + 'C by lynx-fan.';
  el.textContent = txt;
  el.title = tip;
  el.style.background = (stalled || b.temp_c >= 80) ? '#b91c1c' : b.temp_c >= 60 ? '#d97706' : '#3a4a63';
}

async function poll() {
  try {
    cfg = await (await fetch('/api/status')).json();
  } catch (e) { return; }

  // Muted by the SDR: on air as far as Lynx-Tx knows, but the board has
  // turned its transmitter off (its IQ stopped). Fault: the chain stopped
  // by itself. Both clear at the next TX On.
  const A = cfg.alarm || {};
  const txText = A.locked_out ? 'LOCKOUT' : A.muted ? 'MUTED BY THE SDR'
               : (!cfg.transmitting && A.fault) ? 'FAULT'
               : cfg.transmitting ? 'ON AIR' : 'IDLE';
  setText('tx-badge', txText);
  // Whichever state the transmitter is in is lit: green on air, red off.
  setClass('btn-txon', 'btn big-btn ' + (cfg.transmitting ? 'btn-success' : 'btn-secondary'));
  setClass('btn-txoff', 'btn big-btn ' + (cfg.transmitting ? 'btn-secondary' : 'btn-danger'));
  setStyle('tx-badge', 'background', A.locked_out ? '#b91c1c'
           : (A.muted || (!cfg.transmitting && A.fault)) ? '#d97706'
           : cfg.transmitting ? '#16a34a' : '#3a4a63');
  setAttr('tx-badge', 'title', A.locked_out ? 'Lockout: auto-recover gave up after repeated faults. Find the cause, then press TX On.'
           : A.recovering ? 'Auto-recover: ' + A.recovering
           : A.muted ? 'The SDR stopped receiving IQ and muted itself. Auto-recover restarts it once the SDR has been back for 30 s; or press TX Off, then TX On.'
           : A.fault ? 'The transmit chain stopped by itself: ' + A.fault + '. Auto-recover will restart it, or press TX On.' : '');
  setText('call-badge', cfg.config.callsign);

  const L = cfg.libre || {};
  const AT = cfg.mode === 'atsc3';
  // Mode: the switch, which Modulation controls show, and their values.
  for (const md of ['dvbs2', 'atsc3'])
    setClass('mode-' + md, 'btn ' + (md === cfg.mode ? 'btn-primary' : 'btn-outline-light'));
  setStyle('mod-atsc3', 'display', AT ? '' : 'none');
  setStyle('mod-dvbs2', 'display', AT ? 'none' : '');
  if (shownMode !== cfg.mode) {
    if (!firstLoad) fillMod(cfg.config, cfg.mode);
    shownMode = cfg.mode;
  }
  // IQ: the SDR is a plain transmitter (ATSC 3.0, or DVB-S2 from the ROCK).
  const IQ = !!cfg.iq, S = cfg.sdr || {};
  // The power lock, and the PA relays (pa.py).
  const LK = cfg.power_lock || {};
  setText('p-lock', LK.locked ? '🔒 Locked' : '🔓 Unlocked');
  setClass('p-lock', 'btn btn-sm py-0 ' + (LK.locked ? 'btn-warning' : 'btn-outline-light'));
  { const sl = document.getElementById('m-power');
    if (sl.disabled !== !!LK.locked) sl.disabled = !!LK.locked;
    const mx = String(LK.max_db ?? 0); if (sl.max !== mx) sl.max = mx; }
  const PA = cfg.pa || {};
  setStyle('s-fwd-row', 'display', PA.fwd_w === null || PA.fwd_w === undefined ? 'none' : '');
  if (PA.fwd_w !== null && PA.fwd_w !== undefined) {
    setText('s-fwd', PA.fwd_w.toFixed(1) + ' W');
    setStyle('s-fwd', 'color', PA.fwd_w >= 2 ? '#4ade80' : '#9fb3d1');
  }
  const DR = cfg.drive || {};
  setStyle('s-drive-row', 'display', DR.running ? '' : 'none');
  if (DR.running && DR.drive_db !== null && DR.drive_db !== undefined)
    setText('s-drive', DR.drive_db.toFixed(2) + ' dB (max ' + DR.max_db + ')');
  setText('adc-line', DR.running
    ? 'Drive ' + (DR.drive_db ?? 0).toFixed(2) + ' dB of max ' + DR.max_db + ' dB, target ' + DR.target_w + ' W: ' + DR.status
    : 'Drive control: ' + DR.status);
  setStyle('adc-line', 'color', DR.held ? '#f87171' : DR.running ? '#4ade80' : '#9fb3d1');
  setStyle('adc-resume', 'display', DR.held ? '' : 'none');
  if (!PA.enabled) {
    setText('pa-line', 'PA relays: not switched by Lynx-Tx');
    setStyle('pa-line', 'color', '#9fb3d1');
  } else {
    const names = Object.keys(PA.coils || {});
    setText('pa-line', PA.ok === false || PA.error
      ? 'PA relays: not answering — ' + (PA.error || '')
      : 'PA relays: ' + (names.length ? names.map(n => n + ' ' + (PA.coils[n] ? 'on' : 'off')).join(' \u00b7 ') : '\u2014'));
    setStyle('pa-line', 'color', PA.ok === false || PA.error ? '#f87171' : '#9fb3d1');
  }
  setText('m-power-note', IQ
    ? 'Transmit attenuation in the SDR: 0 dB is full output. TX Off sets the most attenuation it has (−89.75 dB).'
    : 'Below −40 dB this firmware drops PTT, which is how TX Off leaves the carrier off.');
  if (AT) setText('a-tsrate', (cfg.ts_bitrate/1e6).toFixed(3) + ' Mb/s');

  // The SDR: the list, and which modulator can drive it.
  fillSdr(S);
  const me = document.getElementById('m-engine');
  if (document.activeElement !== me) me.value = cfg.dvbs2_engine;
  me.options[1].disabled = !S.is_libre;
  setStyle('m-rock-only', 'display', (!AT && IQ) ? '' : 'none');
  if (!AT && IQ) {
    setText('m-tsrate', (cfg.ts_bitrate/1e6).toFixed(3) + ' Mb/s');
    setText('m-dac', S.dac_rate ? (S.dac_rate/1e6).toFixed(3) + ' MS/s' : '—');
  }
  const here = (S.found || []).find(d => d.uri === S.uri);
  const name = here ? here.model.split(' (')[0] : (S.is_libre ? 'LibreSDR' : 'SDR');
  // The list already names the board in use; this line only speaks up
  // when something is wrong.
  // A PlutoSky being prepared for Lynx-Tx (tezuka_prep.py) says so here.
  const P = S.prep;
  setText('sdr-info', (P && P.state !== 'ready') ? 'SDR: ' + P.detail
    : here ? ''
    : 'Using ' + S.uri + (S.last_scan ? ' (not found in the last scan)' : ''));
  // 10 MHz reference: green when the SDR's loop is locked, red when it is
  // not (no lock, or no 10 MHz feed), grey when the board cannot say
  // (DL1JM's firmware has no way to report it). Always shown, so its
  // absence is never mistaken for an answer.
  // Lynx-Tx's script on the board also says why: holdover (the 10 MHz
  // has gone and the oscillator is held at its last good setting: still on
  // air, slowly drifting) and acquiring or returning are amber; only a
  // loop that should be locked and is not, or no reference at all, is red.
  const R = S.ref;
  const RS = R ? (R.state || '') : '';
  const refLamp = !R ? ['10 MHz Reference: not reported', '#3a4a63']
    : RS === 'locked' || (!RS && R.locked) ? ['10 MHz Reference Locked', '#16a34a']
    : RS === 'holdover' ? ['10 MHz Reference: holdover', '#d97706']
    : RS === 'acquire' || RS === 'returning' ? ['10 MHz Reference: acquiring', '#d97706']
    : ['10 MHz Reference Unlocked', '#b91c1c'];
  setText('ref-badge', refLamp[0]);
  setStyle('ref-badge', 'background', refLamp[1]);
  setAttr('ref-badge', 'title', !R ? 'The SDR cannot report its reference (DL1JM firmware).'
    : RS === 'holdover' ? 'No 10 MHz: the oscillator is held at its last locked setting. Still on air, drifting slowly.'
    : 'Reference ' + (RS || (R.locked ? 'locked' : 'unlocked'))
      + (R.error_hz !== undefined ? ', error ' + R.error_hz + ' Hz at 40 MHz' : ''));
  setStyle('ref-badge', 'display', '');

  // Alarm lamps, always shown: the SDR (keyed and fed, muted itself, not
  // answering, or idle) and the HDMI input as the mixer sees it.
  const AL = cfg.alarm || {};
  const sdrLamp = !cfg.transmitting ? ['SDR idle', '#3a4a63', 'Off air.']
    : AL.muted ? [AL.recovering ? 'SDR MUTED: ' + AL.recovering.replace('SDR back: ', '') : 'SDR MUTED', '#d97706',
                  'The SDR stopped receiving IQ and muted itself. Auto-recover restarts it once the SDR has been back for 30 s.']
    : AL.sdr_ok === false ? ['SDR NOT REACHED', '#b91c1c', 'Lynx-Tx cannot reach the SDR.']
    : ['SDR OK', '#16a34a', 'On air: the SDR is keyed and taking IQ.'];
  setText('sdr-badge', sdrLamp[0]); setStyle('sdr-badge', 'background', sdrLamp[1]);
  setAttr('sdr-badge', 'title', sdrLamp[2]);
  const camState = (cfg.switcher || {}).camera;
  const hdmiLamp = camState === 'live' ? ['HDMI OK', '#16a34a', 'Camera input live.']
    : camState === 'unstable' ? ['HDMI UNSTABLE', '#d97706', 'The HDMI signal keeps dropping: check the lead or restart the source. Colour bars meanwhile.']
    : camState === 'bars' ? ['HDMI: no signal', '#3a4a63', 'No usable HDMI signal: the Camera input shows colour bars.']
    : ['HDMI ?', '#3a4a63', 'The mixer is not reporting.'];
  setText('hdmi-badge', hdmiLamp[0]); setStyle('hdmi-badge', 'background', hdmiLamp[1]);
  setAttr('hdmi-badge', 'title', hdmiLamp[2]);
  renderBoardBadge(cfg.board);

  // As an IQ transmitter DL1JM's modulator is stopped on purpose (or absent),
  // so "idle" would read as a fault: the badge shows the SDR instead.
  if (IQ) {
    setText('libre-badge', here ? name + ' IQ' : name + ' not found');
    setStyle('libre-badge', 'background', here || cfg.transmitting ? '#16a34a' : '#b91c1c');
  } else {
    setText('libre-badge', !L.reachable ? 'LibreSDR unreachable'
      : (L.modulator_running ? 'LibreSDR ready' : 'LibreSDR idle'));
    setStyle('libre-badge', 'background', !L.reachable ? '#b91c1c'
      : L.modulator_running ? '#16a34a' : '#3a4a63');
  }

  setText('s-ts', (cfg.ts_bitrate/1e6).toFixed(3) + ' Mb/s' + (AT ? ' (ATSC 3.0)' : IQ ? ' (DVB-S2 from the ROCK)' : ''));
  setText('s-want', IQ ? (cfg.ts_bitrate/1e6).toFixed(3) + ' Mb/s'
    : (L.ts_bitrate ? (L.ts_bitrate/1e6).toFixed(3) + ' Mb/s' : '—'));
  setText('s-under', IQ ? '—' : (L.underflows === null || L.underflows === undefined) ? '—' : L.underflows);
  setStyle('s-under', 'color', (!IQ && L.underflows) ? '#f87171' : '#4ade80');
  setText('s-up', cfg.transmitting ? cfg.uptime + ' s' : '—');

  const h = cfg.hdmi || {};
  setText('hdmi-info', h.width ? `HDMI in: ${h.width}×${h.height}` : 'HDMI in: nothing detected');

  // Programme bus: red = on air, blue = what starts at key-up.
  const SW = cfg.switcher, onAir = !!(cfg.transmitting && SW);
  const pgm = onAir ? SW.on : (cfg.config.source.program ||
              (cfg.config.source.kind === 'camera' ? 'cam' : 'med'));
  for (const b of ['cam', 'med'])
    setClass('pgm-' + b, 'btn btn-lg flex-fill ' +
      (b === pgm ? (onAir ? 'btn-danger' : 'btn-primary') : 'btn-outline-light'));
  if (onAir) {
    let t = 'ON AIR: ' + (SW.on === 'cam' ? 'Camera' : 'Media');
    if (SW.camera === 'bars') t += ' · no HDMI signal — Camera shows colour bars';
    if (SW.camera === 'unstable') t += ' · HDMI signal UNSTABLE — Camera shows colour bars; check the lead or restart the source';
    if ((SW.media_state || '').startsWith('error')) t += ' · media ' + SW.media_state;
    setText('pgm-info', t); setStyle('pgm-info', 'color', '#f87171');
  } else {
    const cam = SW && SW.camera === 'unstable' ? ' · HDMI signal UNSTABLE: check the lead or restart the source'
              : SW && SW.camera === 'bars' ? ' · no HDMI signal' : '';
    setText('pgm-info', (cfg.transmitting ? 'Single-source mode' : 'Off air — starts on ' +
      (pgm === 'cam' ? 'Camera' : 'Media')) + cam);
    setStyle('pgm-info', 'color', (SW && SW.camera === 'unstable') ? '#f59e0b' : '#9fb3d1');
  }
  showMedia();

  // In switcher mode the programme follows the HDMI input, as the camera does.
  const isCam = cfg.use_switcher || cfg.config.source.kind === 'camera';
  setStyle('camera-format', 'display', isCam ? '' : 'none');
  setStyle('media-format', 'display', isCam ? 'none' : '');
  if (isCam) {
    const hf = cfg.hdmi || {};
    setText('camera-format-value', hf.width ? hf.width + '×' + hf.height : 'nothing detected');
  }

  const LP = cfg.libre_patch || {};
  // Buffer: how far ahead of need the pictures are sent.
  const B = cfg.buffer;
  drawBuffer(B, Number((cfg.config.encoder || {}).slack) || 0.6);
  setStyle('buffer-line', 'display', B ? 'block' : 'none');
  if (B) {
    const lo = B.min_60s ?? B.slack;
    const tr = cfg.switcher && cfg.switcher.trim ? ' · trimming −' + cfg.switcher.trim + '%' : '';
    setText('buffer-line', 'Buffer: ' + B.slack.toFixed(2) + ' s' + tr + '  (lowest in the last minute ' +
      lo.toFixed(2) + ' s' + (B.late ? ', ' + B.late + ' late frames since key-up' : '') + ')');
    setStyle('buffer-line', 'color', lo <= 0 ? '#f87171' : lo < 0.5 ? '#fbbf24' : '#4ade80');
  }
  setStyle('libre-patch', 'display', IQ ? 'none' : '');
  setStyle('libre-check', 'display', IQ ? 'none' : '');
  setText('libre-patch', 'LibreSDR script: ' + (LP.detail || '—'));
  setStyle('libre-patch', 'color', {ok: '#4ade80', rebooting: '#e8a33d', pending: '#e8a33d',
                                    unknown: '#9fb3d1'}[LP.state] || '#f87171');
  const N = cfg.nit || {};
  setText('i-nit-status', AT
    ? 'Not sent in ATSC 3.0 mode: the NIT, network ID and LCN are DVB tables an ATSC 3.0 receiver ignores. Names, IDs and PIDs still apply.'
    : 'Last build: ' + (N.detail || '—'));
  setStyle('i-nit-status', 'color', (!AT && N.ok) ? '#4ade80' : '#9fb3d1');

  const srw = document.getElementById('sr-warning'), hide = IQ || cfg.config.modulation.symbol_rate_ks <= 2000;
  if (srw.hidden !== hide) srw.hidden = hide;

  if (firstLoad) {
    const m = cfg.config.modulation, e = cfg.config.encoder;
    fillIdent(cfg.config.identity, cfg.config);
    fillPa(cfg.config);
    fillAdc(cfg.config);
    fillMod(cfg.config, cfg.mode);
    document.getElementById('e-format').value = e.width + 'x' + e.height;
    document.getElementById('e-fps').value = e.fps;
    document.getElementById('e-audio').checked = e.audio;
    document.getElementById('e-abr').value = e.audio_bitrate;
    document.getElementById('e-afmt').value = e.audio_format || 'stereo';
    document.getElementById('e-psize').value = e.programme_size || 'auto';
    PRESETS = cfg.tweaks.presets; TESTED = cfg.tweaks.tested;
    showTested();
    fillTweaks(e);
    firstLoad = false;
  }
}
poll();
// Buffer bar and two-minute history. Drawn here in the browser from the
// once-a-second reading the text line uses: no cost on the ROCK.
const bufHist = [];
function drawBuffer(B, target) {
  const g = document.getElementById('buffer-graph');
  g.style.display = B ? 'block' : 'none';
  if (!B) { bufHist.length = 0; return; }
  const lo = B.min_60s ?? B.slack, top = target * 1.15;
  const frac = v => Math.max(0, Math.min(1, v / top));
  const col = v => v <= 0 ? '#f87171' : v < target * 0.5 ? '#fbbf24' : '#4ade80';
  const step = top <= 0.5 ? 0.1 : top <= 1.2 ? 0.2 : 0.5;              // a round scale
  const fill = document.getElementById('bb-fill');
  fill.style.width = (frac(B.slack) * 100) + '%';
  fill.style.background = col(B.slack);
  document.getElementById('bb-min').style.left = (frac(lo) * 100) + '%';
  // The bar's scale: seconds of time in hand, the slack setting marked.
  const sc = document.getElementById('bb-scale');
  if (sc.dataset.top !== String(top)) {
    sc.dataset.top = String(top);
    let h = '';
    for (let v = 0; v <= top + 1e-9; v += step) {
      const pc = frac(v) * 100, align = pc < 3 ? '0' : pc > 97 ? '-100%' : '-50%';
      h += `<span style="position:absolute;left:${pc}%;transform:translateX(${align})">${v.toFixed(1)}${v === 0 ? ' s' : ''}</span>`;
    }
    const tp = frac(target) * 100;
    h += `<span style="position:absolute;left:${tp}%;top:-17px;height:15px;border-left:2px dashed #e0e0e0" title="the slack setting"></span>`;
    sc.innerHTML = h;
  }
  // The history: one bar per reading, the last two minutes, with its own axes.
  bufHist.push(B.slack); if (bufHist.length > 60) bufHist.shift();
  const dpr = devicePixelRatio, c = document.getElementById('bb-hist'),
        W = c.clientWidth * dpr, H = 150 * dpr, x = c.getContext('2d');
  if (c.width !== W) c.width = W;
  if (c.height !== H) c.height = H;
  const L = 34 * dpr, Bm = 14 * dpr, T = 4 * dpr;                       // margins for the labels
  const bottom = -target * 0.35;                                         // room below zero for late frames
  const Y = v => T + (top - Math.max(bottom, Math.min(top, v))) / (top - bottom) * (H - T - Bm);
  x.clearRect(0, 0, W, H);
  // The under-run zone: below zero, a picture arrives after it is needed.
  x.fillStyle = 'rgba(185, 28, 28, 0.22)';
  x.fillRect(L, Y(0), W - L, Y(bottom) - Y(0));
  x.font = (10 * dpr) + 'px system-ui'; x.fillStyle = '#9fb3d1'; x.textBaseline = 'middle';
  x.textAlign = 'right';
  for (let v = 0; v <= top + 1e-9; v += step) {                          // seconds axis
    x.fillText(v.toFixed(1), L - 4 * dpr, Y(v));
    x.strokeStyle = v === 0 ? '#b91c1c' : '#1f2b44'; x.lineWidth = dpr;
    x.beginPath(); x.moveTo(L, Y(v)); x.lineTo(W, Y(v)); x.stroke();
  }
  x.fillStyle = '#f87171'; x.fillText('late', L - 4 * dpr, Y(bottom * 0.5)); x.fillStyle = '#9fb3d1';
  x.setLineDash([4 * dpr, 4 * dpr]); x.strokeStyle = '#e0e0e0';          // the slack setting
  x.beginPath(); x.moveTo(L, Y(target)); x.lineTo(W, Y(target)); x.stroke(); x.setLineDash([]);
  x.textBaseline = 'bottom';                                             // time axis
  x.textAlign = 'left'; x.fillText('2 min ago', L, H);
  x.textAlign = 'center'; x.fillText('1 min', L + (W - L) / 2, H);
  x.textAlign = 'right'; x.fillText('now', W - 2 * dpr, H);
  const w = (W - L) / 60;
  bufHist.forEach((v, i) => {
    const X = W - (bufHist.length - i) * w, y0 = Y(0), y1 = Y(v);
    x.fillStyle = col(v); x.fillRect(X + w * 0.15, Math.min(y0, y1), w * 0.7, Math.max(1, Math.abs(y1 - y0)));
  });
}

setInterval(poll, 2000);
api('GET', '/api/update/status').then(renderUpdate);
</script>
</body></html>
"""


MEDIA_PAGE = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lynx-Tx - Media</title>
<link href="/static/bootstrap.min.css" rel="stylesheet">
<style>
  body { background: #1a1a2e; color: #e0e0e0; }
  .card { background: #16213e; border: 1px solid #0f3460; }
  .card-header { background: #0f3460; color: #fff; font-weight: 600; }
  .table { --bs-table-bg: transparent; --bs-table-color: #e0e0e0; }
  .text-muted { color: #9fb3d1 !important; }
  .mono { font-family: monospace; }
  .ok { color: #4ade80; } .warn { color: #e8a33d; }
  #drop { border: 2px dashed #3a4a63; border-radius: 8px; padding: 1.5em;
          text-align: center; color: #9fb3d1; cursor: pointer; }
  #drop.over { border-color: #4ade80; color: #e0e0e0; }
  .progress { background: #0f3460; height: 1.2em; }
</style>
</head><body>
<div class="container-fluid py-3">

  <div class="d-flex flex-wrap align-items-center gap-2 mb-3">
    <h4 class="mb-0 me-3">&#x1F4C1; Lynx-Tx &mdash; Media</h4>
    %%NAV%%
    <span class="ms-auto text-muted small" id="disk">&mdash;</span>
  </div>

  <div class="card mb-3">
    <div class="card-header">&#x2B06;&#xFE0F; Upload</div>
    <div class="card-body">
      <div id="drop" onclick="document.getElementById('pick').click()">
        Drop videos or stills here, or click to choose.<br>
        <span class="small">Large masters are fine &mdash; they stream straight to disk.</span>
      </div>
      <input type="file" id="pick" multiple hidden
             accept=".mp4,.mov,.mkv,.ts,.m4v,.png,.jpg,.jpeg,.bmp">
      <div id="uploads" class="mt-2"></div>
      <div class="text-muted small mt-2">
        House standard for anything going on air: <b>3840&times;2160 at 25 fps,
        standard range (Rec.709)</b>. Files that differ are marked below &mdash;
        they will still play, but a different frame rate judders and HDR
        looks flat on most receivers.
      </div>
    </div>
  </div>

  <div class="card">
    <div class="card-header">&#x1F39E;&#xFE0F; Library</div>
    <div class="card-body">
      <div class="table-responsive">
        <table class="table table-sm align-middle mb-0">
          <thead><tr class="text-muted small">
            <th>File</th><th>Picture</th><th>Rate</th><th>Codec</th>
            <th>Range</th><th>Audio</th><th>Length</th><th>Size</th><th></th>
          </tr></thead>
          <tbody id="lib"><tr><td colspan="9" class="text-muted">Loading&hellip;</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
</div>

<script>
function gb(b) { return (b / 1e9).toFixed(b >= 1e10 ? 0 : 1) + ' GB'; }
function hms(t) {
  if (!t) return '&mdash;';
  t = Math.round(t);
  const h = Math.floor(t / 3600), m = Math.floor(t % 3600 / 60), s = t % 60;
  return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(s).padStart(2, '0');
}
function esc(x) { const d = document.createElement('div'); d.textContent = x; return d.innerHTML; }

async function load() {
  const r = await fetch('/api/media'); const j = await r.json();
  document.getElementById('disk').textContent =
    gb(j.free) + ' free of ' + gb(j.total);
  const rows = j.files.map(f => {
    const i = f.info || {};
    const onAir = f.name === j.on_air;
    if (!i.ok) {
      return `<tr><td class="mono">${esc(f.name)}</td>
        <td colspan="6" class="warn">Could not read this file</td>
        <td>${gb(f.size)}</td><td>${delBtn(f.name, onAir)}</td></tr>`;
    }
    const is4k = i.width === 3840 && i.height === 2160;
    const still = f.kind === 'still';
    const rateOk = still || Math.abs(i.fps - 25) < 0.01;
    return `<tr>
      <td class="mono">${still ? '&#x1F5BC;&#xFE0F;' : '&#x1F3AC;'} ${esc(f.name)}
        ${onAir ? '<span class="badge bg-danger ms-1">ON AIR</span>' : ''}</td>
      <td class="${is4k ? 'ok' : 'warn'}">${i.width}&times;${i.height}</td>
      <td class="${rateOk ? 'ok' : 'warn'}">${still ? 'still' : i.fps + ' fps'}</td>
      <td>${esc(i.codec)}${still ? '' : ' ' + i.bits + '-bit'}</td>
      <td class="${i.hdr ? 'warn' : 'ok'}">${i.hdr ? 'HDR ' + i.hdr : 'SDR'}</td>
      <td>${esc(i.audio || (still ? '&mdash;' : 'none'))}</td>
      <td>${still ? '&mdash;' : hms(i.duration)}</td>
      <td>${gb(f.size)}</td>
      <td>${delBtn(f.name, onAir)}</td></tr>`;
  });
  document.getElementById('lib').innerHTML = rows.join('') ||
    '<tr><td colspan="9" class="text-muted">No media yet.</td></tr>';
}

function delBtn(name, onAir) {
  return onAir ? '' :
    `<button class="btn btn-sm btn-outline-danger"
       onclick="del('${encodeURIComponent(name)}')">Delete</button>`;
}

async function del(enc) {
  const name = decodeURIComponent(enc);
  if (!confirm('Delete ' + name + '? This cannot be undone.')) return;
  const r = await fetch('/api/media/' + enc, {method: 'DELETE'});
  if (!r.ok) alert((await r.json()).detail || 'Not deleted');
  load();
}

function upload(file) {
  return new Promise(resolve => {
    const box = document.createElement('div');
    box.className = 'mb-2';
    box.innerHTML = `<div class="small mono">${esc(file.name)} &mdash;
        <span class="pct">0%</span></div>
      <div class="progress"><div class="progress-bar bg-success" style="width:0%"></div></div>`;
    document.getElementById('uploads').appendChild(box);
    const bar = box.querySelector('.progress-bar'), pct = box.querySelector('.pct');
    const x = new XMLHttpRequest();
    x.open('PUT', '/api/media/upload?name=' + encodeURIComponent(file.name));
    x.upload.onprogress = e => {
      if (!e.lengthComputable) return;
      const p = Math.floor(e.loaded / e.total * 100);
      bar.style.width = p + '%'; pct.textContent = p + '%';
    };
    x.onload = () => {
      if (x.status === 200) { pct.textContent = 'done'; }
      else {
        let msg = 'failed';
        try { msg = JSON.parse(x.responseText).detail || msg; } catch (e) {}
        pct.textContent = msg; bar.classList.replace('bg-success', 'bg-danger');
      }
      load(); resolve();
    };
    x.onerror = () => { pct.textContent = 'connection lost';
      bar.classList.replace('bg-success', 'bg-danger'); resolve(); };
    x.send(file);
  });
}

async function uploadAll(files) {
  for (const f of files) await upload(f);   // one at a time, so the disk is not fighting itself
}

const drop = document.getElementById('drop');
drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('over'); });
drop.addEventListener('dragleave', () => drop.classList.remove('over'));
drop.addEventListener('drop', e => { e.preventDefault(); drop.classList.remove('over');
  uploadAll([...e.dataTransfer.files]); });
document.getElementById('pick').addEventListener('change', e => uploadAll([...e.target.files]));
load();
</script>
</body></html>
"""

@app.get("/api/media")
def api_media():
    """Every playable file, with what it actually contains."""
    files = []
    if MEDIA_DIR.exists():
        for p in sorted(MEDIA_DIR.iterdir()):
            ext = p.suffix.lower()
            if not p.is_file() or ext not in VIDEO_EXT | STILL_EXT:
                continue
            files.append({"name": p.name, "size": p.stat().st_size,
                          "kind": "still" if ext in STILL_EXT else "video",
                          "info": probe_media(p)})
    du = shutil.disk_usage(MEDIA_DIR if MEDIA_DIR.exists() else "/")
    return {"files": files, "free": du.free, "total": du.total,
            "on_air": _on_air_file()}


@app.put("/api/media/upload")
async def api_media_upload(request: Request, name: str):
    """Stream a file straight to disk.

    The body is the file itself, not a form, so a 6 GB master needs no
    extra library and never sits in memory. Written beside the real name
    and renamed at the end, so a half-finished upload can never be put
    on air.
    """
    n = _media_name(name)
    if n == _on_air_file():
        raise HTTPException(409, "that file is on air - stop or change source first")
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    length = int(request.headers.get("content-length") or 0)
    free = shutil.disk_usage(MEDIA_DIR).free
    if length and length > free - 1_000_000_000:
        raise HTTPException(507, "not enough disk space (keeping 1 GB spare)")
    part = MEDIA_DIR / f".{n}.part"
    written = 0
    try:
        with open(part, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
                written += len(chunk)
        if length and written != length:
            raise HTTPException(400, "upload incomplete")
        os.replace(part, MEDIA_DIR / n)
    finally:
        if part.exists():
            part.unlink()
    print(f"[media] uploaded {n} ({written} bytes)")
    if Path(n).suffix.lower() in STILL_EXT:
        from starlette.concurrency import run_in_threadpool
        done = await run_in_threadpool(fit_still, MEDIA_DIR / n)
        if done:
            print(f"[media] {n}: {done}")
    return {"success": True, "name": n, "size": written}


@app.delete("/api/media/{name}")
def api_media_delete(name: str):
    n = _media_name(name)
    # On air only if the Media input is the one taken: a clip loaded in the
    # background while Camera is on air may go (GB3OO, 11 Dec 2026). When
    # the mixer cannot be asked, the cautious answer as before.
    on_air = _on_air_file()
    if tx_running() and mixer_running():
        st = switcher_call("GET", "/status")
        if st is not None:
            on_air = (st.get("media") or "") if st.get("on") == "med" else ""
    if n == on_air:
        raise HTTPException(409, "that file is on air - take Camera or load another clip first")
    p = MEDIA_DIR / n
    if not p.exists():
        raise HTTPException(404, "no such file")
    p.unlink()
    print(f"[media] deleted {n}")
    return {"success": True}


# -- The pages' navigation ------------------------------------------------------
# One row of buttons along the top of every page (Justin, 15 Dec 2026): add a
# page here and it appears on all of them.
NAV_PAGES = [("tx", "/", "&#x1F4E1; Transmitter"),
             ("lynxfax", "/lynxfax", "&#x1F4FA; LynxFax"),
             ("media", "/media", "&#x1F4C1; Media"),
             ("monitor", "/monitor", "&#x1F4C8; TX monitor")]


def nav(active: str) -> str:
    return "<span class=\"btn-group btn-group-sm me-2\" role=\"group\">" + "".join(
        f'<a href="{href}" class="btn btn-sm {"btn-light" if key == active else "btn-outline-light"}">{label}</a>'
        for key, href, label in NAV_PAGES) + "</span>"


def page_view(html: str, active: str, view: str = "") -> str:
    return html.replace("%%NAV%%", nav(active)).replace("%%VIEW%%", view)


@app.get("/media", response_class=HTMLResponse)
def media_page():
    return page_view(MEDIA_PAGE, "media")


# The TX monitor: a live spectrum from the LibreSDR's own receiver
# (tx_monitor.py, beside this file). Optional - Lynx-Tx runs without it.
try:
    import tx_monitor
    def _save_monitor(on: bool) -> None:
        config.setdefault("monitor", {})["enabled"] = on
        save_config(config)
    def _monitor_config() -> dict:
        # Watch the SDR that is actually transmitting (the one chosen on the
        # Transmit card, a PlutoSky as readily as a LibreSDR), unless a
        # separate receiver is configured under monitor.uri.
        mon = dict(config.get("monitor") or {})
        mon["uri"] = mon.get("uri") or sdr_uri()
        return {**config, "monitor": mon,
                "libre": {**config["libre"], "host": libre_host()}}
    tx_monitor.install(app, _monitor_config, _save_monitor)
except Exception as e:
    print(f"[monitor] not available: {e}")


@app.get("/", response_class=HTMLResponse)
def page():
    return page_view(PAGE, "tx")


@app.get("/lynxfax", response_class=HTMLResponse)
def page_lynxfax():
    """The LynxFax cards: the same page, showing only them."""
    return page_view(PAGE, "lynxfax", "v-lynxfax")


if __name__ == "__main__":
    print("=== Lynx-Tx ===")
    print(f"    config: {CONFIG_PATH}")
    print(f"    media:  {MEDIA_DIR}")
    print(f"    LibreSDR: {libre_host()}")
    threading.Thread(target=libre_patch_watch, daemon=True).start()
    threading.Thread(target=sdr_scan_watch, daemon=True).start()
    threading.Thread(target=sdr_ref_watch, daemon=True).start()
    threading.Thread(target=mixer_watch, daemon=True).start()
    threading.Thread(target=tx_alarm_watch, daemon=True).start()
    threading.Thread(target=resume_tx_watch, daemon=True).start()
    threading.Thread(target=pa_watch, daemon=True).start()
    threading.Thread(target=drive_loop, daemon=True).start()
    threading.Thread(target=epg_watch, daemon=True).start()
    lynxfax_rate_env()          # before any LynxFax tool runs: every download paced
    threading.Thread(target=logbook_watch, daemon=True).start()
    threading.Thread(target=tropospot_watch, daemon=True).start()
    threading.Thread(target=website_watch, daemon=True).start()
    threading.Thread(target=wiki_watch, daemon=True).start()
    threading.Thread(target=mic_watch, daemon=True).start()
    threading.Thread(target=weather_watch, daemon=True).start()
    threading.Thread(target=powercuts_watch, daemon=True).start()
    threading.Thread(target=roads_watch, daemon=True).start()
    threading.Thread(target=media_guide_watch, daemon=True).start()
    feed = lambda: "tx" if tx_running() else ("dry" if dry_running() else "")
    sid = lambda: config["identity"]["service_id"]
    five_one = lambda: config["encoder"].get("audio_format") == "5.1"
    threading.Thread(target=streamout.rtmp.watch, daemon=True, args=(
        lambda: config.get("stream"), feed, sid, five_one)).start()
    threading.Thread(target=streamout.srt.watch, daemon=True, args=(
        lambda: config.get("srt"), feed, sid, five_one)).start()
    threading.Thread(target=stream_feed_watch, daemon=True).start()
    threading.Thread(target=fit_library, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=8080, log_level="warning")
