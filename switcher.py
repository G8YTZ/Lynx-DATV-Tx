#!/usr/bin/env python3
"""Lynx-Tx switcher - an ATEM-style programme bus: Camera | Media.

One encoder that never stops. Both inputs run all the time and the cut is
made in front of the encoder, like a vision mixer:

  camera   : HDMI (NV16, the camera's own 4:2:2)   -> intervideosink "cam"
             no HDMI signal -> colour bars instead, and it keeps trying
  media    : a media PLAYER - video (hardware decode, straight to NV16,
             looped) or a still (decoded once, frozen) -> intervideosink "med"
             The clip can be changed while running, on air or not.
  programme: intervideosrc "cam" -+
             intervideosrc "med" -+-> input-selector -> RE-STAMP -> encoder -> mux -> stdout

The two inputs tick at slightly different phases, so a cut can make the
next frame earlier than the last, and the remux downstream patches that
badly ("non-monotonous DTS", "TS is invalid"). So straight after the
selector each buffer keeps its OWN timestamp - from the pipeline's single
clock, so picture and sound stay in sync - and is only nudged forward when
it would otherwise go backwards. (An earlier version re-stamped by counting
frames and samples: anything lost at a cut became permanent, and the sound
drifted further out with every cut.)

Sound is not switched at all: both inputs go into a MIXER with the off-air
one muted, so there is one continuous sound track on the pipeline clock and
a cut only changes which input is muted. Switching sound buffers left tiny
gaps at every cut, which the AAC encoder absorbed by its own count until it
lost lip sync.

BITRATE TRIM - a closed loop on the buffer. The hardware encoder follows
its target well on most pictures but overshoots for seconds when a scene
suddenly gets hard, draining the stream's slack (measured live by
tsbuffer.py into /tmp/lynx-buffer.json). Every half-second the switcher
reads that slack: below half of --slack it cuts the encoder's target 10%
(20% below a quarter), at most once a second, to a floor of half; above 85%
of --slack it eases back 5% every 3 s. Fast down, slow up - attack and release - so it never hunts.
With no reading for 5 s it drifts back to normal.

Control (Lynx-Tx calls these; the page at / is for stand-alone use):
  POST /take?src=cam|med        a clean cut
  POST /load?file=<name>        play <name> from --media-dir in the Media player
  POST /keyframe                a keyframe now (Lynx-Tx asks at every key-up)
  GET  /status                  JSON: on air, media, camera state
  GET  /chat                    JSON: the chat room, last messages, hidden senders
  POST /chat?room=<stream>      show that BATC stream's chat on the programme ("" = off)
  POST /chat/hide?name=<who>    hide (or /chat/show: show again) one sender's messages

  python3 switcher.py --media-dir /srv/lynxdeck/media --media Ayo4k.mp4 [--out f.ts] [--sim]
"""
import argparse
import json
import socket
import re
import shlex
import shutil
import hashlib
import os
import signal
import subprocess
import sys
import threading
from collections import deque
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("GstController", "1.0")
from gi.repository import GLib, Gst, GstController, GstVideo  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--media-dir", default="/srv/lynxdeck/media")
ap.add_argument("--media", default="", help="clip to load at start (name in --media-dir)")
ap.add_argument("--start", choices=("cam", "med"), default="cam")
ap.add_argument("--out", default="", help="file; default is stdout")
ap.add_argument("--udp", default="",
                help="HOST:PORT - send the programme there instead of stdout. Lynx-Tx runs the "
                     "mixer this way all the time, so TX On/Off never re-opens HDMI in")
ap.add_argument("--seconds", type=int, default=0)
ap.add_argument("--bps", type=int, default=3_800_000)
ap.add_argument("--gop", type=int, default=25)
ap.add_argument("--qp-floor", type=int, default=34,
                help="finest QP the encoder may use (its floor when the picture is easy); "
                     "lower = sharper still detail, bigger keyframes")
ap.add_argument("--audio-bitrate", type=int, default=192000)
ap.add_argument("--hdmi-map", default="0,1,3,2,4,5",
                help="5.1 mode: the HDMI capture slot for each of FL FR FC LFE SL SR "
                     "while the source sends 5.1")
ap.add_argument("--hdmi-map-stereo", default="0,1",
                help="5.1 mode: the HDMI capture slots for FL FR while the source sends stereo")
ap.add_argument("--audio-bitrate-stereo", type=int, default=192000,
                help="5.1 mode: the AC-3 2.0 rate, sent while a stereo source is on air")
ap.add_argument("--hdmi-sound-delay-ms", type=int, default=0,
                help="lip sync for the HDMI input: added to the measured camera latency")
ap.add_argument("--video-bonus-stereo", type=int, default=0,
                help="5.1 mode: b/s added to the encoder's target while AC-3 2.0 is on air "
                     "(the channel the 5.1 sound no longer takes)")
ap.add_argument("--rc-bonus-stereo", type=int, default=0,
                help="5.1 mode: b/s added to the rate controller's channel while AC-3 2.0 is on air")
ap.add_argument("--audio-format", choices=("stereo", "5.1"), default="stereo",
                help="stereo: AAC, as always; 5.1: AC-3 (Dolby Digital), six channels")
ap.add_argument("--width", type=int, default=3840)
ap.add_argument("--height", type=int, default=2160)
ap.add_argument("--video-device", default="/dev/video0")
ap.add_argument("--audio-device", default="hw:CARD=rockchiphdmiin,DEV=0")
ap.add_argument("--rx2m-device", default="",
                help="the 2m receivers: ALSA capture device mixed into the programme sound (empty: none)")
ap.add_argument("--rx2m-channel", choices=("stereo", "left", "right", "both"), default="stereo",
                help="stereo: two receivers, left on left, right on right; left/right/both: one (mono) receiver there")
ap.add_argument("--rx2m-band", choices=("speech", "wide"), default="speech",
                help="the analogue input's bandwidth: speech 250 Hz to 4 kHz (2m receivers), "
                     "wide 20 Hz to 15 kHz (announcements)")
ap.add_argument("--rx2m-gain-db", type=float, default=0.0, help="digital trim on the 2m input, dB")
ap.add_argument("--rx2m-gate-db", type=float, default=-50.0,
                help="noise gate: each side mutes below this peak level, dBFS (-96: no gate)")
ap.add_argument("--rx2m-amixer", default="[]",
                help='JSON list of extra "amixer -c CARD" commands for the 2m input, run at each start')
ap.add_argument("--port", type=int, default=8090)
ap.add_argument("--syslog", default="", help="syslog server for this log (host or host:port)")
ap.add_argument("--callsign", default="",
                help="named in the HDMI input's EDID and the network announcement")
ap.add_argument("--cam-scale", choices=("cpu", "vpu"), default="cpu",
                help="a camera of another size than the programme: scaled by the processor, "
                     "or through the video engine (H.264 there and back, its decoder scaling)")
ap.add_argument("--sim", action="store_true", help="software stand-ins, any machine")
ap.add_argument("--fallback", choices=("slate", "bars"), default="slate",
                help="the picture with no HDMI pictures: the Lynx Tx slate (valves warming up) or colour bars")
ap.add_argument("--fallback-image", default="",
                help="shown on the Camera input with no HDMI signal (name in --media-dir); bars if missing")
ap.add_argument("--slack", type=float, default=0.6,
                help="the stream's slack in seconds (ffmpeg -max_delay); the trim scales with it")
ap.add_argument("--rc", choices=("cbr", "buffer", "hybrid"), default="cbr",
                help="cbr: the encoder's own rate control; buffer: frame-by-frame QP (ratectl.py); "
                     "hybrid: the encoder's rate control, with ratectl.py raising its QP floor")
ap.add_argument("--rc-rate", type=float, default=0,
                help="with --rc buffer/hybrid: the picture's real channel rate, b/s "
                     "(what sound and tables leave); default: --bps")
ap.add_argument("--rc-target", type=float, default=0.3,
                help="with --rc buffer/hybrid: how full (fraction of the slack) the controller "
                     "lets the buffer sit before it coarsens - lower reacts earlier")
ap.add_argument("--look", type=float, default=0.5,
                help="with --rc buffer/hybrid: look-ahead delay in seconds (0 = react only)")
ap.add_argument("--buffer-json", default="/tmp/lynx-buffer.json",
                help="the buffer monitor's live reading, for the bitrate trim")
ap.add_argument("--chat-room", default="",
                help="BATC stream whose chat shows on the programme, as bubbles (empty: none)")
ap.add_argument("--chat-hidden", default="/tmp/lynx-chat-hidden.json",
                help="the keeper's list of hidden chat senders")
ap.add_argument("--no-frame-store", action="store_true",
                help="take the latest HDMI picture on each tick, as before 29 Dec 2026")
a = ap.parse_args()
import frame_store
import gst_align
import hdmi_smooth
import lynx_syslog
try:
    lynx_syslog.configure(a.syslog, "lynx-mixer")
except ValueError:
    pass

STILL_EXT = {".png", ".jpg", ".jpeg", ".bmp"}


_routine_sent = {}


def log(*x, routine=None, notable=False):
    """routine: a key for a line repeated every few seconds (encoder and
    smoothness figures). Those stay in the local log; to a syslog server
    only when notable, or every 10 minutes as a sign of life (18 Dec 2026:
    the mixer was chatty there)."""
    print("[switcher]", *x, file=sys.stderr, flush=True)
    if routine:
        now = time.monotonic()
        if not notable and now - _routine_sent.get(routine, -1e9) < 600:
            return
        _routine_sent[routine] = now
    lynx_syslog.send(" ".join(str(v) for v in x))


Gst.init(None)
gst_align.align(log=log)        # before any picture memory is made
FRAME = Gst.SECOND // 25
W, H = a.width, a.height
VCAPS = f"video/x-raw,format=NV16,width={W},height={H},framerate=25/1"
# The sound bus. In 5.1 every source is converted to six channels on the
# way in (FL FR FC LFE SL SR, mask 0xc0f: side surrounds, the 5.1 layout the
# AC-3 encoder expects): stereo sources (the camera's HDMI
# sound, a stereo clip) land on front left and right only (UP2), a 5.1
# clip keeps all six. In stereo, a 5.1 clip is folded down as before.
if a.audio_format == "5.1":
    ACAPS = ("audio/x-raw,format=S16LE,layout=interleaved,rate=48000,channels=6,"
             "channel-mask=(bitmask)0xc0f")
    AENC = f"avenc_ac3 bitrate={a.audio_bitrate} ! ac3parse"
    # A stereo (or mono) source onto front left and right only. audioconvert
    # left to itself spreads two channels over all six (fronts -6 dB, centre
    # -3, surrounds -9: a fake 5.1, with sound from the centre speaker on a
    # stereo programme; Justin, 8 Dec 2026). The matrix's rows are the six
    # outputs in mask order (FL FR FC LFE SL SR), its columns L and R.
    _z, _o = "(float)0.0", "(float)1.0"
    _mm = ",".join([f"<{_o},{_z}>", f"<{_z},{_o}>"] + [f"<{_z},{_z}>"] * 4)
    UP2 = ("audioconvert ! audio/x-raw,channels=2,channel-mask=(bitmask)0x3 ! "
           f'audioconvert mix-matrix="<{_mm}>" ! ')
    # Sent as broadcasters do (G8YTZ, 14 Dec 2026): AC-3 2.0 while a stereo
    # source is on air, AC-3 5.1 while a surround one is, so a viewer's set
    # shows and plays what the programme really is, and 2.0 needs fewer bits.
    # The AC-3 encoder will not change its channels mid-stream, so two run
    # side by side on the same mix and a switch picks one; AC-3 frames stand
    # alone, so the switch is clean. 2.0 is the six-channel bus's front left
    # and right (where stereo sources sit), nothing folded in.
    _f2 = ",".join("<" + ",".join(_o if r == c else _z for c in range(6)) + ">" for r in range(2))
    AOUT = ("tee name=atee "
            f"atee. ! queue ! audioconvert ! avenc_ac3 bitrate={a.audio_bitrate} ! ac3parse ! "
            "queue leaky=downstream max-size-time=1000000000 ! asel.sink_0 "
            f'atee. ! queue ! audioconvert mix-matrix="<{_f2}>" ! '
            "audio/x-raw,channels=2,channel-mask=(bitmask)0x3 ! audioconvert ! "
            f"avenc_ac3 bitrate={a.audio_bitrate_stereo} ! ac3parse ! "
            "queue leaky=downstream max-size-time=1000000000 ! asel.sink_1 "
            # sync-streams false: the unused encoder's frames are dropped at
            # once, never held to keep step: held, its queue filled, the tee
            # feeding both encoders blocked and the muxer stalled for sound
            # (suspected, Orange Pi, 14 Dec 2026)
            f"input-selector name=asel sync-streams=false ! {{Q}} ! mux. ")
else:
    ACAPS = "audio/x-raw,format=S16LE,layout=interleaved,rate=48000,channels=2"
    AENC = f"avenc_aac bitrate={a.audio_bitrate} ! aacparse"
    UP2 = "audioconvert ! "
    AOUT = None
Q = "queue max-size-time=3000000000 max-size-bytes=0 max-size-buffers=0"
# The 2m receivers (Justin, 20 Dec 2026): an analogue input mixed into the
# programme's own sound, always heard (left receiver on the left, right on
# the right). Its own capture pipeline (rx_desc) hands the sound over as the
# inputs' sound is (on_audio) to a third pad of the programme mixer, fed with
# silence whenever the input is not, so a capture that fails costs only the
# 2m sound, never the programme.
# The mixer always has the pad, fed silence while the input is off, so the
# input can be switched on, off or reset while on air (POST /rx2m) without
# rebuilding the programme (Justin, 21 Dec 2026: "Tx takes a nap if any
# setting is changed").
RX = True
rxcfg = {"device": a.rx2m_device, "channel": a.rx2m_channel, "gain_db": a.rx2m_gain_db,
         "gate_db": a.rx2m_gate_db, "amixer": a.rx2m_amixer or "[]", "band": a.rx2m_band}
# The input's bandwidth (Justin, 21 Dec 2026): speech, as his ATEM's 2m
# input, or wide, for announcements.
RX_BANDS = {"speech": (250, 4000), "wide": (20, 15000)}
MEDIA_DIR = Path(a.media_dir)
loop = GLib.MainLoop()
source_ch = {}                               # channels each source carries; 2 if unknown
state = {"on": None, "media": "", "kind": "", "camera": "starting",
         "media_state": "empty", "cuts": 0, "trim": 0}


# ---- inputs -------------------------------------------------------------
def silence():
    return f"audiotestsrc is-live=true wave=silence ! {ACAPS} ! interaudiosink channel=med_a"


def _slate_png():
    """The Lynx Tx slate ("waiting for the valves to warm up", 18 Dec 2026),
    drawn once at the programme size and kept in /tmp; None if it cannot be
    drawn (bars then)."""
    path = Path(f"/tmp/lynx-slate-{W}x{H}-1.png")
    if not path.is_file():
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import slate
            slate.render("LYNX TX", W, H).save(path)
        except Exception as e:
            log(f"fallback: could not draw the slate ({e}): colour bars instead")
            return None
    return str(path)


# Every HDMI picture is used, however late it reaches the hand-over: by
# default a late one is dropped, and the converter told to skip some to catch
# up. The programme takes the latest picture anyway.
CAM_SINK = "channel=cam qos=false max-lateness=-1"

# RGB from HDMI (a Lynx Deck straight in) is copied into ordinary memory
# before it is converted. Converted where it lay it took 36 ms a picture,
# nearly all of it waiting on the HDMI receiver's own memory, which the
# processor reads slowly in small pieces; past 40 ms the driver had nowhere
# to put the next picture and lost it: 12.5 a second on air, each shown twice.
# Measured on an Orange Pi 5 Plus (G8YTZ, 29 Dec 2026): the copy 6 ms, the
# conversion from ordinary memory 4 ms; clock speeds and faster cores made no
# difference. The video hardware takes RGB in 8 ms, but gets HD colours wrong
# (BT.601: its GStreamer element never asks for BT.709) and compresses the
# picture once more.
RGB_IN = ("appsink name=camrgb sync=false async=false emit-signals=true max-buffers=3 drop=false qos=false "
          "enable-last-sample=false wait-on-eos=false "
          "appsrc name=camcopy is-live=true format=time do-timestamp=false block=false "
          "min-latency=40000000 ! videoconvert n-threads=4 ! ")


def copy_rgb(sink, src, last={}):
    """One HDMI picture: copied, and the driver's buffer given straight back.
    From a 1080p50 source only every second one, chosen before the copy: the
    programme is 25 a second, and a Pi 4 shows 25p smoothly only at 50, each
    picture twice. Into a 1080p25 output it managed 17 different pictures a
    second, whatever its player's settings (G8YTZ, 29 Dec 2026)."""
    sample = sink.emit("pull-sample")
    if sample is None:
        return Gst.FlowReturn.EOS
    pts = sample.get_buffer().pts
    if 0 <= pts - last.get("pts", -Gst.SECOND) < 30 * Gst.MSECOND:
        return Gst.FlowReturn.OK
    last["pts"] = pts
    src.set_property("caps", sample.get_caps())      # its size and colours, as the driver says
    return src.emit("push-buffer", sample.get_buffer().copy_deep())


def camera_desc(bars):
    if bars:
        # The fallback with no HDMI signal: the station test card if it is in
        # the media library, else plain 100% bars - either drawn ONCE and held.
        # Redrawing bars at 4K 25 times a second cost most of a core.
        card = MEDIA_DIR / a.fallback_image
        slate = _slate_png() if a.fallback == "slate" and not a.fallback_image else None
        if a.fallback_image and card.is_file():
            q = str(card).replace('"', '\\"')
            still = f'filesrc location="{q}" ! decodebin'
        elif slate:
            still = f'filesrc location="{slate}" ! decodebin'
        else:
            still = "videotestsrc num-buffers=1 pattern=smpte100"
        return (f"{still} ! videoconvert ! videoscale ! "
                f"video/x-raw,format=NV16,width={W},height={H},pixel-aspect-ratio=1/1 ! "
                f"imagefreeze is-live=true ! {VCAPS} ! intervideosink channel=cam "
                f"audiotestsrc is-live=true wave=silence ! {ACAPS} ! {Q} ! interaudiosink channel=cam_a")
    if a.sim:
        return (f"videotestsrc is-live=true pattern=ball ! videoconvert ! videoscale ! {VCAPS} ! "
                f"{Q} ! intervideosink channel=cam audiotestsrc is-live=true freq=440 ! {ACAPS} ! "
                f"{Q} ! interaudiosink channel=cam_a")
    cw, ch = hdmi_size()
    # The picture's format as the input delivers it. An ATEM sends YCbCr
    # 4:2:2 (NV16, what the programme uses: no work); a Raspberry Pi sends
    # RGB (BGR3, a Lynx Deck straight in, 17 Dec 2026: "has no supported
    # format", and the input called the signal unstable). Anything else is
    # converted on the way in, from a copy (RGB_IN).
    fmt = hdmi_format()
    conv = ""
    if fmt != "NV16":
        conv = RGB_IN
        log(f"camera: the source sends {fmt}: copied, and converted to NV16 on the way in")
    if cw and (cw, ch) != (W, H):
        # The programme size is fixed (Programme size: Always 1080 or 4K) and
        # the camera sends another: scale it, as clips are.
        cam = (f"video/x-raw,format={fmt},width={cw},height={ch},framerate=25/1 ! {conv}"
               f"video/x-raw,format=NV16")
        if a.cam_scale == "vpu":
            # No GStreamer element reaches the RGA scaler, but the video
            # decoder's own converter does: H.264 at a high fixed quality
            # into the encoder and straight back out of the decoder at
            # programme size. No processor time; about two frames later.
            scale = (f"mpph264enc rc-mode=fixqp qp-init=16 qp-min=16 qp-max=16 gop=25 ! "
                     f"h264parse ! mppvideodec format=NV16 width={W} height={H} ! videorate ! videoscale")
        else:
            scale = "videoscale n-threads=4 ! videorate"
        log(f"camera {cw}x{ch} scaled to {W}x{H} ({a.cam_scale})")
        return (f"v4l2src device={a.video_device} ! {cam} ! {Q} ! {scale} ! "
                f"{VCAPS},pixel-aspect-ratio=1/1 ! {Q} ! intervideosink {CAM_SINK}")
    src = (f"v4l2src device={a.video_device} ! "
           + (f"video/x-raw,format={fmt},width={W},height={H},framerate=25/1 ! {conv}" if conv else ""))
    return f"{src}{VCAPS} ! {Q} ! intervideosink {CAM_SINK}"


# The HDMI sound runs in a pipeline of its own (17 Dec 2026). In one
# pipeline with the picture, a source sending no sound (a Lynx Deck on a
# still: no audio at all) failed the sound capture ("Input/output error")
# and took the picture down with it: "no frames", colour bars, with a good
# 1080p25 signal locked. The picture must never depend on the sound: with
# none from HDMI the camera's sound is silence, and HDMI is tried again.
def hdmi_sound_desc(live):
    if not live:
        return (f"audiotestsrc is-live=true wave=silence ! {ACAPS} ! {Q} ! "
                f"interaudiosink channel=cam_a")
    if HDMI_CAP8:
        # Raw 8 channels: hdmi_remap (in on_audio) maps them, in step.
        return (f"alsasrc device={a.audio_device} buffer-time=200000 latency-time=10000 ! "
                f"audio/x-raw,format=S32LE,layout=interleaved,rate=48000,channels=8 ! "
                f"{Q} ! interaudiosink channel=cam_a")
    return (f"alsasrc device={a.audio_device} buffer-time=200000 latency-time=10000 ! "
            f"audio/x-raw,rate=48000,channels=2 ! {UP2}audioresample ! {ACAPS} ! {Q} ! "
            f"interaudiosink channel=cam_a")


# ---- 5.1 over HDMI (G8YTZ, 17 Dec 2026) -------------------------------------
# In 5.1 mode the EDID offers 8-channel PCM and a 5.1 speaker layout, the
# input is captured as 8 channels at 32 bits, and the source's own signal
# says which it sends: the receiver counts the audio sub-packets in the
# stream (one for 2-channel, three for 5.1, as the source's infoframe
# declares), read by tools/lynx-hdmirx-audio.sh. AC-3 5.1 or 2.0 follows
# that, never the sound itself. In stereo (AAC) mode the same 8 channels
# are taken and 5.1 is folded down to the pair (18 Dec 2026).
# Needs Radxa's kernel 6.1.84-9-rk2410 or later, or an Armbian vendor
# kernel built from 20 Dec 2026 (the Orange Pi 5 Plus): older drivers set a
# multichannel override that starved the receiver's audio buffer (their fix
# cd3a74e; see docs/rk3588-hdmirx-multichannel.md). With an older kernel,
# stereo. Measured channel by channel through the Tx: FL FR LFE FC RL RR in
# slots 0-5 for 5.1, L R in 0 and 1 for stereo.


# Armbian's vendor kernel (the Orange Pi 5 Plus) took the same fix from
# G8YTZ's pull request, armbian/linux-rockchip#653, merged into
# rk-6.1-rkr7.2 on 19 Dec 2026. Its kernels all say 6.1.172-vendor-rk35xx,
# fixed or not, so the build date tells them apart: every 6.1 vendor
# kernel built from that branch since carries it (the first seen: trunk.181,
# built 24 Dec 2026, git 0717bb9). Their 6.12 kernel does not have it yet.
from kernel_dates import ARMBIAN_FIXED_FROM, armbian_fixed as _armbian_fixed  # noqa: E402,F401


def _fixed_hdmirx_driver() -> bool:
    """Radxa fixed it themselves (cd3a74e, Sep 2026: "fix 5.1-channel audio
    capture", the same change), shipped in kernel 6.1.84-9-rk2410: 5.1
    confirmed on the ROCK with it, 17 Dec 2026. Armbian's vendor kernel
    built since the fix went in (above). Or the Lynx lab build."""
    import platform, re
    m = re.match(r"6\.1\.84-(\d+)-rk2410", platform.release())
    if m and int(m.group(1)) >= 9:
        return True
    if _armbian_fixed(platform.release(), platform.version()):
        return True
    try:
        return Path("/sys/module/rk_hdmirx_lab/parameters/lab_ovr").read_text().strip() == "0"
    except OSError:
        return False


# The HDMI input always takes 8 channels with the fixed driver, whatever
# goes on air (18 Dec 2026): changing the EDID between stereo and 5.1 when
# the Tx's sound mode changed made a Lynx Deck change the sound format on
# the cable, and the ROCK's receiver stayed stuck (colour bars, bits of
# sound) until the cable was pulled. Offered 8 always, a Deck on Automatic
# sends one constant six channels and nothing on the cable ever changes;
# in stereo (AAC) mode the Tx folds 5.1 down to the pair itself.
HDMI_CAP8 = not a.sim and _fixed_hdmirx_driver()
HDMI_8 = a.audio_format == "5.1" and HDMI_CAP8          # the 5.1 bus, as before
# The capture's slots, in GStreamer's order: it reorders them by the
# capture's ALSA labels (FL FR RL RR FC LFE SL SR -> FL FR FC LFE RL RR SL
# SR), so capture slot k is GStreamer channel GST_OF_SLOT[k].
GST_OF_SLOT = (0, 1, 4, 5, 2, 3, 6, 7)
MAP6 = tuple(int(x) for x in a.hdmi_map.split(","))         # FL FR FC LFE SL SR
MAP2 = tuple(int(x) for x in a.hdmi_map_stereo.split(","))  # FL FR
hdmi_snd = {}




HDMIRX_AUDIO = "/usr/local/sbin/lynx-hdmirx-audio"

# ---- Lynx signalling: the programme's sound, told by its source ---------
# A Lynx source (the Deck today; the inputs of the Lynx mixer later) tells
# the Tx what its programme's sound is, at each change and every couple of
# seconds after, while it keeps its HDMI sound format constant (changing
# that knocked the ROCK's receiver over, 17 Dec 2026):
#   POST /sound  {"lynx": 1, "type": "sound", "input": "cam",
#                 "channels": 6 | 2, "src": "Lynx-Deck-GB3JT",
#                 "clip": "...", "ttl": 6}
# It holds for ttl seconds (default 6) from each message: a source that
# stops telling is no longer believed. Precedence: a live message, then
# the receiver's own count of the stream's channels, then stereo. A
# message cannot ask for more channels than the stream carries.
SIGNAL_TTL_S = 6.0


def sound_signal(msg, peer):
    if not isinstance(msg, dict) or msg.get("type", "sound") != "sound":
        return False, "not a sound message"
    try:
        ch = int(msg.get("channels"))
    except (TypeError, ValueError):
        return False, "channels must be 2 or 6"
    if ch not in (1, 2, 6, 8):
        return False, "channels must be 2 or 6"
    if msg.get("input", "cam") != "cam":
        return False, "only the HDMI input (cam) takes sound signalling"
    ttl = min(30.0, max(2.0, float(msg.get("ttl") or SIGNAL_TTL_S)))
    prev = hdmi_snd.get("msg_ch")
    if ch > 2:
        hdmi_snd["told_51"] = True      # in /status: only then does an older kernel matter
    hdmi_snd.update(msg_ch=ch, msg_until=time.monotonic() + ttl,
                    msg_src=str(msg.get("src") or peer)[:40], msg_clip=str(msg.get("clip") or "")[:80])
    if prev != ch:
        # A change: read the receiver once, now, and never let a reading
        # from before the change cap the new message (c4db0f2 stopped the
        # reads while told, and a stale 'stereo' held 5.1 down: G8YTZ,
        # 18 Dec 2026).
        hdmi_snd["msg_changed"] = time.monotonic()
        hdmi_snd["poll_soon"] = True
        log(f"sound signal: {hdmi_snd['msg_src']} says {'5.1' if ch > 2 else 'stereo'}"
            + (f" ({hdmi_snd['msg_clip']})" if hdmi_snd["msg_clip"] else ""))
    return True, "held for %.0f s" % ttl


def _hdmi_signal_poller():
    """How many channels the HDMI stream carries, from the receiver hardware
    (the root helper reads its registers: the whole dump, so as seldom as
    will do). Not at all while a Lynx source is telling us (its message
    wins anyway); otherwise once soon after the camera (re)starts, then
    every 30 s. It was twice a second, then every 5 s: on this receiver the
    less it is touched while capturing the better (G8YTZ, 18 Dec 2026)."""
    last = -1e9
    while True:
        time.sleep(1)
        now = time.monotonic()
        if now < hdmi_snd.get("msg_until", 0.0) and not hdmi_snd.get("poll_soon"):
            continue                                   # told, nothing changed: no need to look
        if not hdmi_snd.pop("poll_soon", False) and now - last < 30:
            continue
        last = now
        try:
            r = subprocess.run(["sudo", "-n", HDMIRX_AUDIO], capture_output=True,
                               text=True, timeout=2)
            n = int(r.stdout.strip() or 0) if r.returncode == 0 else 0
        except (OSError, subprocess.TimeoutExpired, ValueError):
            n = 0
        if n:
            hdmi_snd["hw_ch"], hdmi_snd["hw_at"] = n, time.monotonic()


if HDMI_CAP8 and os.path.exists(HDMIRX_AUDIO):
    log("HDMI sound: stereo or 5.1 as the source signals it (the receiver's own count)")
    threading.Thread(target=_hdmi_signal_poller, daemon=True).start()


def hdmi_remap(data):
    """8 captured channels (S32, GStreamer's order) -> the 6-channel bus,
    as the source signals it: 5.1 or stereo, by the receiver's own count of
    the stream's channels. Nothing is judged from the sound itself."""
    import numpy as np
    # 32-bit capture: the receiver's I2S always runs 32-bit slots. Captured
    # as 16-bit, the port was framed 16-bit on a 32-bit stream, and where the
    # frames fell depended on when the capture started: the channels came
    # back shuffled after some restarts and not others (17 Dec 2026). At 32
    # bits the order held through 18 restarts: FL FR LFE FC RL RR, fixed.
    g = (np.frombuffer(data, dtype=np.int32) >> 16).astype(np.int16)
    g = g[:len(g) // 8 * 8].reshape(-1, 8)
    phys = g[:, GST_OF_SLOT]
    now = time.monotonic()
    hw = hdmi_snd.get("hw_ch", 0)
    hw_ok = bool(hw) and now - hdmi_snd.get("hw_at", 0.0) < 75.0
    if hdmi_snd.get("msg_ch") and now < hdmi_snd.get("msg_until", 0.0):
        # Told: the source's own Lynx message for its programme. Never more
        # channels than the stream carries.
        fresh_hw = hw_ok and hdmi_snd.get("hw_at", 0.0) >= hdmi_snd.get("msg_changed", 0.0)
        ch = 6 if hdmi_snd["msg_ch"] > 2 and (not fresh_hw or hw > 2) else 2
        how = f"told by {hdmi_snd.get('msg_src', 'the source')}"
        state["hdmi_signal"] = "message"
    elif hw_ok:
        # Signalled: the receiver's own count of the stream's channels (the
        # source's audio infoframe, as an AV amp reads it).
        ch, how = (6 if hw > 2 else 2), "signalled by the source"
        state["hdmi_signal"] = "ok"
    else:
        # No signal to read: stereo, and say so. Never a guess from the
        # sound itself (a VOX): each time it wrongly decided "stereo" it
        # broke the sound on air, and front-only passages fooled it (Justin,
        # 17 Dec 2026: the BBC's local radio stereo-line VOX that switched
        # transmitters to mono for a half-track tape). A 5.1 programme
        # meanwhile goes out folded down to 2.0: never wrong-sounding.
        ch, how = 2, "no signal from the receiver: stereo"
        if not hdmi_snd.get("warned"):
            hdmi_snd["warned"] = True
            log("HDMI sound: no channel count from the receiver just now (the sound "
                f"starting up, or {HDMIRX_AUDIO} missing): stereo until it gives one")
        state["hdmi_signal"] = "missing"
    if source_ch.get("cam") != ch:
        source_ch["cam"] = ch
        log(f"camera sound: {'5.1' if ch == 6 else 'stereo'} ({how})")
        GLib.idle_add(sound_layout)
    if np.any(phys[:, :6]):
        hdmi_snd["heard_at"] = now        # any sound at all (not digital silence)
    if now - hdmi_snd.get("captured_at", 0.0) > 2.0:
        hdmi_snd["cap_since"] = now       # capture (re)started: count silence from here
    hdmi_snd["captured_at"] = now
    lv = np.sqrt((phys.astype(np.float32) ** 2).mean(axis=0)) / 32768.0
    state["hdmi_slots"] = {"dbfs": [round(float(20 * np.log10(x + 1e-9)), 1) for x in lv]}
    out = np.zeros((len(phys), 6 if HDMI_8 else 2), dtype=np.int16)
    if ch == 6 and HDMI_8:
        for bus, slot in enumerate(MAP6):
            out[:, bus] = phys[:, slot]
    else:
        # A stereo programme in a 5.1 stream (or the signal missing): its
        # fronts as stereo, the rest left out (AC-3 2.0 folds them down
        # only when the encoder is fed six: here it is fed the pair).
        for bus, slot in enumerate(MAP2):
            out[:, bus] = phys[:, slot]
        if ch == 6 or hw > 2 or not hw:
            # 5.1 (or six channels) arriving but going out as stereo (a
            # stereo-mode Tx, a stereo clip, or no signal to go by): fold the
            # centre and surrounds into the pair, so nothing is ever lost.
            c, lfe, sl, sr = (phys[:, MAP6[k]].astype(np.int32) for k in (2, 3, 4, 5))
            l = phys[:, MAP6[0]].astype(np.int32) + (c * 707 + sl * 707) // 1000
            r = phys[:, MAP6[1]].astype(np.int32) + (c * 707 + sr * 707) // 1000
            out[:, 0] = np.clip(l, -32768, 32767)
            out[:, 1] = np.clip(r, -32768, 32767)
    return out.tobytes()


def edid_audio(edid, eight):
    """The EDID with its CEA audio entries set: 2-channel PCM, plus 8-channel
    PCM and a 5.1 speaker layout if eight; 1080p25 among its video modes.
    Other audio formats kept. None if it has no CEA extension to change."""
    if len(edid) < 256 or edid[128] != 0x02:
        return None
    blk = edid[128:256]
    d = blk[2]
    if not 4 <= d <= 127:
        return None
    blocks, i = [], 4
    while i < d:
        tag, n = blk[i] >> 5, blk[i] & 0x1F
        blocks.append((tag, bytes(blk[i + 1:i + 1 + n])))
        i += 1 + n
    dtds, j = b"", d
    while j + 18 <= 127 and (blk[j] or blk[j + 1]):
        dtds += bytes(blk[j:j + 18])
        j += 18
    sads = b"\x09\x07\x07" + (b"\x0f\x07\x07" if eight else b"")
    out, had_a, had_s = [], False, False
    for tag, pl in blocks:
        if tag == 1:
            keep = b"".join(pl[k:k + 3] for k in range(0, len(pl) - 2, 3) if (pl[k] >> 3) & 0x0F != 1)
            out.append((1, sads + keep))
            had_a = True
        elif tag == 4:
            out.append((4, bytes([0x0F if eight else 0x01, 0, 0])))
            had_s = True
        elif tag == 2 and not any(v & 0x7F == 33 for v in pl):
            # 1080p25 (VIC 33), what the programme runs at: the ROCK's own
            # EDID offers 24, 30, 50 and 60 but not 25, so a Pi had to be
            # forced to it (video=...@25e) to be accepted (17 Dec 2026).
            out.append((2, pl + bytes([33])))
        else:
            out.append((tag, pl))
    if not had_a:
        out.insert(0, (1, sads))
    if not had_s:
        out.append((4, bytes([0x0F if eight else 0x01, 0, 0])))
    body = b"".join(bytes([(t << 5) | len(pl)]) + pl for t, pl in out)
    nb = bytearray(blk[0:4])
    nb[2] = 4 + len(body)
    nb += body + dtds
    if len(nb) > 127:
        return None
    nb += bytes(127 - len(nb))
    nb.append((-sum(nb)) & 0xFF)
    return bytes(edid[:128]) + bytes(nb) + bytes(edid[256:])


# ---- who this Tx is, on the cable and on the network ---------------------
# A Lynx source (the Deck) finds the Tx its HDMI cable goes into: the Tx
# writes its name ("LYNX GB3JT") and a stable number of its own into the
# EDID every source reads, and announces itself on the local network
# (mDNS, _lynx-tx._tcp, TXT id=<that number>). The source matches the two.
LYNX_SERVICE = "_lynx-tx._tcp"


def lynx_id():
    """A stable, non-zero 32-bit number for this machine (from machine-id)."""
    try:
        seed = Path("/etc/machine-id").read_text().strip()
    except OSError:
        seed = socket.gethostname()
    n = int(hashlib.sha1(seed.encode()).hexdigest()[:8], 16)
    return n or 1


def lynx_name():
    return ("LYNX " + (a.callsign or "TX").upper())[:13]


def edid_identity(edid, name, serial):
    """The EDID with this Tx's name in its monitor-name descriptor and its
    number as the serial: the base block only, checksum redone."""
    if len(edid) < 128 or edid[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return edid
    b = bytearray(edid[:128])
    b[12:16] = serial.to_bytes(4, "little")
    descs = [o for o in (54, 72, 90, 108) if b[o] == 0 and b[o + 1] == 0]
    pick = next((o for o in descs if b[o + 3] == 0xFC), None)          # the name
    if pick is None:
        pick = next((o for o in descs if b[o + 3] in (0x10, 0xFE)), None)   # spare / text
    if pick is not None:
        txt = name.encode("ascii", "replace")[:13]
        txt = txt + (b"\x0a" + b" " * (12 - len(txt)) if len(txt) < 13 else b"")
        b[pick:pick + 18] = bytes([0, 0, 0, 0xFC, 0]) + txt
    b[127] = (-sum(b[:127])) & 0xFF
    return bytes(b) + bytes(edid[128:])


announce = {"proc": None}


def announce_tx():
    """Announce this Tx on the local network (avahi), and keep announcing."""
    if announce["proc"] is not None and announce["proc"].poll() is None:
        return True
    exe = shutil.which("avahi-publish-service") or shutil.which("avahi-publish")
    if not exe:
        if announce.get("warned") is None:
            log("network announcement: avahi-publish missing (apt install avahi-utils); "
                "a Lynx source will need the Tx's address typed in")
            announce["warned"] = True
        return True
    args = [exe] + (["-s"] if exe.endswith("avahi-publish") else []) + [
        f"Lynx-Tx {a.callsign or socket.gethostname()}", LYNX_SERVICE, str(a.port),
        f"id={lynx_id():08x}", f"call={a.callsign}", "v=1"]
    try:
        announce["proc"] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if announce.get("said") is None:
            log(f"network announcement: {LYNX_SERVICE} port {a.port}, id {lynx_id():08x}")
            announce["said"] = True
    except OSError as e:
        log(f"network announcement failed: {e}")
    return True


def set_hdmi_edid(force=False):
    """Offer 8-channel PCM on the HDMI input (fixed driver), with this Tx's
    name. Only changed when it differs: a new EDID makes the source look
    again, a second's blip, so never at every start. force: write it again
    anyway (clear, pause, set), the same as pulling the cable."""
    if a.sim:
        return
    try:
        r = subprocess.run(["v4l2-ctl", "-d", a.video_device, "--get-edid", "format=hex"],
                           capture_output=True, text=True, timeout=5)
        edid = bytes.fromhex("".join(r.stdout.split()))
        new = edid_audio(edid, HDMI_CAP8) or edid
        new = edid_identity(new, lynx_name(), lynx_id())
        if new == edid and not force:
            return
        tmp = Path("/tmp/lynx-edid.hex")
        tmp.write_text(new.hex())
        # Clear first: on the ROCK a plain re-set left the source reading
        # the old EDID, even across its reboot; clear (hot-plug drops),
        # pause, then set, and the source read the new one (17 Dec 2026).
        subprocess.run(["v4l2-ctl", "-d", a.video_device, "--clear-edid"],
                       capture_output=True, timeout=5)
        time.sleep(2)
        r = subprocess.run(["v4l2-ctl", "-d", a.video_device, f"--set-edid=file={tmp},format=hex"],
                           capture_output=True, text=True, timeout=5)
        log(f"HDMI input: EDID names this Tx '{lynx_name()}' ({lynx_id():08x}) and offers "
            + ("8-channel PCM, 5.1 speakers" if HDMI_CAP8 else "stereo PCM only, and 1080p25")
            + ("" if r.returncode == 0 else f" (failed: {r.stderr.strip()[:120]})"))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log(f"HDMI input: EDID not changed ({e})")


def probe_file(path):
    """codec of the first real video stream, of the first audio, 10-bit?, and
    the first audio's channel count (0 if unknown)"""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,pix_fmt,channels:stream_disposition=attached_pic",
                            "-of", "json", str(path)], capture_output=True, text=True, timeout=20)
        streams = json.loads(r.stdout or "{}").get("streams", [])
    except Exception:
        return None, None, False, 0
    v = [s for s in streams if s.get("codec_type") == "video"
         and not (s.get("disposition") or {}).get("attached_pic")]
    au = [s for s in streams if s.get("codec_type") == "audio"]
    ten_bit = bool(v) and "10" in (v[0].get("pix_fmt") or "")
    return ((v[0]["codec_name"] if v else None), (au[0]["codec_name"] if au else None), ten_bit,
            int(au[0].get("channels") or 0) if au else 0)


AUDIO_DEC = {"aac": "aacparse ! avdec_aac", "mp3": "mpegaudioparse ! avdec_mp3",
             "ac3": "ac3parse ! avdec_ac3", "eac3": "ac3parse ! avdec_eac3"}


def media_desc(name):
    """The Media player's pipeline for one clip, or None and the reason."""
    path = MEDIA_DIR / name
    if not path.is_file():
        return None, "no such file"
    quoted = str(path).replace('"', '\\"')
    if path.suffix.lower() in STILL_EXT:
        return (f'filesrc location="{quoted}" ! decodebin ! videoconvert ! videoscale ! '
                f"video/x-raw,format=NV16,width={W},height={H},pixel-aspect-ratio=1/1 ! "
                f"imagefreeze is-live=true ! {VCAPS} ! intervideosink channel=med "
                + silence()), "still"
    vcodec, acodec, ten_bit, achans = probe_file(path)
    source_ch["med"] = achans if achans else 2
    if "sound_layout" in globals():
        GLib.idle_add(sound_layout)
    parser = {"hevc": "h265parse", "h264": "h264parse"}.get(vcodec)
    if not parser:
        return None, f"{vcodec or 'no video'} cannot be decoded in hardware"
    if ten_bit:
        return None, "10-bit - export as 8-bit (H.265 Main)"
    if a.sim:
        dec = f"avdec_{'h265' if vcodec == 'hevc' else 'h264'} ! videoconvert ! videoscale ! {VCAPS}"
    else:
        # The decoder's own converter (RGA) writes NV16 at programme size: no
        # CPU. Scaled (a 4K clip into a 1080 programme) its output caps no
        # longer matched VCAPS and the clip never started (bench, 23 Oct
        # 2026), so videorate and videoscale sit between: passthrough, and
        # free, when the decoder already gives the programme format.
        # One caps filter, not two in a row: gst_parse_launch reads
        # "caps ! caps" as an element called "video", and every clip failed
        # with 'no element "video"' (8 GB ROCK, 7 Nov 2026).
        dec = (f"mppvideodec format=NV16 width={W} height={H} ! videorate ! videoscale ! "
               f"{VCAPS},pixel-aspect-ratio=1/1")
    desc = (f'filesrc location="{quoted}" ! qtdemux name=d '
            f"d.video_0 ! {Q} ! {parser} ! {dec} ! intervideosink channel=med ")
    if acodec in AUDIO_DEC:
        # Stereo and mono clips go to the fronts only (UP2); 5.1 keeps its six.
        up = UP2 if 0 < achans <= 2 else "audioconvert ! "
        desc += (f"d.audio_0 ! {Q} ! {AUDIO_DEC[acodec]} ! {up}audioresample ! "
                 f"{ACAPS} ! interaudiosink channel=med_a")
    else:
        desc += silence()
    return desc, "video"


# ---- programme ------------------------------------------------------------
if a.sim:
    encode = (f"videoconvert ! video/x-raw,format=I420 ! x265enc name=enc "
              f"bitrate={a.bps // 1000} speed-preset=ultrafast key-int-max={a.gop} ! "
              f"video/x-h265,profile=main")
else:
    # A hard ceiling, and the freedom to reach it: on heavy motion the
    # plugin's default QP limit stopped it shrinking frames, and it ran up
    # to 38% over - more than the whole channel - which broke the stream.
    # bps-max caps it, qp-max 51 lets it go as coarse as H.265 allows, and
    # max-reenc re-encodes a frame that still comes out too big.
    # qp-min-i 30 caps KEYFRAMES on static pictures: with little else to
    # spend on, rate control poured the whole budget into each one (3.2 Mbit
    # on the test card, more than a second of channel), which domestic
    # receivers could not buffer. qp-min-i ALONE IS IGNORED in CBR: measured
    # on air, keyframes still grew to 2.5 Mbit. Starting the rate control at
    # QP 34 (qp-init) with the general floor (qp-min) holds them: ten test-
    # card keyframes in a row at 492-496 kbit, about 0.22 s of channel each.
    # Moving pictures at this bitrate run well above QP 34 anyway.
    encode = (f"mpph265enc name=enc rc-mode=cbr bps={a.bps} bps-max={a.bps} "
              f"qp-max=51 qp-max-i=51 qp-init={a.qp_floor} qp-min={a.qp_floor} qp-min-i={a.qp_floor} max-reenc=1 gop={a.gop} header-mode=each-idr")
    if a.rc == "buffer":
        # Frame-by-frame: fixed-QP mode, with ratectl.py choosing every
        # frame's QP from a model of the receiver's buffer.
        encode = (f"mpph265enc name=enc rc-mode=fixqp qp-init=36 qp-min=36 qp-max=36 "
                  f"qp-min-i=36 qp-max-i=36 gop={a.gop} header-mode=each-idr")
if a.udp:
    _h, _p = a.udp.rsplit(":", 1)
    # 7 packets a datagram (1316 bytes, the usual for TS over UDP); no sync,
    # the encoder is live already. Nobody listening (off air) is fine: the
    # datagrams are simply dropped.
    sink = f"udpsink host={_h} port={int(_p)} sync=false async=false buffer-size=4194304"
else:
    sink = f"filesink location={a.out}" if a.out else "fdsink fd=1"

# BATC chat on the programme: a picture of the bubbles laid over whichever
# input is on air, straight on the NV16 frames (no conversion; checked on
# the ROCK, 2 Nov 2026). With nothing to show it lays a transparent pixel.
CHAT_BLANK = "/tmp/lynx-chat-blank.png"
try:
    from PIL import Image as _Image
    _Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(CHAT_BLANK)
except Exception as _e:                              # no Pillow: chat stays off
    with open(CHAT_BLANK, "wb") as _f:
        # A 1x1 transparent PNG, checksums correct (the earlier bytes had a bad
        # IDAT checksum, and gdkpixbufoverlay refused them: no programme).
        _f.write(bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                               "1f15c4890000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"))

# ---- the sound hand-over: clock-stamped, so lip sync holds ----------------
# Pictures cross from an input to the programme through intervideosink/src:
# the programme takes the latest frame and stamps it when it collects it, so
# a picture's timestamp is (within a frame) the clock time it was shown on
# the input side. Sound used to cross through interaudiosink/src, which
# stamps by counting samples from whenever its buffer happened to start: how
# full that buffer was at a start, a clip load or a loop became a lip-sync
# error, and stayed. Measured off air with a flash-and-beep clip (28 Nov
# 2026): sound 125 ms early, 375 ms after a loop, up to a second over an
# evening; on the bench, different on every start.
#
# Now the sound leaves each input through an appsink that plays it out in
# real time (sync=true) and is stamped with the CLOCK time it played, the
# same reference as the pictures, and enters the programme through an
# appsrc. Every pipeline runs on the one system clock, so the times agree.
# A frame and a half is added to the sound's stamp, to match the pictures':
# intervideosrc grabs the latest frame one tick BEFORE the time it stamps on
# it, and a frame waits on average half a tick to be grabbed. Measured on
# the bench: a flash shown at 4026.7 ms on the input side was stamped
# 4095.3 ms. What is left varies with how an input's frames fall against
# the programme's ticks, within +/-20 ms (half a frame), new at each start,
# clip load or loop: below what anyone can see.
SYSCLOCK = Gst.SystemClock.obtain()
ASINK = ("appsink name=ab_{ch} sync=true emit-signals=true max-buffers=200 drop=false "
         "qos=false enable-last-sample=false")
ASRC = ('appsrc name=asrc_{ch} is-live=true format=time do-timestamp=false block=false '
        'max-bytes=2000000 caps="{caps}"')
A_LEAD = FRAME + FRAME // 2

LOOK = a.look if a.rc in ("buffer", "hybrid") else 0.0
LOOK_Q = (f"queue max-size-time=0 max-size-bytes=0 max-size-buffers=0 "
          f"min-threshold-time={int(LOOK * 1e9)} ! ") if LOOK > 0 else ""
prog = Gst.parse_launch(
    f"input-selector name=vsel ! gdkpixbufoverlay name=chatov location={CHAT_BLANK} ! "
    f"identity name=vstamp ! {LOOK_Q}{VCAPS} ! {encode} ! "
    f"h265parse config-interval=-1 ! {Q} ! mux. "
    f"audiomixer name=amix latency=100000000 start-time-selection=first ! {ACAPS} ! {LOOK_Q}"
    + (AOUT.replace("{Q}", Q) if AOUT else f"audioconvert ! {AENC} ! {Q} ! mux. ") +
    (ASRC.format(ch="rx", caps=ACAPS) + f" ! {ACAPS} ! amix.sink_2 " if RX else "") +
    f"mpegtsmux name=mux{' alignment=7' if a.udp else ''} ! {sink} "
    f"intervideosrc name=src_cam channel=cam timeout=10000000000 ! {VCAPS} ! vsel. "
    f"intervideosrc name=src_med channel=med timeout=10000000000 ! {VCAPS} ! vsel. "
    + ASRC.format(ch="cam", caps=ACAPS) + f" ! {ACAPS} ! amix.sink_0 "
    + ASRC.format(ch="med", caps=ACAPS) + f" ! {ACAPS} ! amix.sink_1")
prog.use_clock(SYSCLOCK)
vsel, amix, enc = (prog.get_by_name(n) for n in ("vsel", "amix", "enc"))
asel = prog.get_by_name("asel")              # 5.1 mode: AC-3 5.1 (sink_0) or 2.0 (sink_1)


def _one_way(pad, info, last=[None]):
    """After the AC-3 switch: both encoders run on the same mix, so at a
    switch the other one's next frame can start before the last one sent
    ended (two frames overlapped in testing). Drop any that would."""
    buf = info.get_buffer()
    if buf.pts != Gst.CLOCK_TIME_NONE:
        if last[0] is not None and buf.pts <= last[0]:
            return Gst.PadProbeReturn.DROP
        last[0] = buf.pts
    return Gst.PadProbeReturn.OK


if asel is not None:
    asel.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, _one_way)


def sound_layout():
    """5.1 mode: AC-3 2.0 while the source on air is stereo (or mono), 5.1
    while it carries more. Called at each cut and whenever a source's
    channels change."""
    if asel is None:
        return False
    ch = source_ch.get(state["on"], 2) if state["on"] else 6
    want = "sink_1" if ch <= 2 else "sink_0"
    pad = asel.get_static_pad(want)
    state["sound"] = "AC-3 2.0" if want == "sink_1" else "AC-3 5.1"   # in /status from the start
    if asel.get_property("active-pad") == pad:
        return False
    if want == "sink_1":
        # To 2.0: the sound at once, then the picture takes the spare bits.
        asel.set_property("active-pad", pad)
        log(f"sound out: {state['sound']} ({state['on']}, {ch} channels)")
        GLib.timeout_add(500, _video_bonus_if, True)
    elif bonus["on"]:
        # To 5.1: the picture gives the bits back first; the 5.1 sound
        # follows once the pictures already sent at the higher rate have
        # cleared the buffer (the slack), so the channel never overflows.
        video_bonus(False)
        GLib.timeout_add(int(max(0.3, a.slack) * 1000), _sound_51_now)
    else:
        asel.set_property("active-pad", pad)
        log(f"sound out: {state['sound']} ({state['on']}, {ch} channels)")
    return False


# ---- the picture gets what the sound does not use (G8YTZ, 17 Dec 2026) ----
# The channel is planned for AC-3 5.1. While 2.0 is on air the sound takes
# about half as much (measured: 229 kb/s at 192k, against ~430 at 384k), and
# the difference went out as stuffing. Now the picture has it: the encoder's
# target and the rate controller's channel both rise by the difference
# (worked out by lynx_tx.py in TS packets, as it plans the channel), and
# drop again before the 5.1 sound comes back.
bonus = {"on": False}


def video_bonus(on):
    if bonus["on"] == on or not (a.video_bonus_stereo or a.rc_bonus_stereo):
        bonus["on"] = on
        return
    bonus["on"] = on
    set_rate(trim["f"])
    if rc is not None:
        rc.set_rate((a.rc_rate or a.bps) + (a.rc_bonus_stereo if on else 0))
    state["video_bonus_kbps"] = round(a.video_bonus_stereo / 1000) if on else 0
    log(f"picture: {'+' if on else '-'}{a.video_bonus_stereo // 1000} kb/s "
        f"({'the 2.0 sound leaves it free' if on else 'back to the 5.1 sound'})")


def _video_bonus_if(on):
    if bonus["on"] != on and (state.get("sound") == "AC-3 2.0") == on:
        video_bonus(on)
    return False


def _sound_51_now():
    if state.get("sound") == "AC-3 5.1" and asel is not None:
        pad = asel.get_static_pad("sink_0")
        if asel.get_property("active-pad") != pad:
            asel.set_property("active-pad", pad)
            log(f"sound out: AC-3 5.1 ({state['on']}, picture rate back first)")
    return False
asrcs = {ch: prog.get_by_name(f"asrc_{ch}") for ch in ("cam", "med", "rx")}
a_next = {"cam": None, "med": None, "rx": None}


# ---- where is the sound, against the clock? (measuring only) ---------------
# GB3OO's sound was seconds out on this version, 29 Dec 2026, and nothing in
# the log said where. Every 10 s, for the sound on air: how old its stamp is
# when it is handed over (steady at the capture's latency, if all is well),
# whether that moves, gaps between buffers, and how many were dropped or
# butted on; and the same age for the picture and the mixed sound going out.
av = {}


def _prog_now():
    return SYSCLOCK.get_time() - prog.get_base_time()


def _av_add(key, age_ms, **more):
    d = av.setdefault(key, {"n": 0, "first": None, "lo": 1e12, "hi": -1e12, "last": 0.0})
    d["n"] += 1
    d["first"] = age_ms if d["first"] is None else d["first"]
    d["lo"], d["hi"], d["last"] = min(d["lo"], age_ms), max(d["hi"], age_ms), age_ms
    for k, v in more.items():
        d[k] = d.get(k, 0) + v


def av_note(ch, p, rt, pts, buf):
    try:
        dur = buf.duration if buf.duration != Gst.CLOCK_TIME_NONE else 0
        nxt = a_next[ch]
        name = "sound " + ch + (" HDMI" if p is pipes.get("cam_snd") else "")
        _av_add(name, (_prog_now() - pts) / 1e6, ms=dur / 1e6,
                behind=1 if nxt is not None and pts + A_LEAD < nxt - 2 * FRAME else 0)
    except Exception as e:
        if not av.get("fault"):
            av["fault"] = True
            log(f"AV timing: cannot measure ({e})")


def av_probe(key):
    def probe(pad, info):
        b = info.get_buffer()
        if b.pts != Gst.CLOCK_TIME_NONE:
            _av_add(key, (_prog_now() - b.pts) / 1e6)
        return Gst.PadProbeReturn.OK
    return probe


amix.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, av_probe("mixed sound out"))
prog.get_by_name("vstamp").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, av_probe("picture out"))


def report_av():
    out = []
    for key in sorted(k for k in av if k != "fault"):
        d = av[key]
        if d["n"]:
            out.append(f"{key} {d['last']:.0f} ms old ({d['lo']:.0f} to {d['hi']:.0f})"
                       + (f", {d['ms'] / 1000:.1f} s of sound, {d['behind']} dropped as behind" if "ms" in d else ""))
    for key in [k for k in av if k != "fault"]:
        del av[key]
    if out:
        log("AV timing: " + "  |  ".join(out) + f"  |  HDMI sound held {cam_sv.get('latency', 0) / 1e6:.0f} ms",
            routine="av")
    return True


GLib.timeout_add_seconds(10, report_av)


def on_audio(sink, data):
    """An input's sound, just played out on the system clock: stamp it with
    that clock time, in the programme's running time, and hand it over."""
    p, ch = data
    sample = sink.emit("pull-sample")
    if sample is None:
        return Gst.FlowReturn.OK
    buf, seg = sample.get_buffer(), sample.get_segment()
    pb = prog.get_base_time()
    if not pb or buf.pts == Gst.CLOCK_TIME_NONE:
        return Gst.FlowReturn.OK                     # the programme is not running yet
    rt = seg.to_running_time(Gst.Format.TIME, buf.pts)
    if rt < 0 or rt == Gst.CLOCK_TIME_NONE:
        return Gst.FlowReturn.OK
    pts = p.get_base_time() + rt - pb + A_LEAD
    av_note(ch, p, rt, pts - A_LEAD, buf)
    if ch == "cam" and p is pipes.get("cam_snd"):
        # The HDMI sound, from its own pipeline: stamped at capture, while
        # the camera's pictures reach the programme only after the camera
        # pipeline's latency (capture buffers, the colour conversion).
        pts += cam_sv.get("latency", 0)
    if pts < 0:
        return Gst.FlowReturn.OK                     # from before the programme started
    nxt = a_next[ch]
    if nxt is not None and pts < nxt:
        if nxt - pts > 2 * FRAME:
            return Gst.FlowReturn.OK                 # behind what was already sent: drop
        pts = nxt                                    # a hair behind: butt it on
    if ch == "cam" and HDMI_CAP8 and sample.get_caps().get_structure(0).get_value("channels") == 8:
        ok, m = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            out = Gst.Buffer.new_wrapped(hdmi_remap(bytes(m.data)))
        finally:
            buf.unmap(m)
        out.duration = buf.duration
    else:
        out = buf.copy()
    out.pts, out.dts = pts, Gst.CLOCK_TIME_NONE
    a_next[ch] = pts + (buf.duration if buf.duration != Gst.CLOCK_TIME_NONE else 0)
    asrcs[ch].emit("push-buffer", out)
    return Gst.FlowReturn.OK


def launch_input(desc):
    """Build an input pipeline (camera or media player): on the system clock,
    its sound handed over by on_audio."""
    for ch in ("cam", "med", "rx"):
        desc = desc.replace(f"interaudiosink channel={ch}_a", ASINK.format(ch=ch))
    p = Gst.parse_launch(desc)
    p.use_clock(SYSCLOCK)
    for ch in ("cam", "med", "rx"):
        sink = p.get_by_name(f"ab_{ch}")
        if sink is not None:
            sink.connect("new-sample", on_audio, (p, ch))
    sink = p.get_by_name("camrgb")
    if sink is not None:
        sink.connect("new-sample", copy_rgb, p.get_by_name("camcopy"))
    return p
chatov = prog.get_by_name("chatov")


class ChatOnAir:
    """One BATC stream's chat as bubbles on the programme (the keeper's own
    repeater): new messages only, each up 15 s (a second more for each line
    past two), at most three, newest at the bottom; the keeper's hidden
    senders never reach the picture. The listener runs in its own threads;
    all drawing happens on the main loop."""

    SLOTS, MARGIN = 3, 40                    # MARGIN in pixels at 1080 lines
    RECENT = 50                              # kept for the keeper's page (12 on a receiver)
    # The stack sits between these, as shares of the height. Its BOTTOM is
    # pinned, as on a phone: a new message arrives at the bottom and pushes
    # the older ones up, and the oldest leaves from the top. Pinned at the
    # top instead, the others closed up when the oldest went and the gap
    # opened at the bottom, so the newest seemed to go first (Justin, 2 Nov
    # 2026). Its top never above a third of the way down, clear of a
    # receiver's MER display; its bottom above a receiver's bottom bar.
    TOP, BOTTOM = 1 / 3, 0.78
    SHOW_S = 15                              # on air (Justin, 2 Nov 2026); 10 on a receiver

    def __init__(self):
        from collections import deque as _dq
        import batc_chat
        self.c = batc_chat
        self.room, self.listener = "", None
        self.hidden = batc_chat.load_hidden(a.chat_hidden)
        self.recent = _dq(maxlen=self.RECENT)
        self.bubbles = []                    # [name, text, hhmm, until]
        self.n = 0
        GLib.timeout_add(500, self._tick)

    def follow(self, room):
        room = (room or "").strip().lower()
        if room == self.room:
            return False
        if self.listener:
            self.listener.stop()
            self.listener = None
        self.room, self.bubbles = room, []
        self._draw()
        if room:
            try:
                self.listener = self.c.Listener(room, self._heard, lambda t: log(t))
                self.listener.start()
            except ValueError:
                log(f"chat: bad stream name {room!r}")
                self.room = ""
        log(f"chat: {'following ' + room if self.room else 'off'}")
        return False

    def _heard(self, name, text, hhmm):          # the listener's thread
        GLib.idle_add(self._add, name, text, hhmm)

    def _add(self, name, text, hhmm):
        self.recent.append({"name": name, "text": text, "time": hhmm})
        if not self.c.is_hidden(name, self.hidden):
            import chat_bubbles
            lines = chat_bubbles.lines_of(text, H)
            until = time.time() + self.SHOW_S + self.c.EXTRA_S_PER_LINE * max(0, lines - 2)
            self.bubbles = (self.bubbles + [[name, text, hhmm, until]])[-self.SLOTS:]
            self._draw()
        return False

    def _tick(self):
        keep = [b for b in self.bubbles if b[3] > time.time()]
        if len(keep) != len(self.bubbles):
            self.bubbles = keep
            self._draw()
        return True

    def _draw(self):
        if not self.bubbles:
            chatov.set_property("location", CHAT_BLANK)
            return
        try:
            import chat_bubbles
            room = int(H * (self.BOTTOM - self.TOP))
            pic = chat_bubbles.render([(b[0], b[1], b[2]) for b in self.bubbles], H)
            while pic.height > room and len(self.bubbles) > 1:
                self.bubbles = self.bubbles[1:]          # no room: the oldest goes early
                pic = chat_bubbles.render([(b[0], b[1], b[2]) for b in self.bubbles], H)
            # A new name each time: the overlay loads the picture when its
            # location changes.
            self.n = (self.n + 1) % 2
            path = f"/tmp/lynx-chat-{self.n}.png"
            pic.save(path)
            m = int(round(self.MARGIN * H / 1080))
            chatov.set_property("offset-x", W - pic.width - m)
            # A third of the way down: clear of a receiver's own MER and
            # signal display at the top (Justin, 2 Nov 2026).
            chatov.set_property("offset-y", max(int(H * self.TOP), int(H * self.BOTTOM) - pic.height))
            chatov.set_property("location", path)
        except Exception as e:
            log(f"chat: could not draw: {e}")

    def hide(self, name, hidden=True):
        names = [h for h in self.hidden if h.lower() != name.lower()]
        if hidden:
            names.append(name)
        self.hidden = names
        try:
            self.c.save_hidden(names, a.chat_hidden)
        except OSError as e:
            log(f"chat: could not save hidden senders: {e}")
        if hidden:
            self.bubbles = [b for b in self.bubbles if b[0].lower() != name.lower()]
            self._draw()
        log(f"chat: hidden senders now {names}")
        return False

    def report(self):
        held = {}
        shown = []
        for m in list(self.recent)[::-1]:             # newest first
            if self.c.is_hidden(m["name"], self.hidden):
                held[m["name"].lower()] = held.get(m["name"].lower(), 0) + 1
            else:
                shown.append(m)
        return {"room": self.room, "recent": shown,
                "hidden": [{"name": h, "held": held.get(h.lower(), 0)} for h in self.hidden]}


try:
    chat = ChatOnAir()
except Exception as e:                               # Pillow or the reader missing
    log(f"chat: not available: {e}")
    chat = None

# Anchored, never backwards: each buffer keeps the clock's own timestamp.
# A frame that would step back past the previous one (a cut can land on an
# input whose frames are stamped a little behind) is DROPPED, so the new
# input keeps its own true timing: a frame or three at a cut, unseen. It was
# nudged forward instead, and then so was every frame after it, for good:
# the pictures ran late against the sound by however far behind the input
# was, about 120 ms after one cut to the camera and back (bench, 28 Nov
# 2026). A hair behind is still nudged; if frames somehow keep coming in
# behind for a whole second, they are nudged rather than lost.
stamp = {"v_next": None, "dropped": 0}


def vstamp(pad, info):
    buf = info.get_buffer()
    _tick("prog")
    pts = buf.pts
    if pts == Gst.CLOCK_TIME_NONE:
        pts = stamp["v_next"] or 0
    elif stamp["v_next"] is not None and pts < stamp["v_next"]:
        if stamp["v_next"] - pts > FRAME // 2 and stamp["dropped"] < 25:
            stamp["dropped"] += 1
            return Gst.PadProbeReturn.DROP            # behind: let it go
        pts = stamp["v_next"]                         # a hair behind: nudge
    stamp["dropped"] = 0
    buf.pts = buf.dts = pts
    buf.duration = FRAME
    stamp["v_next"] = pts + FRAME
    return Gst.PadProbeReturn.OK




prog.get_by_name("vstamp").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, vstamp)

# ---- frame-by-frame rate control, with look-ahead ------------------------------
# Pictures wait LOOK seconds (12 frames at 0.5 s) in a delay line before the
# encoder; each is scored as it enters - motion against the previous frame,
# and fine detail - on a 240x135 sample grid. Before each frame is encoded,
# ratectl plans one steady QP across the frames still in the line, so a
# strobe, a burst or a cut from a still into busy footage is coarsened for
# a few frames early and gently, instead of overflowing the buffer.
rc = None
rcs = {"n": 0, "fifo": deque(), "qp": None, "force_key": False, "last_log": time.time(),
       "skips": 0, "qps": [], "peak": 0.0, "ahead": deque(), "prev": None, "look_ok": 0}
# Hybrid: the encoder stays in CBR - its own rate control and adaptive
# quantisation, so smoke and backgrounds keep their detail - and the
# controller sets only its QP FLOOR. In easy passages the floor sits at 34,
# exactly as plain cbr; when the encoder would overshoot and make the stream
# late, the floor rises and holds it. This needs the patched plugin (live
# qp-min changes were ignored by the stock one: rc:fqp_min/max never set).
HYBRID = a.rc == "hybrid"
if a.rc in ("buffer", "hybrid"):
    import numpy as np
    from ratectl import BufferRC
    rc = BufferRC(a.rc_rate or a.bps, fps=25.0, slack=a.slack, gop=a.gop, guard=HYBRID,
                  target=max(0.05, min(0.7, a.rc_target)),
                  qp_min=a.qp_floor if HYBRID else 34,
                  qp_start=a.qp_floor if HYBRID else 36)
    HORIZON = max(1, int(round(LOOK * 25)))

    def set_qp(q):
        if q != rcs["qp"]:
            props = ("qp-min", "qp-min-i") if HYBRID else \
                    ("qp-init", "qp-min", "qp-max", "qp-min-i", "qp-max-i")
            for prop in props:
                enc.set_property(prop, q)
            rcs["qp"] = q

    def score(pad, info):
        """As each frame enters the delay line: how hard will it be?"""
        buf = info.get_buffer()
        try:
            ok, mi = buf.map(Gst.MapFlags.READ)
            if not ok:
                return Gst.PadProbeReturn.OK
            try:
                arr = np.frombuffer(mi.data, dtype=np.uint8)
                stride = max(W, len(arr) // (H * 2))           # NV16: luma, then chroma
                y = arr[:stride * H].reshape(H, stride)[::16, :W:16].astype(np.int16)
            finally:
                buf.unmap(mi)
            spatial = float(np.abs(np.diff(y, axis=1)).mean() + np.abs(np.diff(y, axis=0)).mean())
            prev = rcs["prev"]
            temporal = float(np.abs(y - prev).mean()) if prev is not None else spatial
            rcs["prev"] = y
            rcs["ahead"].append((buf.pts, 1.0 + temporal + 0.15 * spatial, 1.0 + spatial))
            rcs["look_ok"] += 1
        except Exception as e:                                  # never stop the picture
            if rcs["look_ok"] >= 0:
                log(f"rc: look-ahead scoring failed ({e}) - reacting only")
                rcs["look_ok"] = -1
        while len(rcs["ahead"]) > HORIZON * 4:
            rcs["ahead"].popleft()
        return Gst.PadProbeReturn.OK

    def future_for(pts):
        """The scores for this frame and the ones queued behind it."""
        ahead = rcs["ahead"]
        while ahead and ahead[0][0] < pts:
            ahead.popleft()
        if not ahead or ahead[0][0] != pts:
            return None
        out, since = [], rc.since_key
        for i, (_, aP, aK) in enumerate(list(ahead)[:HORIZON]):
            k = (i == 0 and rcs["force_key"]) or (since + 1 + i) % rc.gop == 0
            out.append((aP, aK, k))
        return out

    def rc_in(pad, info):
        """Before each frame enters the encoder: choose its QP, or skip it."""
        buf = info.get_buffer()
        n = rcs["n"]
        rcs["n"] += 1
        fut = future_for(buf.pts) if LOOK > 0 and rcs["look_ok"] >= 0 else None
        q = rc.choose(n, key=rcs["force_key"], future=fut)
        if q is None:
            rc.skipped_frame()
            rcs["skips"] += 1
            return Gst.PadProbeReturn.DROP          # the receiver repeats the last frame
        rcs["force_key"] = False
        set_qp(q)
        if os.path.exists("/tmp/rc-trace-on"):         # touch it to trace, rm to stop
            rcs.setdefault("trace", {})[n] = (
                f"{n},{int(bool(rc.inflight.get(n, (0, 0, False))[2]))},{q},{rc.why},"
                f"{rc.B / rc.R:.3f},{len(rc.inflight)},{'none' if fut is None else len(fut)},"
                f"{''.join('K' if k else '.' for _, _, k in (fut or []))},"
                f"{rc.cP:.3g},{rc.cK:.3g},{rc.uP or 0:.3g},{rc.uK or 0:.3g},{rc.inflight.get(n, (0, 0))[1]:.0f}")
        rcs["fifo"].append(n)
        rcs["qps"].append(q)
        return Gst.PadProbeReturn.OK

    def is_keyframe(buf):
        """Is this encoded frame a keyframe? Read from the bitstream itself:
        an H.265 IRAP picture (NAL types 16-21: IDR, CRA, BLA). The buffer's
        delta-unit flag is not to be trusted - on air it stopped being set,
        the controller never saw a keyframe again, believed every frame was
        an overdue one, and swung the floor 30-51-30 frame by frame: the
        flicker. Headers come first in a keyframe, so 4 kB is plenty."""
        if not buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
            return True
        ok, mi = buf.map(Gst.MapFlags.READ)
        if not ok:
            return False
        try:
            d = bytes(mi.data[:4096])
        finally:
            buf.unmap(mi)
        i = d.find(b"\x00\x00\x01")
        while 0 <= i < len(d) - 3:
            t = (d[i + 3] >> 1) & 0x3F
            if 16 <= t <= 21:
                return True
            if t < 32 and t not in (35, 39, 40):     # a slice of another kind: not a keyframe
                return False
            i = d.find(b"\x00\x00\x01", i + 3)
        return False

    def rc_out(pad, info):
        """Each frame out of the encoder - in the order they went in."""
        buf = info.get_buffer()
        if rcs["fifo"]:
            m = rcs["fifo"].popleft()
            bits = buf.get_size() * 8
            rc.done(m, bits, is_keyframe(buf))
            line = rcs.get("trace", {}).pop(m, None)
            if line:
                with open("/tmp/rc-trace.csv", "a") as tf:
                    tf.write(f"{line},{bits},{int(is_keyframe(buf))},{int(not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))}\n")
            rcs["peak"] = max(rcs["peak"], rc.B / rc.R)
        now = time.time()
        if now - rcs["last_log"] >= 10 and rcs["qps"]:
            q = rcs["qps"]
            mode = f"look-ahead {LOOK:.1f} s" if LOOK > 0 and rcs["look_ok"] >= 0 else "reactive"
            mode = ("hybrid, " if HYBRID else "") + mode
            log(f"rc ({mode}): {'floor' if HYBRID else 'QP'} mean {sum(q) / len(q):.1f} (range {min(q)}-{max(q)}), "
                f"buffer peak {rcs['peak']:.2f} of {a.slack} s, skipped {rcs['skips']}, "
                f"frames at 46+ {sum(1 for x in q if x >= 46)}, at the base {sum(1 for x in q if x == rc.qp_min)}",
                routine="rc", notable=bool(rcs["skips"]) or any(x >= 46 for x in q)
                or rcs["peak"] > 0.8 * a.slack)
            rcs.update(last_log=now, skips=0, qps=[], peak=0.0)
        return Gst.PadProbeReturn.OK

    prog.get_by_name("vstamp").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, score)
    enc.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, rc_in)
    enc.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, rc_out)


def selector_pads(sel):
    out = {}
    for p in sel.sinkpads:
        caps = p.get_peer().get_parent_element()
        src = caps.get_static_pad("sink").get_peer().get_parent_element().get_name()
        out["cam" if src.endswith("cam") else "med"] = p
    return out


vpads = selector_pads(vsel)
apads = {"cam": amix.get_static_pad("sink_0"), "med": amix.get_static_pad("sink_1")}
for pad in apads.values():
    pad.set_property("mute", True)            # nothing heard until the first take

# ---- running the inputs ----------------------------------------------------
pipes = {"cam": None, "med": None, "cam_snd": None, "bars": None, "rx": None}


def watch(p, name):
    b = p.get_bus()
    b.add_signal_watch()
    b.connect("message", on_msg, name, p)


def hdmi_size():
    """The HDMI input's picture size now, (0, 0) without a signal."""
    try:
        r = subprocess.run(["v4l2-ctl", "-d", a.video_device, "--query-dv-timings"],
                           capture_output=True, text=True, timeout=3)
        w = h = 0
        for line in r.stdout.splitlines():
            if "Active width" in line:
                w = int(line.split(":")[1].strip() or 0)
            elif "Active height" in line:
                h = int(line.split(":")[1].strip() or 0)
        return (w, h) if w and h else (0, 0)
    except Exception:
        return 0, 0


# The driver's pixel formats (fourcc) as GStreamer names them.
V4L2_FMT = {"NV16": "NV16", "NV24": "NV24", "NV12": "NV12", "BGR3": "BGR", "RGB3": "RGB",
            "YUYV": "YUY2", "UYVY": "UYVY"}


def hdmi_format():
    """The HDMI input's pixel format now, as a GStreamer format name (NV16 if
    the driver will not say)."""
    try:
        r = subprocess.run(["v4l2-ctl", "-d", a.video_device, "--get-fmt-video"],
                           capture_output=True, text=True, timeout=3)
        for line in r.stdout.splitlines():
            if "Pixel Format" in line and "'" in line:
                return V4L2_FMT.get(line.split("'")[1], "NV16")
    except Exception:
        pass
    return "NV16"


def hdmi_signal():
    """Is there an HDMI signal? Asks the driver without touching any pipeline."""
    try:
        r = subprocess.run(["v4l2-ctl", "-d", a.video_device, "--query-dv-timings"],
                           capture_output=True, text=True, timeout=3)
        for line in r.stdout.splitlines():
            if "Active width" in line:
                return int(line.split(":")[1].strip() or 0) > 0
    except Exception:
        pass
    return False


snd_sv = {"live": False, "started": 0.0, "buf": 0.0, "tried": 0.0}


def stop_hdmi_sound():
    if pipes["cam_snd"]:
        pipes["cam_snd"].set_state(Gst.State.NULL)
        pipes["cam_snd"] = None


def start_hdmi_sound(live=True):
    """The camera's sound: HDMI's own if live, else silence."""
    hdmi_snd["poll_soon"] = True        # the receiver's count, once, soon (if not told)
    stop_hdmi_sound()
    try:
        p = launch_input(hdmi_sound_desc(live))
    except GLib.Error as e:
        if not live:
            raise
        if not snd_sv.get("muted"):
            log(f"camera sound: cannot build ({e.message}) - silence")
            snd_sv["muted"] = True
        return start_hdmi_sound(live=False)
    watch(p, "cam_snd")
    pipes["cam_snd"] = p
    now = time.monotonic()
    snd_sv.update(live=live, started=now, buf=now, tried=now)
    sink = p.get_by_name("ab_cam")
    if sink is not None:
        sink.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER,
            lambda pad, info: (snd_sv.__setitem__("buf", time.monotonic()),
                               Gst.PadProbeReturn.OK)[1])
    if live:
        GLib.timeout_add(4000, _snd_back)
    elif source_ch.get("cam", 2) != 2:
        source_ch["cam"] = 2
        GLib.idle_add(sound_layout)
    if p.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE and live:
        return snd_failed("would not start")
    return False


def snd_failed(why):
    """No sound from HDMI: silence in its place; the picture carries on."""
    if snd_sv["live"] and not snd_sv.get("muted"):
        log(f"camera sound: none from HDMI ({why}) - silence, picture unaffected")
        snd_sv["muted"] = True
    if state.get("camera") == "live":
        start_hdmi_sound(live=False)
    else:
        stop_hdmi_sound()
    return False


def start_bars():
    """The fallback picture, as a pipeline of its own beside the camera's,
    so the camera's HDMI capture need never be stopped to show it. Stopping
    it is safe: it touches no driver."""
    stop_hdmi_sound()              # the fallback picture brings its own silence
    if source_ch.get("cam", 2) != 2:
        source_ch["cam"] = 2
        GLib.idle_add(sound_layout)
    state["camera"] = "unstable" if cam_unstable() else "bars"
    if pipes["bars"] is not None:
        return False
    p = launch_input(camera_desc(True))               # bars must always build
    watch(p, "bars")
    pipes["bars"] = p
    p.set_state(Gst.State.PLAYING)
    return False


def stop_bars():
    if pipes["bars"] is not None:
        p, pipes["bars"] = pipes["bars"], None
        p.set_state(Gst.State.NULL)


def _gate(p, open_):
    g = p.get_by_name("camgate") if p is not None else None
    if g is not None:
        g.set_property("drop", not open_)


def start_camera(bars=False):
    """bars: the fallback picture (start_bars). Otherwise a new HDMI capture,
    only ever when there is none, open or being stopped: the capture is never
    stopped here (see park_camera). The fallback stays up until the camera's
    first picture (supervise_camera)."""
    if bars:
        return start_bars()
    if pipes["cam"] is not None or cam_sv["parked"] is not None or cam_sv["tearing"]:
        return False
    # With the fallback up, the new capture starts with its gate closed: two
    # pictures into one input alternate frame by frame (18 Dec 2026, "rapid
    # flashing between the Deck and colour bars"). The gate opens, and the
    # fallback goes, together, once its pictures have run 2 s unbroken.
    shut = "true" if pipes["bars"] is not None else "false"
    desc = camera_desc(False).replace(
        "intervideosink channel=cam", f"valve name=camgate drop={shut} ! intervideosink channel=cam", 1)
    try:
        p = launch_input(desc)
    except GLib.Error as e:
        log(f"camera: cannot build the HDMI pipeline ({e.message}) - fallback picture")
        return start_bars()
    watch(p, "cam")
    pipes["cam"] = p
    store["pts"] = None
    # Pictures still in the receiver's or the decoder's own buffers are copied.
    store["copy"] = "v4l2src" in desc and ("mppvideodec" in desc or not (
        "camcopy" in desc or "videoscale" in desc))
    cam_sv["started"] = cam_sv["frame"] = time.monotonic()
    cam_sv["run_since"] = None
    tap_cam(p)
    log(f"HDMI pipeline: {desc}")
    try:
        tap_stages(p)
    except Exception as e:
        log(f"HDMI stages: cannot measure ({e})")
    p.set_state(Gst.State.PLAYING)
    if pipes["bars"] is None:
        state["camera"] = "live"
        if not a.sim:
            start_hdmi_sound(live=True)
    if not cam_sv.get("lat_timer"):
        cam_sv["lat_timer"] = GLib.timeout_add(5000, _cam_latency)
    return False


def park_camera():
    """The camera has failed: show the fallback, close the camera's gate,
    and keep its capture open. Stopping a capture while the HDMI source is
    in the middle of dropping locked up the ROCK's kernel (rk_hdmirx,
    hdmirx_stop_streaming; 18 Dec 2026, a Lynx Deck rebooting took the Tx
    off air). A parked capture is reopened if its pictures come back, or
    stopped only once the signal has been steady, in a thread of its own."""
    p = pipes["cam"]
    pipes["cam"] = None
    if p is not None:
        _gate(p, False)
        cam_sv["parked"] = p
        cam_sv["parked_frames"] = time.monotonic()
    start_bars()


def _cut_keyframe():
    """At the cut from the still slate back to pictures: the first new
    picture is the keyframe, so the encoder makes one big frame for the new
    scene, not a big predicted one and then a keyframe as well (18 Dec 2026:
    asked for 120 ms after the cut, still 5 skipped and 15 at QP 46+). Only
    while the camera is the programme."""
    if state.get("on") == "cam":
        keyframe()


def _teardown(p):
    """Stop a parked capture, off the main loop: if the driver takes its
    time (or never answers), the mixer carries on regardless."""
    t0 = time.monotonic()
    try:
        p.set_state(Gst.State.NULL)
    finally:
        dt = time.monotonic() - t0
        if dt > 3:
            log(f"camera: stopping the HDMI capture took {dt:.0f} s (the receiver driver was slow)")
        GLib.idle_add(lambda: (cam_sv.__setitem__("tearing", False), False)[1])


# ---- HDMI smoothness -------------------------------------------------------
# Is every HDMI picture shown once, in order? (hdmi_smooth.py): fingerprints
# where the pictures arrive and where the programme takes them. Measuring
# only: a fault in here is logged once and never touches the picture.
hdmi_meter = hdmi_smooth.Meter()
_hdmi_rows = hdmi_smooth.offsets(W, H)
_hdmi_fault = {"said": False}


def _hdmi_guard(fn):
    def probe(pad, info):
        try:
            fn(info.get_buffer())
        except Exception as e:
            if not _hdmi_fault["said"]:
                _hdmi_fault["said"] = True
                log(f"HDMI smooth: cannot measure ({e})")
        return Gst.PadProbeReturn.OK
    return probe


def _hdmi_print(buf):
    return hdmi_smooth.fingerprint(buf.extract_dup, W, _hdmi_rows)


_hdmi_captured = _hdmi_guard(lambda buf: hdmi_meter.captured(buf.offset))
_hdmi_taken = _hdmi_guard(
    lambda buf: hdmi_meter.taken(_hdmi_print(buf)) if state.get("camera") == "live" else None)

# ---- the frame store (frame_store.py) --------------------------------------
# Every HDMI picture once, in order. intervideosrc still beats the 40 ms and
# still hands over the latest picture; as each one leaves it, the next from the
# store goes on in its place, in the same thread and the same call, so there is
# no moment at which the two sides can race. Whenever the store has nothing to
# say (the slate, a source just gone, any fault in here) the picture goes
# through as it always did.
store = {"fs": None if a.no_frame_store else frame_store.FrameStore(), "lock": threading.Lock(),
         "pts": None, "own": False, "copy": False}


def _store_fault(e):
    store["fs"] = None
    if store.pop("cut", False):
        GLib.idle_add(keyframe)
    log(f"Frame store: off, back to the latest picture ({type(e).__name__}: {e})")


def _store_in(pad, info):
    """A picture from the HDMI input. From a source over 25 a second (an ATEM
    at 1080p50) every second one, always the same one of each pair."""
    buf = info.get_buffer()
    pts, last = buf.pts, store["pts"]
    if last is not None and 0 <= pts - last < 30 * Gst.MSECOND:
        return Gst.PadProbeReturn.OK
    store["pts"] = pts
    mark = None
    try:
        mark = _hdmi_print(buf)
        hdmi_meter.arrived(mark, time.monotonic())
    except Exception as e:
        if not _hdmi_fault["said"]:
            _hdmi_fault["said"] = True
            log(f"HDMI smooth: cannot measure ({e})")
    fs = store["fs"]
    if fs is not None:
        try:
            # Straight from the hardware, a picture held here would be one of
            # its few: past those pictures are lost. So it is copied.
            keep = buf.copy_deep() if store["copy"] else buf.copy()
            with store["lock"]:
                fs.put(keep, SYSCLOCK.get_time() / 1e6, mark)
        except Exception as e:
            _store_fault(e)
    return Gst.PadProbeReturn.OK


def _store_out(pad, info):
    """The programme's tick."""
    fs = store["fs"]
    if fs is None or store["own"]:
        return Gst.PadProbeReturn.OK
    try:
        buf = info.get_buffer()
        # When this tick was due, not when it got here: behind a busy encoder
        # ticks run late and then catch up, and the order must not notice.
        due = (prog.get_base_time() + buf.pts) / 1e6
        with store["lock"]:
            keep, first = fs.take(due)
            if keep is None:
                fs.showing(buf.copy())
        if keep is None:
            return Gst.PadProbeReturn.OK
        out = keep.copy()
        out.pts, out.dts, out.duration = buf.pts, buf.dts, buf.duration
    except Exception as e:
        _store_fault(e)
        return Gst.PadProbeReturn.OK
    if first and store.pop("cut", False):
        _cut_keyframe()                 # the first new picture after the slate
    store["own"] = True
    try:
        pad.push(out)
    finally:
        store["own"] = False
    return Gst.PadProbeReturn.DROP


def report_store():
    fs = store["fs"]
    if fs is not None:
        with store["lock"]:
            line, bad = fs.report()
        if line:
            log(line, routine="frame_store", notable=bad)
    return True


GLib.timeout_add_seconds(10, report_store)
_src_cam_pad = prog.get_by_name("src_cam").get_static_pad("src")
_src_cam_pad.add_probe(Gst.PadProbeType.BUFFER, _store_out)
_src_cam_pad.add_probe(Gst.PadProbeType.BUFFER, _hdmi_taken)       # what really goes on


# Where along the HDMI pipeline are they lost? Each stage's pictures, how old
# they are there (against the capture's own stamp), and the time in each
# converter. At the source also the step between the driver's stamps and
# between its numbers: 80 ms steps mean the driver itself delivered half.
_stages = []


def _stage_probe(p, el, pad):
    st = {"name": f"{el.get_factory().get_name()}{'' if pad.get_direction() == Gst.PadDirection.SRC else ' in'}",
          "n": 0, "age": 0.0, "worst": 0.0, "pts": None, "steps": {}, "seq": None, "seqs": {}}
    first = el.get_factory().get_name() == "v4l2src"

    def probe(pd, info):
        b = info.get_buffer()
        st["n"] += 1
        pts = b.pts
        if pts != Gst.CLOCK_TIME_NONE:
            age = (SYSCLOCK.get_time() - p.get_base_time() - pts) / 1e6
            st["age"] += age
            st["worst"] = max(st["worst"], age)
            if first:
                if st["pts"] is not None:
                    k = round((pts - st["pts"]) / 1e6 / 10) * 10
                    st["steps"][k] = st["steps"].get(k, 0) + 1
                if st["seq"] is not None:
                    k = b.offset - st["seq"]
                    st["seqs"][k] = st["seqs"].get(k, 0) + 1
                st["pts"], st["seq"] = pts, b.offset
        return Gst.PadProbeReturn.OK
    pad.add_probe(Gst.PadProbeType.BUFFER, probe)
    return st


def tap_stages(p):
    """In order from the source, following the links."""
    _stages.clear()
    srcs, it = [], p.iterate_sources()
    while True:
        ok, el = it.next()
        if ok != Gst.IteratorResult.OK:
            break
        srcs.append(el)
    # The capture, then (RGB) the copy's own source.
    for src in sorted(srcs, key=lambda e: e.get_name() == "camcopy"):
        pad = src.get_static_pad("src")
        while pad is not None:
            _stages.append(_stage_probe(p, pad.get_parent_element(), pad))
            peer = pad.get_peer()
            el = peer.get_parent_element() if peer is not None else None
            pad = el.get_static_pad("src") if el is not None else None
    log("HDMI stages: clock " + (p.get_pipeline_clock().get_name() if hasattr(p, "get_pipeline_clock") else "?"))


def report_stages():
    if _stages and _stages[0]["n"]:
        f = _stages[0]
        log("HDMI stages, pictures in 10 s and age: " + " > ".join(
            f"{s['name']} {s['n']} ({s['age'] / max(1, s['n']):.0f}/{s['worst']:.0f} ms)" for s in _stages)
            + f" | stamp steps ms {f['steps']}, number steps {f['seqs']}, load {os.getloadavg()[0]:.1f}",
            routine="hdmi_stages")
        for s in _stages:
            s.update(n=0, age=0.0, worst=0.0)
        f["steps"], f["seqs"] = {}, {}
    return True


GLib.timeout_add_seconds(10, report_stages)


def report_hdmi_smooth():
    line, bad = hdmi_meter.report()
    if line:
        log(line, routine="hdmi_smooth", notable=bad)
    return True


GLib.timeout_add_seconds(10, report_hdmi_smooth)


# ---- the camera input, supervised --------------------------------------------
# Every 2 s. Live but no frames for 3 s (a source that drops out does not
# always raise an error): fall back to the picture. On the fallback with an
# HDMI signal present: try the camera again - every 5 s, or every 30 s once it
# has failed 3 times in 2 minutes, when it is reported "unstable" (a flapping
# source, 19 Oct 2026: the driver re-locked every second) rather than
# hammering the driver.
# Pictures must run this long unbroken before the camera replaces the fallback
# picture: a Lynx Deck (a Pi) booting shows its own pictures for a few seconds
# at a time between HDMI mode changes, and 2 s let those on air (18 Dec 2026).
TAKE_HOLD = 10
# Pictures coming but never TAKE_HOLD s unbroken for this long: re-plug.
NEVER_STEADY = 45

cam_sv = {"started": 0.0, "frame": 0.0, "fails": deque(), "tried": 0.0,
          "parked": None, "tearing": False, "sig": deque(maxlen=3), "first": False,
          "boot": time.monotonic()}


def _cam_latency():
    """The camera pipeline's latency: how long a picture takes from capture
    to the programme. The HDMI sound is held back by the same (G8YTZ, 17 Dec
    2026: sound 400 ms early from a Lynx Deck over HDMI)."""
    p = pipes.get("cam")
    if p is None:
        return True                     # none now: it runs on for the next one
    # Asked while the slate is still up too: it once stopped then, and a
    # camera that took 10 s to settle had its sound 55 ms early for good
    # (GB3OO, 29 Dec 2026).
    q = Gst.Query.new_latency()
    if p.query(q):
        live, lo, hi = q.parse_latency()
        if not live or lo == 0:
            return True                 # not worked out yet (read 0 at times): again in 5 s
        lat = int(lo) + a.hdmi_sound_delay_ms * 1_000_000
        if abs(lat - cam_sv.get("latency", -1)) > 5_000_000:
            log(f"camera: pictures {lo / 1e6:.0f} ms behind capture"
                + (f", {a.hdmi_sound_delay_ms:+d} ms trim" if a.hdmi_sound_delay_ms else "")
                + ": the HDMI sound held back to match")
        cam_sv["latency"] = max(0, lat)
    return True                         # every 5 s: it can settle after the start


def _cam_frame(pad, info):
    """Each camera picture: when it came, and when the pictures last broke
    off (a gap of over 0.2 s at 25 frames a second), so "unbroken" means
    unbroken, not just seen at the last check."""
    now = time.monotonic()
    if now - cam_sv["frame"] > 0.2:
        cam_sv["gap"] = now
    cam_sv["frame"] = now
    return Gst.PadProbeReturn.OK


def tap_cam(p):
    it = p.iterate_elements()
    while True:
        ok, el = it.next()
        if ok != Gst.IteratorResult.OK:
            break
        if el.get_name() == "camgate":                  # before the gate: counts a parked capture too
            el.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, _cam_frame)
            el.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, _store_in)
        elif el.get_factory() and el.get_factory().get_name() == "v4l2src":
            el.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, _hdmi_captured)


def cam_unstable() -> bool:
    now = time.monotonic()
    f = cam_sv["fails"]
    while f and now - f[0] > 120:
        f.popleft()
    return len(f) >= 3


def cam_failed(why):
    cam_sv["fails"].append(time.monotonic())
    log(f"camera: {why} - fallback picture"
        + (" (HDMI signal unstable: retrying every 30 s)" if cam_unstable() else ""))
    park_camera()


def _replug(why="HDMI stuck unstable with a signal present"):
    """The ROCK's receiver can stay stuck after an upset (colour bars, bits
    of sound, a good signal locked) until the cable is pulled; writing the
    EDID again does the same as pulling it (18 Dec 2026)."""
    log(f"camera: {why} - writing the EDID again (as pulling the cable)")
    set_hdmi_edid(force=True)


def supervise_camera():
    if a.sim:
        return False
    now = time.monotonic()
    # The signal, read every 2 s, and acted on only when the last three
    # agree (about 4 s steady), never on one reading: while a source reboots
    # it comes and goes (18 Dec 2026).
    # The signal is asked for only with no capture running: never on air,
    # never while a new capture waits out its hold. On this driver each
    # query runs its lock-and-measure routine, and asked every 2 s while
    # streaming (from this morning) it set off "New format" and a capture
    # restart: an ATEM at 1080p50 glitching every few seconds, clean on main,
    # which asks only when off the camera (G8YTZ, 18 Dec 2026). A parked
    # capture is off air and must know the signal has settled before it is
    # stopped, so it is asked then.
    if state["camera"] == "live" or (pipes["cam"] is not None and cam_sv["parked"] is None):
        cam_sv["sig"].clear()
        sig = None
    else:
        sig = hdmi_signal()
        cam_sv["sig"].append(sig)
    steady = len(cam_sv["sig"]) == 3 and len(set(cam_sv["sig"])) == 1
    present = steady and sig
    fresh = now - cam_sv["frame"] < 1.0
    # Safety net: unstable (3 failures in 2 minutes) with a steady signal:
    # re-plug it from this end, at most once a minute.
    # (No earlier nudge after a Tx start: tried 18 Dec 2026, it rewrote the
    # EDID while a Lynx Deck was still booting, and the ROCK locked up 45 s
    # later as the Deck's player took over the HDMI output. A steady 40 s
    # after a ROCK reboot is fine; fewer EDID rewrites are safer.)
    if (state["camera"] != "live" and cam_unstable()
            and now - cam_sv.get("replug", -1e9) > 60 and present):
        cam_sv["replug"] = now
        cam_sv["fails"].clear()
        threading.Thread(target=_replug, daemon=True).start()
        return True
    p = cam_sv["parked"]
    if p is not None:
        if not fresh:
            cam_sv["parked_frames"] = now                 # pictures must run TAKE_HOLD s unbroken
        elif present and now - max(cam_sv["parked_frames"], cam_sv.get("gap", 0.0)) >= TAKE_HOLD:
            # its pictures came back by themselves: reopen it, nothing stopped
            cam_sv["parked"] = None
            pipes["cam"] = p
            _cut_keyframe()
            stop_bars()
            _gate(p, True)
            state["camera"] = "live"
            start_hdmi_sound(live=True)
            log("camera: pictures back (the HDMI capture was kept open)")
            return True
        if steady and not fresh and not cam_sv["tearing"]:
            # the signal has settled (there or gone) and no pictures: only
            # now stop the old capture, and in a thread of its own
            cam_sv["parked"] = None
            cam_sv["tearing"] = True
            threading.Thread(target=_teardown, args=(p,), daemon=True).start()
        return True
    if pipes["cam"] is not None:
        if pipes["bars"] is not None:
            # waiting to take over: pictures must run TAKE_HOLD s unbroken (a source
            # that is still booting comes and goes), then one clean cut
            if not fresh:
                cam_sv["run_since"] = None
            elif cam_sv.get("run_since") is None:
                cam_sv["run_since"] = now
            elif now - max(cam_sv["run_since"], cam_sv.get("gap", 0.0)) >= TAKE_HOLD:
                if store["fs"] is not None:
                    store["cut"] = True         # with the store's first picture
                else:
                    _cut_keyframe()
                stop_bars()
                _gate(pipes["cam"], True)
                state["camera"] = "live"
                start_hdmi_sound(live=True)
                log(f"camera: pictures steady for {TAKE_HOLD} s - the camera is back on air")
                return True
            if now - cam_sv["frame"] > 3 and now - cam_sv["started"] > 5:
                cam_failed("no frames for 3 s")
            elif (now - cam_sv["started"] > NEVER_STEADY
                    and now - cam_sv.get("replug", -1e9) > 120):
                # Pictures trickling in (they never stop for 3 s) but never
                # TAKE_HOLD s unbroken: "no frames for 3 s" never fires, so
                # the safety net above never arms, and the slate stayed up
                # for good until the cable was re-plugged (an ATEM, 18 Dec
                # 2026, 15:52). Re-plug from this end, every 2 min at most.
                # Judged by the frames alone: the receiver is not asked
                # while a capture runs (74d597a). Off the camera already, so
                # a good picture is never disturbed.
                cam_sv["replug"] = now
                threading.Thread(target=_replug, args=(
                    f"pictures never steady for {NEVER_STEADY} s",), daemon=True).start()
        elif now - cam_sv["frame"] > 3 and now - cam_sv["started"] > 5:
            cam_failed("no frames for 3 s")
        return True
    wait = 30 if cam_unstable() else 5
    if present and not cam_sv["tearing"] and now - cam_sv["tried"] >= wait:
        cam_sv["tried"] = now
        log("camera: HDMI signal steady - trying the camera")
        start_camera(bars=False)
    elif state["camera"] == "unstable" and not cam_unstable():
        state["camera"] = "bars"
    return True


def _snd_back():
    """4 s after HDMI sound is tried: say so once if it came back."""
    if snd_sv["live"] and snd_sv["buf"] > snd_sv["started"] and snd_sv.get("muted"):
        log("camera sound: HDMI sound back")
        snd_sv["muted"] = False
    return False


GLib.timeout_add(2000, supervise_camera)


def supervise_sound():
    """Twice a second: HDMI sound gone (a clip change, a still): silence in
    its place within 1.5 s; and HDMI tried again every second, so a new
    clip's sound is on air within about a second of arriving (G8YTZ, 17 Dec
    2026: it must change within a clip's 2 s lead-in; it took up to 20)."""
    if a.sim or state.get("camera") != "live":
        return True
    now = time.monotonic()
    if snd_sv["live"]:
        if now - snd_sv["buf"] > 1.5 and now - snd_sv["started"] > 1.5:
            snd_failed("nothing for 1.5 s")
    elif now - snd_sv["tried"] >= 1.0:
        # Silence in place of HDMI sound: try HDMI again, quietly; it says
        # so only when sound arrives.
        start_hdmi_sound(live=True)
    return True


GLib.timeout_add(500, supervise_sound)


# ---- the 2m receiver: a second sound track ---------------------------------
# The board's analogue input (the jack's mic ring) used at line level: its
# analogue gain at the minimum, where about +2 dBu is full scale. Then one
# side or both, a 4 kHz low-pass (speech from a 2m receiver needs no more,
# and the encoder spends nothing above it), a trim. The processing is one
# list (RX_CHAIN) so a limiter and a noise gate can join it.
rx_sv = {"live": False, "started": 0.0, "buf": 0.0, "tried": 0.0, "why": "starting"}


def rx_card():
    m = (re.search(r"CARD=([^,]+)", rxcfg["device"])
         or re.match(r"(?:plug)?hw:([^,]+)", rxcfg["device"]))
    return m.group(1) if m else ""


# Analogue gain controls to put at their minimum (mic amplifiers, PGAs,
# boosts), never the ADC's digital volume, which would only mute it.
RX_GAIN = re.compile(r"pga|mic|boost|channel capture volume", re.I)
RX_NOT = re.compile(r"digital|playback|dac|headphone|output|hpout|bias|detect|adc capture volume", re.I)


RX_AUTO = re.compile(r"\b(alc|agc)\b.*switch|noise gate switch", re.I)


def rx_unity(info):
    """For an amixer cget answer: (value, why) nearest 0 dB from the control's
    dB scale (ES8316 ADC PGA: value 1 is 0 dB, 0 is -3.5 dB), else the minimum."""
    lo = re.search(r"min=(-?\d+),max=(-?\d+)", info)
    if not lo:
        return None
    vmin, vmax = int(lo.group(1)), int(lo.group(2))
    db = {}
    ranges = re.findall(r"rangemin=(-?\d+),,rangemax=(-?\d+)\s*\|\s*dBscale-min=(-?[\d.]+)dB,step=(-?[\d.]+)dB", info)
    if not ranges:
        one = re.search(r"dBscale-min=(-?[\d.]+)dB,step=(-?[\d.]+)dB", info)
        if one:
            ranges = [(vmin, vmax, one.group(1), one.group(2))]
    for r0, r1, d0, st in ranges:
        for v in range(int(r0), int(r1) + 1):
            db[v] = float(d0) + (v - int(r0)) * float(st)
    if not db:
        return vmin, "minimum"
    v = min(db, key=lambda k: (abs(db[k]), k))
    return v, f"{db[v]:+.1f} dB"


def rx_mixer_setup():
    """The input at line level: each analogue gain at its minimum, then the
    keeper's own amixer commands. Every control and its value afterwards
    goes to /tmp/lynx-rx2m-mixer.txt, to see what a board offers."""
    card = rx_card()
    if not card or not shutil.which("amixer"):
        return
    def amixer(*args):
        try:
            return subprocess.run(["amixer", "-c", card, *args], capture_output=True,
                                  text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    done = []
    for line in amixer("controls").splitlines():
        m = re.match(r"numid=(\d+),.*name='([^']*)'", line)
        if not m or not RX_GAIN.search(m.group(2)) or RX_NOT.search(m.group(2)):
            continue
        info = amixer("cget", f"numid={m.group(1)}")
        if "type=BOOLEAN" in info and "boost" in m.group(2).lower():
            amixer("cset", f"numid={m.group(1)}", "off")
            done.append(f"{m.group(2)} off")
        elif "type=INTEGER" in info:
            v = rx_unity(info)
            if v is not None:
                amixer("cset", f"numid={m.group(1)}", str(v[0]))
                done.append(f"{m.group(2)} {v[0]} ({v[1]})")
    # The codec's own automatic level control and noise gate off: they would
    # pump the level and chop the receiver's noise (ES8316: ALC on, gate on).
    for line in amixer("controls").splitlines():
        m = re.match(r"numid=(\d+),.*name='([^']*)'", line)
        if m and RX_AUTO.search(m.group(2)) and "type=BOOLEAN" in amixer("cget", f"numid={m.group(1)}"):
            amixer("cset", f"numid={m.group(1)}", "off")
            done.append(f"{m.group(2)} off")
    try:
        extra = [str(c) for c in json.loads(rxcfg["amixer"] or "[]")]
    except ValueError:
        extra = []
    for cmd in extra:
        try:
            amixer(*shlex.split(cmd))
            done.append(cmd)
        except ValueError:
            pass
    try:
        Path("/tmp/lynx-rx2m-mixer.txt").write_text(amixer("contents"))
    except OSError:
        pass
    if not rx_sv.get("mixer_said"):
        log(f"2m receiver: card {card}: " + ("; ".join(done) if done else "no gain controls found"))
        rx_sv["mixer_said"] = True


def rx_chain(n):
    """Each receiver's filters, on mono float samples, before the gate: the
    band's high-pass and low-pass (speech: 250 Hz and 4 kHz, as Justin's
    ATEM has the 2m input), then the trim. Named, so the band and the trim
    change on air without rebuilding anything (rx_set_live)."""
    lo, hi = RX_BANDS.get(rxcfg.get("band"), RX_BANDS["speech"])
    return (f"audiocheblimit name=rxhp_{n} mode=high-pass cutoff={lo} poles=4 ! "
            f"audiocheblimit name=rxlp_{n} mode=low-pass cutoff={hi} poles=4 ! "
            f"volume name=rxtrim_{n} volume={10 ** (rxcfg['gain_db'] / 20):.4f}")


def rx_dynamics(n):
    """After the gate, as on the ATEM: compressor at -30 dBFS 2:1, make-up
    +10 dB, limiter at -12 dBFS, then the low-pass again for anything the
    limiter adds above 4 kHz. GStreamer's audiodynamic acts at once (no
    attack or release), unlike the ATEM's 1.4 ms and 93 ms."""
    return ("audiodynamic characteristics=soft-knee mode=compressor threshold=0.0316 ratio=0.5 ! "
            "volume volume=3.162 ! "
            "audiodynamic characteristics=hard-knee mode=compressor threshold=0.2512 ratio=0.0 ! "
            f"audiocheblimit name=rxlq_{n} mode=low-pass "
            f"cutoff={RX_BANDS.get(rxcfg.get('band'), RX_BANDS['speech'])[1]} poles=4")


# Where the input goes (Justin, 21 Dec 2026): "stereo", two receivers, the
# input's left on the programme's left and its right on the right; else one
# receiver (a mono mic input, the same on both sides of the capture, so the
# two are averaged) on the programme's left, right or both.
RX_STEREO_PICK = ("<<(float)1.0,(float)0.0>>", "<<(float)0.0,(float)1.0>>")
RX_MONO_PICK = "<<(float)0.5,(float)0.5>>"
RX_ROUTE = {"stereo": ((1.0, 0.0), (0.0, 1.0)),
            "left": ((1.0, 0.0),),
            "right": ((0.0, 1.0),),
            "both": ((1.0, 1.0),)}       # per branch: (programme left, right)


def rx_desc():
    """The input's two sides, each filtered, measured (level), gated (volume,
    driven by rx_gate_level) and through the dynamics, then onto the
    programme's left and right as set, summed."""
    parts = []
    route = RX_ROUTE.get(rxcfg["channel"], RX_ROUTE["stereo"])
    for n, to in enumerate(route):
        pick = RX_STEREO_PICK[n] if len(route) == 2 else RX_MONO_PICK
        out = f"<<(float){to[0]}>,<(float){to[1]}>>"
        parts.append(
            f"rxt. ! queue max-size-time=200000000 ! audioconvert mix-matrix=\"{pick}\" ! "
            f"audio/x-raw,format=F32LE,channels=1 ! {rx_chain(n)} ! "
            f"level name=rxlv_{n} interval=10000000 post-messages=true ! volume name=rxg_{n} ! "
            f"{rx_dynamics(n)} ! audioconvert mix-matrix=\"{out}\" ! "
            f"audio/x-raw,format=F32LE,channels=2,channel-mask=(bitmask)0x3 ! rxm.sink_{n} ")
    return (f"alsasrc device={rxcfg['device']} buffer-time=200000 latency-time=10000 ! "
            f"audio/x-raw,rate=48000,channels=2 ! audioconvert ! "
            f"audio/x-raw,format=F32LE,channels=2,channel-mask=(bitmask)0x3 ! tee name=rxt "
            + "".join(parts)
            + f"audiomixer name=rxm latency=20000000 ! audioconvert ! "
            f"audio/x-raw,channels=2,channel-mask=(bitmask)0x3 ! {UP2}audioresample ! {ACAPS} ! {Q} ! "
            f"interaudiosink channel=rx_a")


# The noise gate (Justin, 20 Dec 2026: "2m receivers produce a lot of hiss,
# even when muted"), set as his ATEM's: each side opens as soon as its peak
# reaches the threshold (-50 dBFS) and closes once it falls 3 dB below,
# fading in over 1.4 ms and out over 93 ms to 60 dB down (volume under a
# GstController ramp, so neither clicks). Measured every 10 ms.
RX_HOLD, RX_ATTACK, RX_RELEASE, RX_HYST, RX_RANGE_DB = 0.0, 0.0014, 0.093, 3.0, 60.0


def rx_gated():
    return rxcfg["gate_db"] > -90
RX_SHUT = 10 ** (-RX_RANGE_DB / 20) / 10        # volume 0..10 maps to 0..1


def rx_gate_setup(p):
    rx_sv["gates"] = [None, None]
    for n in (0, 1):
        vol = p.get_by_name(f"rxg_{n}")
        if vol is None:
            continue
        g = {"vol": vol, "open": not rx_gated(), "below": None, "peak": -96.0, "cs": None}
        if rx_gated():
            cs = GstController.InterpolationControlSource()
            cs.set_property("mode", GstController.InterpolationMode.LINEAR)
            vol.add_control_binding(GstController.DirectControlBinding.new(vol, "volume", cs))
            cs.set(0, RX_SHUT)
            g["cs"] = cs
        rx_sv["gates"][n] = g
    rx_sv["pipe"] = p


def rx_gate_level(msg):
    """A level message from one side: its peak, and the gate's decision."""
    src = msg.src.get_name() if msg.src else ""
    if not src.startswith("rxlv_") or not rx_sv.get("gates"):
        return
    m = re.search(r"peak=\([A-Za-z]+\)[<{]\s*([-\d.e+inf]+)", msg.get_structure().to_string())
    g = rx_sv["gates"][int(src[-1])]
    if not m or g is None:
        return
    try:
        peak = max(float(m.group(1)), -96.0)
    except ValueError:
        peak = -96.0
    g["peak"] = peak
    if g["cs"] is None:
        return
    now = time.monotonic()
    want = g["open"]
    if peak >= rxcfg["gate_db"]:
        want, g["below"] = True, None
    elif g["open"] and peak < rxcfg["gate_db"] - RX_HYST:
        g["below"] = g["below"] or now
        if now - g["below"] >= RX_HOLD:
            want = False
    if want != g["open"]:
        g["open"] = want
        p = rx_sv.get("pipe")
        clock = p.get_clock() if p else None
        if clock is None:
            return
        t = clock.get_time() - p.get_base_time()
        # Where the last ramp had got to, worked out here: asking the control
        # source (get_value) prints a PyGObject warning every time on the ROCK.
        r = g.get("ramp")
        if r and t < r[1]:
            cur = r[2] + (r[3] - r[2]) * (t - r[0]) / max(1, r[1] - r[0])
        else:
            cur = r[3] if r else (RX_SHUT if want else 0.1)
        end, to = t + int((RX_ATTACK if want else RX_RELEASE) * 1e9), (0.1 if want else RX_SHUT)
        g["ramp"] = (t, end, cur, to)
        g["cs"].unset_all()
        g["cs"].set(t, cur)
        g["cs"].set(end, to)


def rx_state(live, why=""):
    if live != rx_sv["live"] or why != rx_sv["why"]:
        log("2m receiver: sound arriving" if live else f"2m receiver: silence ({why})")
    rx_sv.update(live=live, why=why)
    state["rx2m"] = {"live": live, "why": why}
    rx_sv["gates"] = rx_sv.get("gates") if live else []


def stop_rx():
    if pipes["rx"]:
        pipes["rx"].set_state(Gst.State.NULL)
        pipes["rx"] = None


def start_rx(live=True):
    """The 2m track's sound: the input if live, else silence. The mixer in
    the programme must always be fed, as the inputs' sound is: an input
    that sends nothing holds the muxer up."""
    stop_rx()
    rx_sv.update(trying=live, tried=time.monotonic())
    if live:
        rx_mixer_setup()
    desc = rx_desc() if live else (f"audiotestsrc is-live=true wave=silence ! {ACAPS} ! {Q} ! "
                                   f"interaudiosink channel=rx_a")
    try:
        p = launch_input(desc)
    except GLib.Error as e:
        if not live:
            raise
        return rx_failed(f"cannot build: {e.message}")
    watch(p, "rx")
    pipes["rx"] = p
    if live:
        rx_gate_setup(p)
    else:
        rx_sv["gates"] = []
    rx_sv.update(started=time.monotonic(), buf=0.0)
    sink = p.get_by_name("ab_rx")
    if live and sink is not None:
        sink.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER,
            lambda pad, info: (rx_sv.__setitem__("buf", time.monotonic()),
                               Gst.PadProbeReturn.OK)[1])
    if p.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE and live:
        return rx_failed("would not start")
    return False


def rx_failed(why):
    """No sound from the input: silence in its place, the input tried again
    every 10 s by supervise_rx."""
    rx_state(False, why)
    start_rx(live=False)
    return False


def supervise_rx():
    now = time.monotonic()
    if rx_sv.get("trying"):
        if rx_sv["buf"] > rx_sv["started"]:
            if now - rx_sv["buf"] > 3:
                rx_failed("nothing from the input for 3 s")
            elif not rx_sv["live"]:
                rx_state(True)
            if rx_sv["live"] and rx_sv.get("gates"):
                state["rx2m"]["sides"] = [{"peak": round(g["peak"], 1), "open": g["open"]}
                                          if g else None for g in rx_sv["gates"]]
        elif now - rx_sv["started"] > 5:
            rx_failed("nothing from the input")
    elif rxcfg["device"] and now - rx_sv["tried"] >= 10:
        start_rx(live=True)
    return True


def rx_set_live():
    """The band, the trim and the gate changed in the running input, nothing
    rebuilt. False if the input is not running live."""
    p = pipes.get("rx")
    if not p or not rx_sv.get("live") or p.get_by_name("rxhp_0") is None:
        return False
    lo, hi = RX_BANDS.get(rxcfg.get("band"), RX_BANDS["speech"])
    for n in (0, 1):
        for name, prop, val in ((f"rxhp_{n}", "cutoff", float(lo)), (f"rxlp_{n}", "cutoff", float(hi)),
                                (f"rxlq_{n}", "cutoff", float(hi)),
                                (f"rxtrim_{n}", "volume", 10 ** (rxcfg["gain_db"] / 20))):
            el = p.get_by_name(name)
            if el is not None:
                el.set_property(prop, val)
    return True


def rx_reconfigure(new):
    """New settings from the page, on air. The band, the trim and the gate
    change in the running input; only a new device, a new channel layout or
    switching on and off rebuild the input's own pipeline. Rebuilding it
    cost an off-air glitch about one time in five on GB3JT (Justin, 21 Dec
    2026), so it is kept to the changes that need it. The programme itself
    is never rebuilt."""
    old = dict(rxcfg)
    rxcfg.update(new)
    rx_sv["mixer_said"] = False
    keep = ("device", "channel", "amixer")
    same_gate = (old["gate_db"] > -90) == (rxcfg["gate_db"] > -90)    # gate on or off: rebuilt
    if rxcfg["device"] and same_gate and all(old.get(k) == rxcfg.get(k) for k in keep) and rx_set_live():
        log(f"analogue input (live): {rxcfg['band']}, gate {rxcfg['gate_db']:g} dBFS, "
            f"trim {rxcfg['gain_db']:g} dB")
        return False
    t0 = time.monotonic()
    if rxcfg["device"]:
        log(f"analogue input: {rxcfg['device']}, {rxcfg['channel']}, {rxcfg['band']}, gate {rxcfg['gate_db']:g} dBFS"
            f", trim {rxcfg['gain_db']:g} dB")
        rx_sv["live"] = False
        start_rx(live=True)
        log(f"analogue input: rebuilt in {time.monotonic() - t0:.2f} s")
    else:
        log("2m receivers: off")
        start_rx(live=False)
        rx_sv.update(trying=False, live=False)
        state["rx2m"] = {"live": False, "why": "off"}
    return False


state["rx2m"] = {"live": False, "why": "starting" if rxcfg["device"] else "off"}
GLib.timeout_add(1000, supervise_rx)


# ---- smoothness: does every frame arrive on time? -------------------------
# A jerk on a pan with nothing late in the stream means a frame was shown
# twice (or skipped) before the encoder ever saw it: the Media player's
# decode fell behind and intervideosrc repeated the last picture. Count the
# frames reaching each side and the gaps between them, by the wall clock.
smooth = {"med": {"n": 0, "slow": 0, "worst": 0.0, "t": None},
          "prog": {"n": 0, "slow": 0, "worst": 0.0, "t": None}}


def _tick(key):
    s = smooth[key]
    now = time.monotonic()
    if s["t"] is not None:
        gap = now - s["t"]
        s["worst"] = max(s["worst"], gap)
        if gap > 0.060:                      # 1.5 frames at 25 fps
            s["slow"] += 1
    s["t"] = now
    s["n"] += 1


def tap_smooth(p):
    """Watch the frames leaving a Media player pipeline."""
    it = p.iterate_elements()
    while True:
        ok, el = it.next()
        if ok != Gst.IteratorResult.OK:
            break
        if el.get_factory() and el.get_factory().get_name() == "intervideosink":
            el.get_static_pad("sink").add_probe(
                Gst.PadProbeType.BUFFER, lambda pad, info: (_tick("med"), Gst.PadProbeReturn.OK)[1])


def report_smooth():
    m, g = smooth["med"], smooth["prog"]
    if m["n"] or m["slow"]:
        log(f"smooth: media decoded {m['n']} frames in 10 s, gaps >60 ms {m['slow']} "
            f"(longest {m['worst'] * 1000:.0f} ms)  |  to encoder {g['n']}, gaps {g['slow']} "
            f"(longest {g['worst'] * 1000:.0f} ms)",
            routine="smooth", notable=bool(m["slow"] or g["slow"]))
    for s in (m, g):
        s.update(n=0, slow=0, worst=0.0)
    return True


GLib.timeout_add_seconds(10, report_smooth)


def load(name):
    """Play <name> in the Media player. Runs on the main loop."""
    desc, kind = media_desc(name)
    if not desc:
        log(f"media: {name}: {kind}")
        state["media_state"] = f"error: {kind}"
        return False
    if pipes["med"]:
        pipes["med"].set_state(Gst.State.NULL)
    try:
        p = launch_input(desc)
    except GLib.Error as e:
        log(f"media: {name}: cannot build the player ({e.message})")
        state["media_state"] = f"error: {e.message}"
        return False
    watch(p, "med")
    tap_smooth(p)
    pipes["med"] = p
    p.set_state(Gst.State.PLAYING)
    state.update(media=name, kind=kind, media_state="playing")
    log(f"media: playing {name} ({kind})")
    return False


def load_black():
    if pipes["med"]:
        pipes["med"].set_state(Gst.State.NULL)
    p = launch_input(f"videotestsrc is-live=true pattern=black ! {VCAPS} ! "
                     f"intervideosink channel=med " + silence())
    pipes["med"] = p
    p.set_state(Gst.State.PLAYING)
    return False


def take(which):
    if which not in vpads or which == state["on"]:
        return False
    vsel.set_property("active-pad", vpads[which])
    for name, pad in apads.items():
        pad.set_property("mute", name != which)
    rcs["force_key"] = True                          # the controller plans for it
    ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
    enc.get_static_pad("src").send_event(ev)
    state["on"] = which
    state["cuts"] += 1
    log(f"cut -> {which}")
    sound_layout()
    return False


def shutdown(*_):
    log("stopping")
    for p in [prog] + [x for x in pipes.values() if x]:
        p.set_state(Gst.State.NULL)
    loop.quit()
    return False


for sig in (signal.SIGINT, signal.SIGTERM):
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, shutdown)


def on_msg(bus, msg, name, pipe):
    # A pipeline that has been replaced can still deliver a late error;
    # it no longer matters, and acting on it restarts the wrong thing.
    if name != "prog" and pipe is not pipes.get(name):
        return
    if msg.type == Gst.MessageType.ERROR:
        err, dbg = msg.parse_error()
        log(f"{name} ERROR: {err.message}")
        if name == "prog":
            shutdown()                              # the encoder side: fatal
        elif name == "cam":
            GLib.idle_add(cam_failed, "no usable HDMI signal")
        elif name == "cam_snd":
            GLib.idle_add(snd_failed, err.message)
        elif name == "rx":
            GLib.idle_add(rx_failed, err.message)
        elif name == "med":
            state["media_state"] = f"error: {err.message}"
            GLib.idle_add(load_black)
    elif msg.type == Gst.MessageType.ELEMENT and name == "rx":
        rx_gate_level(msg)
    elif msg.type == Gst.MessageType.EOS and name == "med":
        if pipes["med"]:
            pipes["med"].seek_simple(Gst.Format.TIME,
                                     Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, 0)


watch(prog, "prog")    # registered before the inputs start


# ---- bitrate trim ------------------------------------------------------------
# Thresholds as fractions of the slack: act at half, harder below a
# quarter, release above 85%. (Fixed at 1.0/0.5/1.6 s they suited a 2 s
# slack, but with 0.4 s the trim sat at its floor permanently.)
TRIM_FLOOR = 1.0   # trim off: its live rate changes made the encoder re-settle; headroom + tsprio do the job
TRIM_LOW, TRIM_VERY_LOW, TRIM_HIGH = 0.5 * a.slack, 0.25 * a.slack, 0.85 * a.slack
trim = {"f": 1.0, "last_down": 0.0, "last_up": 0.0, "quiet_since": None, "prev": None}


def set_rate(f):
    bps = int(a.bps * f) + (a.video_bonus_stereo if bonus["on"] else 0)
    if a.sim:
        enc.set_property("bitrate", max(1, bps // 1000))      # x265enc: kb/s
    else:
        enc.set_property("bps", bps)
        enc.set_property("bps-max", bps)
    state["trim"] = round((1 - f) * 100)


def trim_tick():
    now = time.time()
    try:
        with open(a.buffer_json) as fh:
            b = json.load(fh)
        fresh = now - b.get("time", 0) < 3
    except Exception:
        b, fresh = {}, False
    f = trim["f"]
    if not fresh:
        trim["quiet_since"] = trim["quiet_since"] or now
        if f < 1.0 and now - trim["quiet_since"] > 5 and now - trim["last_up"] > 3:
            f = min(1.0, f + 0.05)                            # no reading: drift back
            trim["last_up"] = now
    else:
        trim["quiet_since"] = None
        slack = b.get("slack")
        # A cut takes a second or two to show in the buffer, so only cut
        # again while the slack is still falling - not once it is recovering.
        falling = trim["prev"] is None or slack is None or slack <= trim["prev"] + 0.02
        trim["prev"] = slack
        if slack is not None and slack < TRIM_LOW and falling and now - trim["last_down"] > 1:
            f = max(TRIM_FLOOR, f - (0.2 if slack < TRIM_VERY_LOW else 0.1))
            trim["last_down"] = now
        elif slack is not None and slack > TRIM_HIGH and f < 1.0 and now - trim["last_up"] > 3:
            f = min(1.0, f + 0.05)
            trim["last_up"] = now
    if abs(f - trim["f"]) > 1e-6:
        trim["f"] = round(f, 2)
        set_rate(trim["f"])
        log(f"trim: {state['trim']}% below target "
            f"(slack {b.get('slack', 'n/a')} s)" if state["trim"] else "trim: back to full rate")
    return True


GLib.timeout_add(500, trim_tick)


# ---- control -----------------------------------------------------------------
PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Lynx-Tx switcher</title>
<style>body{background:#1a1a2e;color:#e0e0e0;font-family:system-ui,sans-serif;padding:1.2em}
button{font-size:1.6em;padding:1.2em;margin:.3em;border-radius:12px;border:3px solid #3a4a63;
background:#16213e;color:#e0e0e0;min-width:8em}button.on{border-color:#e53935;background:#7f1d1d}</style>
</head><body><h2>Lynx-Tx switcher</h2>
<button id="cam" onclick="t('cam')">Camera</button><button id="med" onclick="t('med')">Media</button>
<p id="i"></p><script>
async function t(s){await fetch('/take?src='+s,{method:'POST'});setTimeout(p,150)}
async function p(){try{const j=await(await fetch('/status')).json();
for(const b of['cam','med'])document.getElementById(b).classList.toggle('on',j.on===b);
document.getElementById('i').textContent='Media: '+(j.media||'none')+' - camera: '+j.camera}
catch(e){document.getElementById('i').textContent='not running'}}
document.addEventListener('keydown',e=>{if(e.key==='1')t('cam');if(e.key==='2')t('med')});
p();setInterval(p,1000)</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *x):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/status":
            # how long since the main loop last ticked: a frozen loop (a
            # driver call that never returns) shows here, as this answers
            # from a thread of its own
            st = dict(state, loop_age=round(time.monotonic() - heartbeat["t"], 1),
                      told_51=bool(hdmi_snd.get("told_51")))
            self._send(200, json.dumps(st))
        elif path == "/chat":
            self._send(200, json.dumps(chat.report() if chat else {"room": "", "recent": [], "hidden": [],
                                                                    "error": "chat not available"}))
        elif path == "/":
            self._send(200, PAGE, "text/html")
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/take":
            src = (q.get("src") or [""])[0]
            if src not in ("cam", "med"):
                return self._send(400, '{"error":"src must be cam or med"}')
            GLib.idle_add(take, src)
            return self._send(200, json.dumps({"taking": src}))
        if u.path in ("/chat", "/chat/hide", "/chat/show"):
            if chat is None:
                return self._send(503, '{"error":"chat not available"}')
            if u.path == "/chat":
                room = (q.get("room") or [""])[0]
                GLib.idle_add(chat.follow, room)
                return self._send(200, json.dumps({"room": room}))
            name = (q.get("name") or [""])[0].strip()
            if not name:
                return self._send(400, '{"error":"name needed"}')
            GLib.idle_add(chat.hide, name, u.path == "/chat/hide")
            return self._send(200, json.dumps({"name": name, "hidden": u.path == "/chat/hide"}))
        if u.path == "/rx2m":
            # The 2m receivers' settings, changed on air (JSON body: device,
            # "" for off; channel; gain_db; gate_db; amixer, a JSON list).
            try:
                n = int(self.headers.get("Content-Length") or 0)
                msg = json.loads(self.rfile.read(n) or b"{}") if n else {}
                new = {"device": str(msg.get("device") or ""),
                       "channel": str(msg.get("channel") or "stereo"),
                       "gain_db": float(msg.get("gain_db") or 0.0),
                       "gate_db": float(msg.get("gate_db", -50.0)),
                       "band": str(msg.get("band") or "speech"),
                       "amixer": json.dumps([str(c) for c in (msg.get("amixer") or [])])}
            except (ValueError, OSError, TypeError):
                return self._send(400, '{"error":"JSON body needed"}')
            if new["channel"] not in RX_ROUTE or new["band"] not in RX_BANDS or not re.match(r"^[A-Za-z0-9_:=,.-]*$", new["device"]):
                return self._send(400, '{"error":"bad channel or device"}')
            GLib.idle_add(rx_reconfigure, new)
            return self._send(200, json.dumps({"rx2m": new}))
        if u.path == "/sound":
            # Lynx signalling: a source tells the Tx what its programme's
            # sound is (5.1 or stereo), for the input it feeds.
            try:
                n = int(self.headers.get("Content-Length") or 0)
                msg = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except (ValueError, OSError):
                return self._send(400, '{"error":"JSON body needed"}')
            ok, why = sound_signal(msg, self.client_address[0])
            # and what the Tx hears: seconds of pure digital silence on the
            # HDMI input (None if not capturing), so a source can tell that
            # its sound is not getting through (18 Dec 2026)
            now = time.monotonic()
            silent = None
            if now - hdmi_snd.get("captured_at", 0.0) < 2.0:
                silent = round(now - hdmi_snd.get("heard_at", hdmi_snd.get("cap_since", now)), 1)
            return self._send(200 if ok else 400, json.dumps({"ok": ok, "why": why, "silent_s": silent}))
        if u.path == "/syslog":
            try:
                lynx_syslog.configure((q.get("server") or [""])[0], "lynx-mixer")
            except ValueError as e:
                return self._send(400, json.dumps({"error": str(e)}))
            return self._send(200, json.dumps({"server": lynx_syslog.server()}))
        if u.path == "/replug":
            # The same as pulling the HDMI cable and putting it back: the
            # source reads this Tx's EDID afresh. Asked by a Lynx Deck that
            # finds the ROCK's own default EDID ("RK-UHD") on its cable, a
            # stale copy a Pi keeps until a hot-plug (G8YTZ, 18 Dec 2026).
            # At most once a minute, whoever asks.
            now = time.monotonic()
            if now - cam_sv.get("replug", -1e9) < 60:
                return self._send(429, '{"replug": false, "why": "done within the last minute"}')
            cam_sv["replug"] = now
            src = (q.get("src") or [""])[0][:40] or self.client_address[0]
            threading.Thread(target=_replug, args=(f"asked by {src}",), daemon=True).start()
            return self._send(200, '{"replug": true}')
        if u.path == "/keyframe":
            GLib.idle_add(keyframe)
            return self._send(200, '{"keyframe": true}')
        if u.path == "/load":
            name = os.path.basename((q.get("file") or [""])[0])
            if not name or not (MEDIA_DIR / name).is_file():
                return self._send(404, '{"error":"no such file"}')
            GLib.idle_add(load, name)
            return self._send(200, json.dumps({"loading": name}))
        self._send(404, '{"error":"not found"}')


def keyframe():
    """A keyframe now: when the transmitter keys up mid-stream, the receiver
    then locks at once instead of waiting for the next one in the GOP."""
    ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
    enc.get_static_pad("src").send_event(ev)
    if rc is not None:
        rcs["force_key"] = True
    log("keyframe requested")
    return False


def serve():
    try:
        ThreadingHTTPServer(("0.0.0.0", a.port), Handler).serve_forever()
    except OSError as e:
        log(f"no control port {a.port}: {e}")


threading.Thread(target=serve, daemon=True).start()

# ---- go --------------------------------------------------------------------
heartbeat = {"t": time.monotonic()}
GLib.timeout_add(1000, lambda: (heartbeat.__setitem__("t", time.monotonic()), True)[1])
set_hdmi_edid()
announce_tx()
GLib.timeout_add(30000, announce_tx)
start_camera(bars=False)
start_rx(live=False)                     # silence first; the input once the programme runs
if rxcfg["device"]:
    GLib.timeout_add(2000, lambda: start_rx(live=True))
if a.media:
    load(a.media)
else:
    load_black()
if prog.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
    log("could not start the encoder side")
    sys.exit(1)
GLib.timeout_add(1000, lambda: take(a.start))
if chat and a.chat_room:
    GLib.timeout_add(5000, chat.follow, a.chat_room)    # the picture first
if a.seconds:
    GLib.timeout_add(a.seconds * 1000, shutdown)
log(f"running; control on port {a.port}")
loop.run()
