#!/usr/bin/env python3
"""Lynx-Tx RF watch: catch short gaps in the IQ to the SDR, and what caused them.

A half-second gap in the RF means the IQ stopped reaching the SDR for half a
second. The IQ crosses in blocks, a few a second; this watches the link's
byte counter every 20 ms and logs an event when a block arrives later than
usual (by 100 ms or more), with:
  - how late it was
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
ap.add_argument("--late", type=float, default=0.1, help="event when a block is this many seconds later than usual")
ap.add_argument("--burst", type=int, default=200000, help="bytes in 20 ms that count as a block moving")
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


log(f"RF watch started on {PORT}. Log: {a.log}")
# The IQ crosses to the SDR in blocks (iio_writedev -b: a million samples,
# about 4 MB, five a second at GB3OO's rate), each in a burst of ~30 ms with
# silence between. So rate over a short window means nothing; what matters
# is whether each block arrives ON TIME. A block later than the usual
# spacing by more than --late seconds is an event: the SDR may have run dry.
STEP = 0.02
last_b, burst_on, last_start = None, False, None
gaps = collections.deque(maxlen=200)                  # recent block spacings
slacks = collections.deque(maxlen=250)                # (time, slack), 5 s
cpu_hist = collections.deque(maxlen=51)               # (time, cpu times), 1 s
events, last_minute, worst = 0, time.time(), 0.0
pending = []
try:
    while True:
        t = time.time()
        try:
            b = int(TXB.read_text())
        except OSError:
            time.sleep(STEP)
            continue
        if int(t / STEP) % 5 == 0:
            slacks.append((t, slack()))
            cpu_hist.append((t, cpu_times()))
        if last_b is not None:
            moving = (b - last_b) > a.burst
            if moving and not burst_on:               # a block starts
                if last_start is not None:
                    gap = t - last_start
                    usual = sorted(gaps)[len(gaps) // 2] if len(gaps) >= 20 else None
                    if usual and gap > usual + a.late:
                        events += 1
                        sl = [round(x, 2) for _, x in list(slacks)[::25] if isinstance(x, float)]
                        cpu = cpu_busy(cpu_hist[0][1], cpu_hist[-1][1]) if len(cpu_hist) > 1 else {}
                        log(f"EVENT {events}: IQ block {1000 * (gap - usual):.0f} ms late "
                            f"(gap {1000 * gap:.0f} ms, usual {1000 * usual:.0f} ms); "
                            f"slack {sl}; busiest core {max(cpu.values()) if cpu else '?'}%; "
                            f"outputs: {outputs_running()}")
                        for p_ in top_procs():
                            if not p_.split()[2:3] == ["ps"]:
                                log(f"    {p_}")
                        pending.append((t + 5, last_start - 5, t + 5))
                        worst = max(worst, gap - usual)
                    else:
                        gaps.append(gap)
                last_start = t
            burst_on = moving
        last_b = b
        for item in list(pending):
            if t >= item[0]:
                for l in journal(item[1], item[2]):
                    log(f"    log: {l[:200]}")
                pending.remove(item)
        if t - last_minute >= 60:
            usual = sorted(gaps)[len(gaps) // 2] if gaps else 0
            log(f"minute: blocks every {1000 * usual:.0f} ms, worst lateness {1000 * worst:.0f} ms, "
                f"slack {slack()}, events so far {events}, outputs: {outputs_running()}")
            last_minute, worst = t, 0.0
        time.sleep(max(0.0, STEP - (time.time() - t)))
except KeyboardInterrupt:
    log(f"RF watch stopped: {events} events")
