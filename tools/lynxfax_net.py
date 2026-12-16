"""Every LynxFax download at a steady pace (Justin, 16 Dec 2026): a page
refresh must never arrive as a burst that upsets the streams coming in to
the repeater. LYNXFAX_KBPS (set by Lynx-Tx from the LynxFax road closures
card, 250 kB/s, 2 Mb/s, by default) caps every read from the internet; 0 is
no limit. Lynx-Tx's own address (127.0.0.1) is never paced."""
import os
import time

DEFAULT_KBPS = 250


def kbps():
    try:
        return float(os.environ.get("LYNXFAX_KBPS", DEFAULT_KBPS))
    except ValueError:
        return DEFAULT_KBPS


def read(r, rate=None):
    """The whole body of an open urllib response, no faster than rate kB/s."""
    rate = kbps() if rate is None else rate
    if not rate or rate <= 0:
        return r.read()
    block, out, t0 = 16 * 1024, bytearray(), time.monotonic()
    while True:
        b = r.read(block)
        if not b:
            return bytes(out)
        out += b
        ahead = len(out) / (rate * 1024) - (time.monotonic() - t0)
        if ahead > 0:
            time.sleep(ahead)
