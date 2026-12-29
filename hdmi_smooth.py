"""Smoothness of the HDMI input: where does a jerk come from?

A repeated or missing picture on the HDMI input can come from three places,
and by eye they look the same (G8YTZ, 29 Dec 2026: scrolling music from a
Lynx Deck jerked over HDMI, perfect from the Media player):

  the source   it sent the same picture twice;
  the capture  the HDMI driver dropped one (a hole in its frame numbers);
  the handover the programme takes the latest picture on its own clock, the
               source sends on another, so one is used twice, another never.

So each picture's fingerprint (a CRC of rows spread down the brightness) is
taken where it arrives and again where the programme takes it. HDMI is
digital: a repeated picture is the same to the bit. Counts mean something
only while the picture moves in every frame; a still is all "same".

No GStreamer here, so it can be tested anywhere."""
import zlib
from collections import deque

ROWS = 48


def offsets(width, height, rows=ROWS):
    """Where the sampled rows start, in the brightness plane of NV16."""
    return [int((i + 0.5) * height / rows) * width for i in range(rows)]


def fingerprint(read, width, where):
    """read(offset, size) gives bytes; one number for the picture."""
    crc = 0
    for o in where:
        crc = zlib.crc32(read(o, width), crc)
    return crc


class Meter:
    """Counts between reports. arrived() and taken() come from different
    threads: each writes its own fields only."""
    LATE = 0.060                # 1.5 frames at 25 a second

    def __init__(self):
        self.recent = deque(maxlen=50)      # (number, fingerprint) as they arrived
        self.number = 0
        self._last_in = self._last_out = None
        self._t_in = self._seq = None
        self._out_no = None
        self.repeats = self.skips = 0       # times, never cleared (frame_sync)
        self.clear()

    def clear(self):
        self.n_in = self.same_in = self.late_in = self.holes = 0
        self.worst = 0.0
        self.n_out = self.twice = self.missed = self.unknown = 0

    def captured(self, seq):
        """The driver's own frame number."""
        if self._seq is not None and seq > self._seq + 1:
            self.holes += seq - self._seq - 1
        self._seq = seq

    def arrived(self, fp, now):
        if self._t_in is not None:
            gap = now - self._t_in
            self.worst = max(self.worst, gap)
            if gap > self.LATE:
                self.late_in += 1
        self._t_in = now
        self.n_in += 1
        if fp == self._last_in:
            self.same_in += 1
        self._last_in = fp
        self.number += 1
        self.recent.append((self.number, fp))

    def taken(self, fp):
        """The programme took this picture: which arrival was it?"""
        self.n_out += 1
        prev = self._out_no
        found = [n for n, f in tuple(self.recent) if f == fp]
        if not found:
            self.unknown += 1               # bars, or the picture before the first
            self._out_no = None
            return
        if prev is None:
            self._out_no = found[-1]
            return
        # Pictures the source repeated share a fingerprint: take the one that
        # follows the last if there is one, so its repeats are not blamed here.
        ahead = [n for n in found if n > prev]
        if not ahead:
            self.twice += 1
            self.repeats += 1
            return
        self.missed += ahead[0] - prev - 1
        if ahead[0] - prev > 1:
            self.skips += 1
        self._out_no = ahead[0]

    def report(self):
        """The line for the log, and whether anything is worth a look."""
        if not self.n_in:
            self.clear()
            return None, False
        still = self.same_in > self.n_in * 0.6
        line = (f"HDMI smooth: {self.n_in} pictures in, {self.same_in} the same as the one before, "
                f"{self.holes} dropped by the driver, gaps >60 ms {self.late_in} "
                f"(longest {self.worst * 1000:.0f} ms)  |  programme took {self.n_out}: "
                f"{self.twice} used twice, {self.missed} missed"
                + (f", {self.unknown} not the camera's" if self.unknown else "")
                + (" (picture mostly still: ignore)" if still else ""))
        bad = not still and bool(self.same_in or self.holes or self.late_in or self.twice or self.missed)
        self.clear()
        return line, bad
