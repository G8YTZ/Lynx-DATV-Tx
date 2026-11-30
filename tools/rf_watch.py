#!/usr/bin/env python3
"""Lynx-Tx RF watch: catch short gaps in the IQ to the SDR, and what caused them.

A half-second gap in the RF means the IQ stopped reaching the SDR for half a
second. This watches the IQ link's byte counter every 50 ms; when the rate
over 200 ms falls below 60% of its normal level, it logs an event with:
  - how long it lasted and how far it fell
  - the transmit buffer's slack over the 5 s before it (tsbuffer.py)
  - per-core CPU over the second before it
  - the busiest processes at that moment
  - which stream outputs were running
  - the Lynx-Tx log around it (journalctl, a few seconds either side)
A one-line summary every minute goes to the same log, so quiet spells show.

Run on the ROCK while transmitting (no root needed, but journalctl needs the
user in the systemd-journal or adm group, or run it with sudo):
    python3 tools/rf_watch.py                  # port from the config, log below
    python3 tools/rf_watch.py --port enP4p65s0 --log /tmp/rf-watch.log
Leave it running (e.g. in tmux, or with nohup ... &) and look at the log
after a few glitches. Ctrl+C stops it.
"""
import argparse
import collections
import json
import subprocess
import time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="", help="network port to the SDR (default: from the config)")
ap.add_argument("--log", default="/tmp/rf-watch.log")
ap.add_argument("--drop", type=float, default=0.6, help="event when the rate falls below this share of normal")
a = ap.parse_args()


def port_from_config() -> str:
    for p in (Path.home() / "lynx-tx/config/lynx_tx.yaml", Path("config/lynx_tx.yaml")):
        try:
            for line in p.read_text().splitlines():
                s = line.strip()
                if s.startswith("direct_if:"):
                    return s.split(":", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return "enP4p65s0"


PORT = a.port or port_from_config()
TXB = Path(f"/sys/class/net/{PORT}/statistics/tx_bytes")
if not TXB.exists():
    raise SystemExit(f"No such port: {PORT}. Give it with --port (ip -br link shows them).")


def log(msg: str):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}  {msg}"
    print(line, flush=True)
    with open(a.log, "a") as f:
        f.write(line + "\n")


def cpu_times():
    out = {}
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            p = line.split()
            vals = list(map(int, p[1:]))
            out[p[0]] = (sum(vals), vals[3] + vals[4])          # total, idle+iowait
    return out


def cpu_busy(t0, t1):
    return {c: round(100 * (1 - (t1[c][1] - t0[c][1]) / max(1, t1[c][0] - t0[c][0])))
            for c in t1 if c in t0}


def slack():
    try:
        b = json.loads(Path("/tmp/lynx-buffer.json").read_text())
        return b.get("slack") if time.time() - b.get("time", 0) < 3 else None
    except Exception:
        return None


def top_procs():
    try:
        out = subprocess.run(["ps", "-eo", "pcpu,pid,comm,args", "--sort=-pcpu"],
                             capture_output=True, text=True, timeout=3).stdout.splitlines()[1:7]
        return [l.strip()[:150] for l in out]
    except Exception as e:
        return [f"ps failed: {e}"]


def outputs_running():
    try:
        ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return "?"
    on = []
    if "gst-launch-1.0" in ps and "rtmp" in ps:
        on.append("RTMP H.264 (GStreamer)")
    if "-f flv" in ps:
        on.append("RTMP H.265 (ffmpeg)")
    if "-O srt" in ps or "srt://" in ps:
        on.append("SRT")
    if "regulate" in ps and "-O drop" in ps:
        on.append("stream-only feed")
    return ", ".join(on) or "none"


def journal(since: float, until: float):
    try:
        out = subprocess.run(["journalctl", "-u", "lynx-tx", "--no-pager", "-o", "short-precise",
                              "--since", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)),
                              "--until", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until))],
                             capture_output=True, text=True, timeout=5).stdout.splitlines()
        return [l for l in out if "-- No entries --" not in l][-15:]
    except Exception as e:
        return [f"journalctl failed: {e}"]


log(f"RF watch started on {PORT}; events below {int(a.drop * 100)}% of normal IQ rate. Log: {a.log}")
STEP, WIN = 0.05, 4                                   # 50 ms samples, 200 ms window
samples = collections.deque(maxlen=WIN + 1)           # (time, bytes)
rates = collections.deque(maxlen=600)                 # 200 ms rates over the last 2 min
slacks = collections.deque(maxlen=100)                # (time, slack), 5 s at 50 ms
cpu_hist = collections.deque(maxlen=21)               # (time, cpu times), 1 s
in_event = None
events, last_minute, minute_min = 0, time.time(), None
pending = []                                          # journal lookups due later
try:
    while True:
        t = time.time()
        try:
            samples.append((t, int(TXB.read_text())))
        except OSError:
            time.sleep(STEP)
            continue
        if int(t / STEP) % 4 == 0:
            slacks.append((t, slack()))
            cpu_hist.append((t, cpu_times()))
        if len(samples) == samples.maxlen:
            (t0, b0), (t1, b1) = samples[0], samples[-1]
            rate = (b1 - b0) / max(t1 - t0, 1e-3)
            normal = sorted(rates)[len(rates) // 2] if len(rates) > 50 else None
            if normal and rate < a.drop * normal:
                if in_event is None:
                    in_event = {"start": t1, "min": rate, "normal": normal,
                                "slacks": [round(s, 3) if isinstance(s, float) else s for _, s in list(slacks)[::4]],
                                "cpu": cpu_busy(cpu_hist[0][1], cpu_hist[-1][1]) if len(cpu_hist) > 1 else {},
                                "procs": top_procs(), "outs": outputs_running()}
                in_event["min"] = min(in_event["min"], rate)
            else:
                if in_event is not None:
                    e = in_event
                    events += 1
                    dur = t1 - e["start"] + 0.2
                    log(f"EVENT {events}: IQ fell to {100 * e['min'] / e['normal']:.0f}% of normal "
                        f"for about {dur * 1000:.0f} ms (normal {e['normal'] * 8 / 1e6:.1f} Mb/s)")
                    log(f"  slack over the 5 s before (s): {e['slacks']}")
                    log(f"  CPU % per core, the second before: {e['cpu']}")
                    log(f"  stream outputs running: {e['outs']}")
                    for p in e["procs"]:
                        log(f"  top: {p}")
                    pending.append((t + 5, e["start"] - 5, t + 5))
                    in_event = None
                rates.append(rate)
                minute_min = rate if minute_min is None else min(minute_min, rate)
        for item in list(pending):
            if t >= item[0]:
                for l in journal(item[1], item[2]):
                    log(f"  log: {l[:200]}")
                pending.remove(item)
        if t - last_minute >= 60:
            normal = sorted(rates)[len(rates) // 2] if rates else 0
            log(f"minute: IQ {normal * 8 / 1e6:.1f} Mb/s normal, lowest 200 ms "
                f"{(minute_min or 0) * 8 / 1e6:.1f} Mb/s, slack {slack()}, events so far {events}, "
                f"outputs: {outputs_running()}")
            last_minute, minute_min = t, None
        time.sleep(max(0.0, STEP - (time.time() - t)))
except KeyboardInterrupt:
    log(f"RF watch stopped: {events} events")
