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
  POST /take?src=cam|med|s1..s4 a clean cut (s1 to s4: the SRT inputs, --srt-config)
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
def _pin_malloc():
    """glibc's malloc, pinned before any thread starts: blocks over 1 MB are
    mapped and handed back the moment they are freed, and the heaps are
    four. By default glibc raises its mmap threshold after the first big
    block is freed, and 4K pictures (16.6 MB) then pile up in per-thread
    heaps (Orange Pi, 14 Dec 2026)."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(-3, 1 << 20)     # M_MMAP_THRESHOLD
        libc.mallopt(-1, 4 << 20)     # M_TRIM_THRESHOLD
        libc.mallopt(-8, 4)           # M_ARENA_MAX
    except (OSError, AttributeError):
        pass


_pin_malloc()

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--media-dir", default="/srv/lynxdeck/media")
ap.add_argument("--media", default="", help="clip to load at start (name in --media-dir)")
ap.add_argument("--start", default="cam", help="cam, med or an SRT input's id (s1 to s4)")
ap.add_argument("--srt-config", default="",
                help="JSON list of SRT inputs: [{id, name, port, latency, passphrase}]; each "
                     "listens on its port and decodes whatever arrives, ready to cut to")
ap.add_argument("--srt-sig", default="", help="ignored: lets Lynx-Tx see a change of inputs")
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
ap.add_argument("--audio-bitrate-stereo", type=int, default=192000,
                help="5.1 mode: the AC-3 2.0 rate, sent while a stereo source is on air")
ap.add_argument("--audio-format", choices=("stereo", "5.1"), default="stereo",
                help="stereo: AAC, as always; 5.1: AC-3 (Dolby Digital), six channels")
ap.add_argument("--width", type=int, default=3840)
ap.add_argument("--height", type=int, default=2160)
ap.add_argument("--video-device", default="/dev/video0")
ap.add_argument("--audio-device", default="hw:CARD=rockchiphdmiin,DEV=0")
ap.add_argument("--port", type=int, default=8090)
ap.add_argument("--cam-scale", choices=("cpu", "vpu"), default="cpu",
                help="a camera of another size than the programme: scaled by the processor, "
                     "or through the video engine (H.264 there and back, its decoder scaling)")
ap.add_argument("--sim", action="store_true", help="software stand-ins, any machine")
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
a = ap.parse_args()

STILL_EXT = {".png", ".jpg", ".jpeg", ".bmp"}


def log(*x):
    print("[switcher]", *x, file=sys.stderr, flush=True)


Gst.init(None)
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
MEDIA_DIR = Path(a.media_dir)
loop = GLib.MainLoop()
source_ch = {}                               # channels each source carries; 2 if unknown
state = {"on": None, "media": "", "kind": "", "camera": "starting",
         "media_state": "empty", "cuts": 0, "trim": 0, "inputs": {}}

# The SRT inputs (G8YTZ, 12 Dec 2026): up to four, s1 to s4, each a
# listener that a Lynx Rx, a Remote Rx, a Lynx Deck or anything sending a
# transport stream over SRT calls. Each is decoded all the time, like the
# camera and the Media player, so a cut to one is instant.
SRT_INPUTS = []
if a.srt_config:
    try:
        with open(a.srt_config) as fh:
            for i, x in enumerate(json.load(fh)[:4], 1):
                if x.get("enabled", True) and int(x.get("port") or 0):
                    SRT_INPUTS.append({"id": f"s{i}", "name": str(x.get("name") or f"SRT {i}"),
                                       "port": int(x["port"]),
                                       "latency": int(x.get("latency") or 500),
                                       "passphrase": str(x.get("passphrase") or ""),
                                       # listener: the source calls us on port;
                                       # caller: we dial host:port (a hub, a
                                       # remote receiver), with a stream id
                                       "mode": "caller" if x.get("mode") == "caller" else "listener",
                                       "host": str(x.get("host") or ""),
                                       "streamid": str(x.get("streamid") or "")})
    except Exception as e:
        print(f"[switcher] SRT inputs: cannot read {a.srt_config}: {e}", file=sys.stderr)
CHANNELS = ["cam", "med"] + [x["id"] for x in SRT_INPUTS]


# ---- inputs -------------------------------------------------------------
def silence():
    return f"audiotestsrc is-live=true wave=silence ! {ACAPS} ! interaudiosink channel=med_a"


def camera_desc(bars):
    if bars:
        # The fallback with no HDMI signal: the station test card if it is in
        # the media library, else plain 100% bars - either drawn ONCE and held.
        # Redrawing bars at 4K 25 times a second cost most of a core.
        card = MEDIA_DIR / a.fallback_image
        if a.fallback_image and card.is_file():
            q = str(card).replace('"', '\\"')
            still = f'filesrc location="{q}" ! decodebin'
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
    if cw and (cw, ch) != (W, H):
        # The programme size is fixed (Programme size: Always 1080 or 4K) and
        # the camera sends another: scale it, as clips are.
        cam = f"video/x-raw,format=NV16,width={cw},height={ch},framerate=25/1"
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
                f"{VCAPS},pixel-aspect-ratio=1/1 ! {Q} ! intervideosink channel=cam "
                f"alsasrc device={a.audio_device} buffer-time=200000 latency-time=10000 ! "
                f"audio/x-raw,rate=48000,channels=2 ! {UP2}audioresample ! {ACAPS} ! "
                f"{Q} ! interaudiosink channel=cam_a")
    return (f"v4l2src device={a.video_device} ! {VCAPS} ! {Q} ! intervideosink channel=cam "
            f"alsasrc device={a.audio_device} buffer-time=200000 latency-time=10000 ! "
            f"audio/x-raw,rate=48000,channels=2 ! {UP2}audioresample ! {ACAPS} ! "
            f"{Q} ! interaudiosink channel=cam_a")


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
        dec = (f"mppvideodec format=NV16 width={W} height={H} fast-mode=false ! videorate ! videoscale ! "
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
# A ceiling (LOOK + 1.5 s): unbounded, a stall after it (the muxer waiting
# for sound) heaped up 4K pictures until the kernel killed Lynx-Tx for
# memory, every 30 s (2.1 GB peak, Orange Pi, 14 Dec 2026). Full, it holds
# the source back instead.
LOOK_Q = (f"queue max-size-time={int((LOOK + 1.5) * 1e9)} max-size-bytes=0 max-size-buffers=0 "
          f"min-threshold-time={int(LOOK * 1e9)} ! ") if LOOK > 0 else ""
prog = Gst.parse_launch(
    f"input-selector name=vsel ! gdkpixbufoverlay name=chatov location={CHAT_BLANK} ! "
    f"identity name=vstamp ! {LOOK_Q}{VCAPS} ! {encode} ! "
    f"h265parse config-interval=-1 ! {Q} ! mux. "
    f"audiomixer name=amix latency=100000000 start-time-selection=first ! {ACAPS} ! {LOOK_Q}"
    + (AOUT.replace("{Q}", Q) if AOUT else f"audioconvert ! {AENC} ! {Q} ! mux. ") +
    f"mpegtsmux name=mux{' alignment=7' if a.udp else ''} ! {sink} "
    f"intervideosrc name=src_cam channel=cam timeout=10000000000 ! {VCAPS} ! vsel. "
    f"intervideosrc name=src_med channel=med timeout=10000000000 ! {VCAPS} ! vsel. "
    + "".join(f"intervideosrc name=src_{ch} channel={ch} timeout=1000000000 ! {VCAPS} ! vsel. "
              for ch in CHANNELS[2:])
    + "".join(ASRC.format(ch=ch, caps=ACAPS) + f" ! {ACAPS} ! amix.sink_{n} "
              for n, ch in enumerate(CHANNELS)))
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
    if asel.get_property("active-pad") != pad:
        asel.set_property("active-pad", pad)
        log(f"sound out: {state['sound']} ({state['on']}, {ch} channels)")
    return False
asrcs = {ch: prog.get_by_name(f"asrc_{ch}") for ch in CHANNELS}
a_next = {ch: None for ch in CHANNELS}


a_seen = {}                      # input -> when its sound last reached on_audio


def cma_free():
    """Free CMA, the contiguous memory the hardware decoder draws on."""
    try:
        with open("/proc/meminfo") as f:
            m = dict(line.split(":", 1) for line in f)
        return f"CMA free {int(m['CmaFree'].split()[0]) // 1024} of {int(m['CmaTotal'].split()[0]) // 1024} MB"
    except (OSError, KeyError, ValueError):
        return "CMA not known"


def on_audio(sink, data):
    """An input's sound, just played out on the system clock: stamp it with
    that clock time, in the programme's running time, and hand it over."""
    p, ch = data
    sample = sink.emit("pull-sample")
    a_seen[ch] = time.monotonic()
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
    if ch not in ("cam", "med"):
        # An SRT input's sinks play a whole pipeline latency (the SRT
        # latency and the decoder's) after its running time, which the sum
        # above leaves out: its sound was stamped a second early, the mixer
        # dropped it as late, and the programme was silent (bench, 12 Dec
        # 2026). The sink has just played it, so stamp it with the clock now;
        # its pictures are held back by the same latency, so they still match.
        pts = SYSCLOCK.get_time() - pb + A_LEAD
        # Sound that reaches us in a clump must not be stamped all at the
        # same moment: each piece follows the last unless the two have
        # drifted more than 150 ms apart (then it starts afresh). Stamped
        # all at once, most of each clump was dropped below as "behind",
        # and music broke up (GB3OO's feed on GB3JT, 12 Dec 2026).
        nxt = a_next[ch]
        if nxt is not None and abs(pts - nxt) < 150 * Gst.MSECOND:
            pts = nxt
    if pts < 0:
        return Gst.FlowReturn.OK                     # from before the programme started
    nxt = a_next[ch]
    if nxt is not None and pts < nxt:
        if nxt - pts > 2 * FRAME:
            return Gst.FlowReturn.OK                 # behind what was already sent: drop
        pts = nxt                                    # a hair behind: butt it on
    out = buf.copy()
    out.pts, out.dts = pts, Gst.CLOCK_TIME_NONE
    a_next[ch] = pts + (buf.duration if buf.duration != Gst.CLOCK_TIME_NONE else 0)
    asrcs[ch].emit("push-buffer", out)
    return Gst.FlowReturn.OK


def launch_input(desc):
    """Build an input pipeline (camera or media player): on the system clock,
    its sound handed over by on_audio."""
    for ch in CHANNELS:
        desc = desc.replace(f"interaudiosink channel={ch}_a", ASINK.format(ch=ch))
    p = Gst.parse_launch(desc)
    p.use_clock(SYSCLOCK)
    for ch in CHANNELS:
        sink = p.get_by_name(f"ab_{ch}")
        if sink is not None:
            sink.connect("new-sample", on_audio, (p, ch))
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
# A board where the look-ahead has once cost the encoder pictures at this
# size is not tried again at every restart: each trial passed (12.7 ms on an
# Orange Pi at 4K) and then lost 20-25 pictures in 250 for the 20 s until
# the check below caught it - a pause on air at every key-up (14 Dec 2026).
# Remembered for a week, then tried again (a faster kernel, a lighter load).
LOOK_OFF_MARK = Path(__file__).resolve().parent / "run" / f"look-ahead-off-{W}x{H}"
try:
    if time.time() - LOOK_OFF_MARK.stat().st_mtime < 7 * 86400:
        rcs["look_ok"] = -1
        log(f"rc: look-ahead off: it cost pictures here at {W}x{H} before "
            f"({LOOK_OFF_MARK.name}; delete it to try again); reacting only")
except OSError:
    pass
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
            t0 = time.perf_counter()
            for prop in props:
                enc.set_property(prop, q)
            dt = time.perf_counter() - t0
            rcs["t_qp"] = max(rcs.get("t_qp", 0.0), dt)
            rcs["n_qp"] = rcs.get("n_qp", 0) + 1
            rcs["qp"] = q

    # The look-ahead opens each picture on the CPU. Where that is costly it
    # starves the encoder: on the Orange Pi at 4K ~27 ms a picture (the
    # kernel flushes the hardware buffer; Python's lock is held), ~30 of 250
    # pictures lost, on the path or in a thread of its own (14 Dec 2026).
    # So each board decides by measurement: the first 25 scans are timed, and
    # if they average over SCAN_LIMIT the look-ahead stops opening pictures
    # and hybrid reacts from the encoder's output (its existing fallback).
    # A board whose kernel makes it cheap (the Rock, perhaps) keeps it.
    SCAN_LIMIT = 0.020          # the Rock 13 ms at 4K: fine; the Orange Pi 27: not (14 Dec 2026)

    def score(pad, info):
        """As each frame enters the delay line: how hard will it be?"""
        if rcs["look_ok"] < 0:
            return Gst.PadProbeReturn.OK
        t0 = time.perf_counter()
        try:
            return _score(pad, info)
        finally:
            # how long the picture's own path waits on this (4K: 14 Dec 2026)
            dt = time.perf_counter() - t0
            rcs["t_score"] = max(rcs.get("t_score", 0.0), dt)
            rcs["s_score"] = rcs.get("s_score", 0.0) + dt
            rcs["n_score"] = rcs.get("n_score", 0) + 1
            rcs["trial"] = rcs.get("trial", 0.0) + dt
            rcs["trial_n"] = rcs.get("trial_n", 0) + 1
            if rcs["trial_n"] == 25 and rcs["look_ok"] >= 0:
                mean = rcs["trial"] / 25
                if mean > SCAN_LIMIT:
                    rcs["look_ok"] = -1
                    log(f"rc: look-ahead off: opening a {W}x{H} picture takes "
                        f"{mean * 1000:.0f} ms here (limit {SCAN_LIMIT * 1000:.0f}); reacting only")
                else:
                    log(f"rc: look-ahead on: {mean * 1000:.1f} ms a {W}x{H} picture")

    def _score(pad, info):
        buf = info.get_buffer()
        try:
            ok, mi = buf.map(Gst.MapFlags.READ)
            if not ok:
                return Gst.PadProbeReturn.OK
            try:
                arr = np.frombuffer(mi.data, dtype=np.uint8)
                stride = max(W, len(arr) // (H * 2))           # NV16: luma, then chroma
                # The same samples as ever (every 16th pixel of every 16th
                # line), but each line read as one run, then thinned in
                # ordinary memory: read pixel by pixel from the hardware
                # buffer (uncached), 4K took 27 ms a picture on the video's
                # own path, and a seventh of the pictures never reached the
                # encoder (Orange Pi, 14 Dec 2026).
                rows = np.array(arr[:stride * H].reshape(H, stride)[::16, :W])
                y = rows[:, ::16].astype(np.int16)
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
                f"scan {1000 * rcs.get('s_score', 0) / max(1, rcs.get('n_score', 0)):.1f} ms mean "
                f"{1000 * rcs.get('t_score', 0):.0f} max, floor changes {rcs.get('n_qp', 0)} "
                f"({1000 * rcs.get('t_qp', 0):.0f} ms max), "
                f"frames at 46+ {sum(1 for x in q if x >= 46)}, at the base {sum(1 for x in q if x == rc.qp_min)}")
            rcs.update(last_log=now, skips=0, qps=[], peak=0.0,
                       t_score=0.0, s_score=0.0, n_score=0, t_qp=0.0, n_qp=0)
        return Gst.PadProbeReturn.OK

    prog.get_by_name("vstamp").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, score)
    enc.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, rc_in)
    enc.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, rc_out)


def selector_pads(sel):
    out = {}
    for p in sel.sinkpads:
        caps = p.get_peer().get_parent_element()
        src = caps.get_static_pad("sink").get_peer().get_parent_element().get_name()
        out[src[len("src_"):]] = p
    return out


vpads = selector_pads(vsel)
apads = {ch: amix.get_static_pad(f"sink_{n}") for n, ch in enumerate(CHANNELS)}
for pad in apads.values():
    pad.set_property("mute", True)            # nothing heard until the first take
# Built on the chosen input, not on the first (the camera): the take a second
# after start came too late, and every mixer restart put a second of colour
# bars on air from an input nobody had chosen (Rock, 14 Dec 2026). Until the
# chosen input's first picture, the programme shows black, never another
# source. The take at 1 s still runs (key frame, sound layout).
if a.start in vpads:
    vsel.set_property("active-pad", vpads[a.start])
    apads[a.start].set_property("mute", False)

# ---- running the inputs ----------------------------------------------------
pipes = {ch: None for ch in CHANNELS}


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


def start_camera(bars=False):
    if pipes["cam"]:
        pipes["cam"].set_state(Gst.State.NULL)
    try:
        p = launch_input(camera_desc(bars))
    except GLib.Error as e:
        if bars:
            raise                                     # bars must always build
        log(f"camera: cannot build the HDMI pipeline ({e.message}) - fallback picture")
        return start_camera(bars=True)
    watch(p, "cam")
    pipes["cam"] = p
    if not bars:
        cam_sv["started"] = cam_sv["frame"] = time.monotonic()
        tap_cam(p)
    p.set_state(Gst.State.PLAYING)
    state["camera"] = ("unstable" if bars and cam_unstable() else "bars") if bars else "live"
    return False


# ---- the camera input, supervised --------------------------------------------
# Every 2 s. Live but no frames for 3 s (a source that drops out does not
# always raise an error): fall back to the picture. On the fallback with an
# HDMI signal present: try the camera again - every 5 s, or every 30 s once it
# has failed 3 times in 2 minutes, when it is reported "unstable" (a flapping
# source, 19 Oct 2026: the driver re-locked every second) rather than
# hammering the driver.
cam_sv = {"started": 0.0, "frame": 0.0, "fails": deque(), "tried": 0.0}


def tap_cam(p):
    it = p.iterate_elements()
    while True:
        ok, el = it.next()
        if ok != Gst.IteratorResult.OK:
            break
        if el.get_factory() and el.get_factory().get_name() == "intervideosink":
            el.get_static_pad("sink").add_probe(
                Gst.PadProbeType.BUFFER,
                lambda pad, info: (cam_sv.__setitem__("frame", time.monotonic()),
                                   Gst.PadProbeReturn.OK)[1])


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
    start_camera(bars=True)


def supervise_camera():
    if a.sim:
        return False
    now = time.monotonic()
    if state["camera"] == "live":
        if now - cam_sv["frame"] > 3 and now - cam_sv["started"] > 5:
            cam_failed("no frames for 3 s")
    else:
        wait = 30 if cam_unstable() else 5
        if now - cam_sv["tried"] >= wait and hdmi_signal():
            cam_sv["tried"] = now
            log("camera: HDMI signal present - trying the camera")
            start_camera(bars=False)
        elif state["camera"] == "unstable" and not cam_unstable():
            state["camera"] = "bars"
    return True


GLib.timeout_add(2000, supervise_camera)


# ---- smoothness: does every frame arrive on time? -------------------------
# A jerk on a pan with nothing late in the stream means a frame was shown
# twice (or skipped) before the encoder ever saw it: the Media player's
# decode fell behind and intervideosrc repeated the last picture. Count the
# frames reaching each side and the gaps between them, by the wall clock.
smooth = {"med": {"n": 0, "slow": 0, "worst": 0.0, "t": None},
          "prog": {"n": 0, "slow": 0, "worst": 0.0, "t": None}}


def _tick(key):
    s = smooth.setdefault(key, {"n": 0, "slow": 0, "worst": 0.0, "t": None, "late": 0, "most_late": -10 ** 12})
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
            f"(longest {g['worst'] * 1000:.0f} ms)")
    for k, s in smooth.items():
        if k.startswith("s") and s["n"]:
            # An SRT input's pictures as they leave its decoder: 250 in 10 s
            # and no gaps is smooth; gaps here are late or missing frames
            # from the caller or the decoder, not the programme chain.
            log(f"smooth: {k} decoded {s['n']} frames in 10 s, gaps >60 ms {s['slow']} "
                f"(longest {s['worst'] * 1000:.0f} ms), late {s.get('late', 0)} "
                f"(spare {-s.get('most_late', 0) // Gst.MSECOND} ms at worst)  |  "
                f"to encoder {g['n']}, gaps {g['slow']}")
    # The look-ahead's trial (its first 25 scans) can pass and the scans
    # still cost pictures later, on a busier board: an Orange Pi at 4K
    # passed at 11.8 ms, then sent the encoder 234 of 250 pictures while
    # its inputs decoded all 250, and the programme ran 6% slow (14 Dec
    # 2026). Two such stretches running and it is off, as if it had failed.
    best_in = max([s["n"] for k, s in smooth.items() if k != "prog"] or [0])
    if rcs.get("look_ok", -1) >= 0 and rcs.get("trial_n", 0) >= 25 and best_in >= 245:
        if g["n"] < best_in - 5:
            rcs["short"] = rcs.get("short", 0) + 1
            if rcs["short"] >= 2:
                rcs["look_ok"] = -1
                log(f"rc: look-ahead off: the encoder got {g['n']} of {best_in} pictures "
                    f"twice running; reacting only")
                try:
                    LOOK_OFF_MARK.parent.mkdir(parents=True, exist_ok=True)
                    LOOK_OFF_MARK.touch()
                except OSError:
                    pass
        else:
            rcs["short"] = 0
    for s in smooth.values():
        s.update(n=0, slow=0, worst=0.0, late=0, most_late=-10 ** 12)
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


# ---- the SRT inputs -----------------------------------------------------------
# Each is its own pipeline: srtsrc (listener) ! tsdemux, and when the
# demuxer finds the first picture and the first sound, a decoding branch
# for each, built for the codec that arrived (H.265, H.264 or MPEG-2;
# AAC, MPEG audio, AC-3 or E-AC-3). Pictures leave through intervideosink
# at programme size, sound through the same clock-stamped hand-over as the
# camera's and the Media player's. A caller hanging up, an error, or no
# pictures for 3 s after they started: the pipeline is rebuilt and waits
# for the next caller, so a new caller with another picture size or codec
# is decoded afresh.
VIDEO_BRANCH = {"video/x-h265": "h265parse", "video/x-h264": "h264parse",
                "video/mpeg": "mpegvideoparse"}
SIM_VDEC = {"video/x-h265": "avdec_h265", "video/x-h264": "avdec_h264",
            "video/mpeg": "avdec_mpeg2video"}
AUDIO_BRANCH = {"audio/mpeg4": "aacparse ! avdec_aac", "audio/mpeg2": "aacparse ! avdec_aac",
                "audio/mpeg1": "mpegaudioparse ! avdec_mp2float",
                "audio/x-ac3": "ac3parse ! avdec_ac3", "audio/x-eac3": "ac3parse ! avdec_eac3"}


DECK_KLV_KEY = bytes.fromhex("060E2B34020B01010E01030101000000")   # lynxdeck/srt_player.py


SRT_HEADROOM = 800 * Gst.MSECOND


class SrtInput:
    def __init__(self, cfg):
        self.cfg, self.id = cfg, cfg["id"]
        self.cue = {}
        self.branches = {}
        self.pipe = None
        self.video = self.audio = ""
        self.size = ""
        self.since = 0.0                 # when its pictures started
        self.frame = 0.0                 # the last picture's time
        self.new_video = 0.0             # when the picture branch was last built
        self.first = {}                  # the new clip's first seconds: [frames, late]
        self.voff = None                 # the pictures' timing offset, shared with the sound
        self.vfeed = self.afeed = None   # the pads feeding the picture and sound sinks
        self.skew_told = True
        self.restarts = 0
        self.why = ""
        self.report()

    def uri(self):
        c = self.cfg
        if c["mode"] == "caller":
            u = f"srt://{c['host']}:{c['port']}?mode=caller&latency={c['latency']}"
            if c["streamid"]:
                u += f"&streamid={c['streamid']}"
        else:
            u = f"srt://:{c['port']}?mode=listener&latency={c['latency']}"
        if c["passphrase"]:
            u += f"&passphrase={c['passphrase']}&pbkeylen=16"
        return u

    def start(self):
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
        self.video = self.audio = self.size = ""
        self.since = self.frame = 0.0
        self.cue = {}
        self.branches = {}
        self.voff, self.vfeed, self.afeed = None, None, None
        p = Gst.Pipeline.new(self.id)
        src = Gst.ElementFactory.make("srtsrc")
        src.set_property("uri", self.uri())
        src.set_property("wait-for-connection", True)
        demux = Gst.ElementFactory.make("tsdemux")
        # Time by the pictures' own timestamps, not the PCR against arrival:
        # a transmitter's tap (GB3OO through the hub) or a Lynx Deck sends in
        # clumps, and SRT keeps the clumps, so PCR timing jerked the pictures
        # and dropped sound. With the headroom below, clumps up to that size
        # are taken up and the frames leave evenly.
        demux.set_property("ignore-pcr", True)
        q = Gst.ElementFactory.make("queue")
        q.set_property("max-size-time", 3 * Gst.SECOND)
        q.set_property("max-size-bytes", 0)
        q.set_property("max-size-buffers", 0)
        for e in (src, q, demux):
            p.add(e)
        src.link(q)
        q.link(demux)
        demux.connect("pad-added", self.on_pad)
        demux.connect("pad-removed", self.on_pad_gone)
        p.use_clock(SYSCLOCK)
        # Headroom after the decoder: SRT hands each frame on just in time,
        # and the decoder then holds a few back, so every frame reached the
        # sinks already late and went out as it came, in bursts (GB3OO's
        # feed on GB3JT: moving pictures hitched, music broke up, 13 Dec
        # 2026). Half a second makes every frame early, so it leaves on time.
        p.set_latency(SRT_HEADROOM)
        self.pipe = pipes[self.id] = p
        watch(p, self.id)
        p.set_state(Gst.State.PLAYING)
        self.report()
        return False

    def on_pad(self, demux, pad):
        """The demuxer found a stream: decode the first picture and the
        first sound; ignore the rest (a second programme, teletext)."""
        if self.pipe is None:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        st = caps.get_structure(0)
        kind = st.get_name()
        if kind == "meta/x-klv" or "klv" in caps.to_string():
            # Cues from a Lynx Deck (lynxdeck/srt_player.py): the clip, and
            # whether it wants the DOG and the station clock, timed with
            # its pictures. Read here; acted on as the keyer arrives.
            sink = Gst.ElementFactory.make("appsink")
            sink.set_property("emit-signals", True)
            sink.set_property("sync", False)
            sink.set_property("async", False)
            sink.connect("new-sample", self.on_cue)
            self.pipe.add(sink)
            sink.sync_state_with_parent()
            pad.link(sink.get_static_pad("sink"))
            return
        if kind.startswith("video/") and kind in VIDEO_BRANCH:
            self._drop_branch("video")
            self.new_video, self.first = time.monotonic(), {}
            if a.sim:
                dec = f"{SIM_VDEC[kind]} ! videoconvert ! videoscale ! videorate ! {VCAPS}"
            else:
                # The decoder's converter (RGA) writes NV16 at programme
                # size, free; videoconvert then passes it straight through.
                # It cannot take 10-bit (H.265 Main 10, as many Lynx Deck
                # clips are): no picture, sound only (GB3JT, 13 Dec 2026).
                # For those on_vcaps turns the converter off and the CPU
                # converts and scales instead.
                # videorate first, so a 30 fps clip loses its spare frames
                # before the CPU converts them; the queue gives the
                # conversion its own thread, so it never holds up the
                # demuxer, and with it the sound (13 Dec 2026).
                # fast-mode off: on, rkvdec2 started each picture before the
                # last was done, tripped over a still-to-clip join from a Lynx
                # Deck (err 0x23 and 0x107 on both cores), was reset, and the
                # input hung: sound 30 s adrift, then restarts (Rock, 15 Dec
                # 2026). A little slower; far quicker than any SRT input needs.
                dec = (f"mppvideodec name=vd_{self.id} format=NV16 width={W} height={H} "
                       f"fast-mode=false ! "
                       f"videorate ! video/x-raw,framerate=25/1 ! queue max-size-buffers=10 ! "
                       f"videoconvert n-threads=6 ! videoscale ! "
                       f"{VCAPS},pixel-aspect-ratio=1/1")
            # sync=true, each frame on its own time: with sync=false they left
            # as the decoder finished them, in bursts, and moving pictures
            # juddered and ran slow on GB3JT (12 Dec 2026). max-lateness=-1
            # and qos=false: a late frame is shown, not dropped.
            # async=false: a sink added to a running pipeline otherwise waits
            # to preroll and nothing flows (a Lynx Deck's stream, bench).
            desc = (f"{Q} ! {VIDEO_BRANCH[kind]} ! {dec} ! intervideosink channel={self.id} "
                    f"sync=true async=false max-lateness=-1 qos=false")
            self.video = {"video/x-h265": "H.265", "video/x-h264": "H.264"}.get(kind, "MPEG-2")
        elif kind.startswith("audio/") and (
                (f"audio/mpeg{st.get_value('mpegversion') or 1}" if kind == "audio/mpeg" else kind)
                in AUDIO_BRANCH):
            self._drop_branch("audio")
            key = f"audio/mpeg{st.get_value('mpegversion') or 1}" if kind == "audio/mpeg" else kind
            # In 5.1 a stereo source goes to the fronts only and 5.1 keeps its
            # six, decided by the channels actually decoded, and again at each
            # change within the stream: a Lynx Deck now sends all sound as
            # AC-3, stereo clips as 2.0 and 5.1 as 5.1 (GB3JT, 14 Dec 2026),
            # so the codec no longer says which it is.
            up = f"audioconvert name=up_{self.id} ! " if a.audio_format == "5.1" else "audioconvert ! "
            desc = (f"{Q} ! {AUDIO_BRANCH[key]} ! {up}audioresample ! {ACAPS} ! "
                    + ASINK.format(ch=self.id).replace("sync=true", "sync=true async=false"))
            self.audio = {"audio/mpeg4": "AAC", "audio/mpeg2": "AAC", "audio/mpeg1": "MPEG",
                          "audio/x-ac3": "AC-3", "audio/x-eac3": "E-AC-3"}[key]
        else:
            # Anything else (a second programme, teletext, a stream it
            # cannot decode) goes to a fakesink: an unlinked pad makes
            # tsdemux stop the whole stream, pictures included.
            fs = Gst.ElementFactory.make("fakesink")
            fs.set_property("sync", False)
            fs.set_property("async", False)
            self.pipe.add(fs)
            fs.sync_state_with_parent()
            pad.link(fs.get_static_pad("sink"))
            return
        try:
            branch = Gst.parse_bin_from_description(desc, True)
        except GLib.Error as e:
            log(f"{self.id}: cannot decode {kind}: {e.message}")
            return
        self.pipe.add(branch)
        sink = branch.get_by_name(f"ab_{self.id}")
        if sink is not None:
            sink.connect("new-sample", on_audio, (self.pipe, self.id))
            afeed = sink.get_static_pad("sink").get_peer()
            if afeed is not None:
                self.afeed = afeed
                afeed.add_probe(Gst.PadProbeType.BUFFER, self.on_sound_time)
                if self.voff is not None:
                    afeed.set_offset(self.voff)
        else:
            it = branch.iterate_recurse()
            while True:
                ok, el = it.next()
                if ok != Gst.IteratorResult.OK:
                    break
                if el.get_factory() and el.get_factory().get_name() == "intervideosink":
                    spad = el.get_static_pad("sink")
                    spad.add_probe(Gst.PadProbeType.BUFFER, self.on_frame)
                    feed = spad.get_peer()
                    if feed is not None:
                        feed.add_probe(Gst.PadProbeType.BUFFER, self.on_time, {"at": None})
        vd = branch.get_by_name(f"vd_{self.id}")
        if vd is not None:
            parse = vd.get_static_pad("sink").get_peer()
            if parse is not None:
                parse.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self.on_vcaps, vd)
        upmix = branch.get_by_name(f"up_{self.id}")
        if upmix is not None:
            upmix.get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM,
                                                   self.on_sound_caps, upmix)
        branch.sync_state_with_parent()
        pad.link(branch.get_static_pad("sink"))
        self.branches["video" if kind.startswith("video/") else "audio"] = (pad, branch)
        log(f"{self.id} ({self.cfg['name']}): {self.video or '-'} / {self.audio or '-'}")
        GLib.idle_add(self.report)

    def on_time(self, pad, info, st):
        """The pictures' timing, set from the first one decoded (so the
        first shown, whatever the decode order) and set again whenever it
        drifts 2 s off: a new clip from a Lynx Deck starts its clock near
        zero again (every frame then due seconds ago, shown as it came, a
        stutter: GB3JT, 13 Dec 2026), and one joined part way in (a seek,
        a restart) starts it far ahead (every frame not yet due: 19
        pictures, then nothing, the input restarting every 10 s). Applied
        as an offset on the pad feeding the sink, from the next frame."""
        buf = info.get_buffer()
        clock = self.pipe.get_clock() if self.pipe else None
        ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        if buf.pts == Gst.CLOCK_TIME_NONE or clock is None or ev is None:
            return Gst.PadProbeReturn.OK
        rt = ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
        if rt == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        now = clock.get_time() - self.pipe.get_base_time()
        off = now - rt                           # the offset that makes this frame due now
        drift = off - pad.get_offset()
        mono = time.monotonic()
        # Pictures that fall behind and stay behind (sound 1.8 s ahead after
        # a while on the Rock, in sync again after the Deck reconnected, 14
        # Dec 2026). Not yet known why they fall behind, so: caught in the
        # act, once per episode - when it began, how late, the clip's
        # format and the path its pictures take, and where the data waits.
        if drift > 250 * Gst.MSECOND:
            st.setdefault("late", mono)
            if mono - st["late"] > 3 and not st.get("told"):
                st["told"] = True
                log(f"{self.id}: pictures {drift / Gst.SECOND:+.2f} s late for 3 s "
                    f"({self.video}, {self.since and int(mono - self.new_video)} s into the clip); "
                    f"{self.where()}")
        elif "late" in st:
            log(f"{self.id}: pictures back on time after {mono - st['late']:.1f} s")
            st.pop("late", None)
            st.pop("told", None)
        if st["at"] is None or (abs(drift) > 2 * Gst.SECOND and mono - st["at"] > 2):
            if st["at"] is not None:
                log(f"{self.id}: picture timing {drift / Gst.SECOND:+.1f} s out: set again")
            # Half way between the programme's ticks. intervideosrc takes
            # whichever frame is newest at each tick; a frame due right on a
            # tick lands before it one time and after it the next (a few ms
            # of scheduling either way), so frames were shown twice or not
            # at all: all 250 a second on time, and still a picture that was
            # not smooth, from a clip change until the next (GB3JT, 13 Dec
            # 2026; where the timing fell against the ticks was chance).
            # Up to a frame later than "due now" puts each frame 20 ms clear
            # of a tick either side.
            due = self.pipe.get_base_time() + rt + off + self.pipe.get_latency()
            target = (prog.get_base_time() + FRAME // 2) % FRAME
            off += (target - due) % FRAME
            pad.set_offset(off)
            st["at"] = mono
            # The sound on the same timing, so the two stay as they were
            # sent: with the pictures timed from the decoder's first output
            # and the sound from the stream, sound ran 400 ms ahead (GB3JT,
            # 13 Dec 2026). Sound that came before this waits for it.
            self.voff, self.vfeed, self.skew_told = off, pad, False
            if self.afeed is not None:
                self.afeed.set_offset(off)
            # This frame still carries the old timing (an offset applies from
            # the next buffer). After a clip change or a rejoin that timing
            # can be far ahead, and the sink held it, waiting: the queues
            # filled behind it and the input stalled (GB3JT, 13 Dec 2026:
            # video queue full, frames waiting at the sink). One frame less.
            if abs(drift) > 100 * Gst.MSECOND:
                return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    def on_sound_time(self, pad, info):
        """The sound's timing. Once the pictures have set the programme's
        timing (on_time), the sound takes the same offset. Before that, a
        sound buffer whose timing is more than a second away from now (the
        old clip's, after a clip change or a rejoin) is retimed to now and
        dropped: held, it filled the queues and stalled the whole input,
        pictures included (GB3JT, 13 Dec 2026: no sound for 6.7 s, video
        queue full). And once a clip, a few seconds in, the lip-sync check:
        where this sound is due against its pictures."""
        buf = info.get_buffer()
        clock = self.pipe.get_clock() if self.pipe else None
        ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        if buf.pts == Gst.CLOCK_TIME_NONE or clock is None or ev is None:
            return Gst.PadProbeReturn.OK
        rt = ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
        if rt == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        now = clock.get_time() - self.pipe.get_base_time()
        want = self.voff if self.voff is not None else now - rt
        if abs(rt + pad.get_offset() - (rt + want)) > Gst.SECOND or (
                self.voff is None and abs(rt + pad.get_offset() - now) > Gst.SECOND):
            pad.set_offset(want)
            return Gst.PadProbeReturn.DROP
        if self.voff is not None and pad.get_offset() != self.voff:
            pad.set_offset(self.voff)
        if self.skew_told or self.vfeed is None or time.monotonic() - self.new_video < 3:
            return Gst.PadProbeReturn.OK
        a_ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        v_ev = self.vfeed.get_sticky_event(Gst.EventType.SEGMENT, 0)
        if buf.pts == Gst.CLOCK_TIME_NONE or a_ev is None or v_ev is None:
            return Gst.PadProbeReturn.OK
        a = a_ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
        v = v_ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
        if a == Gst.CLOCK_TIME_NONE or v == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        ahead = (v + self.vfeed.get_offset()) - (a + pad.get_offset())
        log(f"{self.id}: sound due {ahead / Gst.MSECOND:+.0f} ms against its pictures "
            "(+ is sound ahead)")
        self.skew_told = True
        return Gst.PadProbeReturn.OK

    def on_vcaps(self, pad, info, vd):
        """The parser has read the stream's headers, before the decoder
        starts: 10-bit goes round the RGA converter (see on_pad)."""
        ev = info.get_event()
        if ev.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        st = ev.parse_caps().get_structure(0)
        profile = st.get_string("profile") or ""
        depth = st.get_value("bit-depth-luma") if st.has_field("bit-depth-luma") else 8
        if "10" in profile or (depth or 8) > 8:
            vd.set_property("width", 0)
            vd.set_property("height", 0)
            try:
                vd.set_property("format", 0)              # the decoder's own format
            except (TypeError, ValueError):
                Gst.util_set_object_arg(vd, "format", "auto")
            if "10-bit" not in self.video:
                self.video += " 10-bit"
            log(f"{self.id}: 10-bit ({profile or depth}): converted by the CPU")
            GLib.idle_add(self.report)
        return Gst.PadProbeReturn.REMOVE

    def _drop_branch(self, which, pad=None):
        """Retire the picture or sound branch in use (a new programme brings
        its own: tsdemux adds the new pad before it removes the old one, so
        the new one replaces it here). With pad, only if it is that one."""
        old = self.branches.get(which)
        if old is None or (pad is not None and old[0] is not pad):
            return
        del self.branches[which]
        if which == "video":
            self.video = ""
        else:
            self.audio = ""
        opad, el = old
        peer = opad.get_peer()
        if peer is not None:
            opad.unlink(peer)

        def drop():
            el.set_state(Gst.State.NULL)
            if self.pipe is not None and el.get_parent() is self.pipe:
                self.pipe.remove(el)
            return False
        GLib.idle_add(drop)

    def on_sound_caps(self, pad, info, upmix):
        """5.1 bus: mono or stereo onto front left and right only (the
        matrix's rows FL FR FC LFE SL SR, its columns the input's channels);
        more channels as they are. Set before the new caps reach the
        converter, so it is built with the right matrix each time."""
        ev = info.get_event()
        if ev.type == Gst.EventType.CAPS:
            ch = ev.parse_caps().get_structure(0).get_value("channels") or 2
            if ch <= 2:
                rows = ([[1], [1]] if ch == 1 else [[1, 0], [0, 1]]) + [[0] * ch] * 4
                m = "<" + ",".join("<" + ",".join(f"(float){v}.0" for v in r) + ">"
                                   for r in rows) + ">"
            else:
                m = "<>"
            Gst.util_set_object_arg(upmix, "mix-matrix", m)
            if source_ch.get(self.id) != ch:
                source_ch[self.id] = ch
                GLib.idle_add(sound_layout)
            if ch != getattr(self, "sound_ch", None):
                self.sound_ch = ch
                log(f"{self.id}: sound {ch} channel(s): "
                    + ("front left and right only" if ch <= 2 else "kept as it is"))
        return Gst.PadProbeReturn.OK

    def on_pad_gone(self, demux, pad):
        """The caller changed its programme (a new PMT: a Lynx Deck's next
        clip, another codec): the branch on that pad goes."""
        for which in ("video", "audio"):
            self._drop_branch(which, pad)

    def on_cue(self, sink):
        smp = sink.emit("pull-sample")
        buf = smp.get_buffer() if smp else None
        if buf is not None:
            ok, mi = buf.map(Gst.MapFlags.READ)
            if ok:
                data = bytes(mi.data)
                buf.unmap(mi)
                if data[:16] == DECK_KLV_KEY:
                    n, i = data[16], 17
                    if n & 0x80:
                        k = n & 0x7F
                        n, i = int.from_bytes(data[17:17 + k], "big"), 17 + k
                    try:
                        cue = json.loads(data[i:i + n].decode())
                    except ValueError:
                        cue = None
                    if isinstance(cue, dict) and cue != self.cue:
                        self.cue = cue
                        log(f"{self.id}: cue {cue}")
                        GLib.idle_add(self.report)
        return Gst.FlowReturn.OK

    def on_frame(self, pad, info):
        now = time.monotonic()
        if not self.since:
            self.since = now
        self.frame = now
        _tick(self.id)
        # The first 6 s of each new clip, second by second: frames, and how
        # many reached the sink after their time (a clip starting at half
        # speed, GB3JT, 13 Dec 2026). Logged once, at 6 s.
        age = now - self.new_video
        if self.new_video and age < 6:
            b = self.first.setdefault(int(age), [0, 0])
            b[0] += 1
        elif self.first:
            log(f"{self.id}: new clip, frames each second (late): "
                + "  ".join(f"{n} ({l})" for _, (n, l) in sorted(self.first.items())))
            self.first = {}
        # Late: the frame reached the sink after its time to be shown (so it
        # goes out late and the picture stutters); arriving in bursts but on
        # time is harmless, the sink evens it out.
        try:
            el = pad.get_parent_element()
            clock = el.get_clock()
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            pts = info.get_buffer().pts
            if clock and ev and pts != Gst.CLOCK_TIME_NONE:
                seg = ev.parse_segment()
                due = seg.to_running_time(Gst.Format.TIME, pts) + self.pipe.get_latency()
                late = clock.get_time() - el.get_base_time() - due
                sm = smooth[self.id]
                if late > 0:
                    sm["late"] = sm.get("late", 0) + 1
                    age = time.monotonic() - self.new_video
                    if self.new_video and age < 6:
                        self.first.setdefault(int(age), [0, 0])[1] += 1
                sm["most_late"] = max(sm.get("most_late", 0), late)
        except Exception:
            pass
        return Gst.PadProbeReturn.OK

    def restart(self, why):
        self.why = why
        if self.since:
            log(f"{self.id} ({self.cfg['name']}): {why} - "
                + ("redialling" if self.cfg["mode"] == "caller" else "waiting for a caller again"))
        self.restarts += 1
        # On the Rock, an input restarted after its caller dropped out (a
        # Lynx Deck restarting) could come back to 19-38 pictures and then
        # nothing, over and over, until the whole mixer was restarted; never
        # on the bench (software decoders). Cause not yet known: the free
        # CMA (the decoder's memory) goes in the log to tell. On air and
        # three restarts in two minutes, the mixer itself restarts (Lynx-Tx
        # brings it straight back, on the same source): a few seconds off
        # air, not minutes of gaps (GB3JT, 13 Dec 2026).
        now = time.monotonic()
        self.recent = [t for t in getattr(self, "recent", []) if now - t < 120] + [now]
        if self.since:
            log(f"{self.id}: restart {len(self.recent)} in 2 min; {cma_free()}; {self.where()}")
        if len(self.recent) >= 3 and state["on"] == self.id and not a.sim:
            log(f"{self.id}: on air and not recovering: restarting the mixer")
            GLib.timeout_add(300, lambda: os._exit(75))
        GLib.timeout_add(1000 if self.cfg["mode"] == "listener" else 3000, self.start)
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = pipes[self.id] = None
        self.report()
        return False

    def where(self):
        """Where the input's data is held up, for the log: each queue's
        fill, and how long since the sound last reached the mixer."""
        out = []
        try:
            it = self.pipe.iterate_recurse() if self.pipe else None
            while it is not None:
                ok, el = it.next()
                if ok != Gst.IteratorResult.OK:
                    break
                f = el.get_factory().get_name() if el.get_factory() else ""
                if f == "queue":
                    out.append(f"{el.get_name()} {el.get_property('current-level-buffers')} bufs/"
                               f"{el.get_property('current-level-time') // Gst.MSECOND} ms")
                elif f in ("appsink", "intervideosink", "mppvideodec", "avdec_h265", "avdec_h264"):
                    _, st, _ = el.get_state(0)
                    out.append(f"{el.get_name()} {st.value_nick}")
        except Exception as e:
            out.append(f"({e})")
        last = a_seen.get(self.id)
        out.append(f"sound last {time.monotonic() - last:.1f} s ago" if last else "no sound yet")
        return ", ".join(out)

    def live(self):
        return bool(self.since) and time.monotonic() - self.frame < 2

    def supervise(self):
        # A new clip (a new video branch) gets 10 s to show its first
        # picture: a clip with a long GOP waits for its first keyframe, and
        # restarting then only dropped the caller to start the wait again
        # (GB3JT, overnight 12-13 Dec 2026). Otherwise 3 s.
        limit = 10 if time.monotonic() - self.new_video < 10 else 3
        if self.since and self.pipe and time.monotonic() - self.frame > limit:
            self.restart(f"no pictures for {limit} s")
        else:
            self.report()
        return True

    def report(self):
        state["inputs"][self.id] = {
            "name": self.cfg["name"], "port": self.cfg["port"], "mode": self.cfg["mode"],
            "host": self.cfg["host"], "streamid": self.cfg["streamid"],
            "state": "live" if self.live() else "waiting",
            "video": self.video, "audio": self.audio,
            "up_s": int(time.monotonic() - self.since) if self.live() else 0,
            "restarts": self.restarts, "last": self.why, "cue": self.cue}
        return False


srt_inputs = {x["id"]: SrtInput(x) for x in SRT_INPUTS}


def supervise_srt():
    for s in srt_inputs.values():
        s.supervise()
    return True


GLib.timeout_add(1000, supervise_srt)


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
        elif name == "med":
            state["media_state"] = f"error: {err.message}"
            GLib.idle_add(load_black)
        elif name in srt_inputs:
            GLib.idle_add(srt_inputs[name].restart, err.message)
    elif msg.type == Gst.MessageType.EOS and name in srt_inputs:
        GLib.idle_add(srt_inputs[name].restart, "the caller went")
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
    bps = int(a.bps * f)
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
<div id="b"></div>
<p id="i"></p><script>
async function t(s){await fetch('/take?src='+s,{method:'POST'});setTimeout(p,150)}
async function p(){try{const j=await(await fetch('/status')).json();
const ids=['cam','med'].concat(Object.keys(j.inputs||{}));const bx=document.getElementById('b');
if(bx.childElementCount!==ids.length){bx.innerHTML='';ids.forEach(id=>{const e=document.createElement('button');
e.id=id;e.onclick=()=>t(id);e.textContent=id==='cam'?'Camera':id==='med'?'Media':j.inputs[id].name;bx.appendChild(e)})}
ids.forEach(id=>document.getElementById(id).classList.toggle('on',j.on===id));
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
            self._send(200, json.dumps(state))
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
            if src not in CHANNELS:
                return self._send(400, json.dumps({"error": "src must be one of " + ", ".join(CHANNELS)}))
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
start_camera(bars=False)
for _s in srt_inputs.values():
    _s.start()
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
