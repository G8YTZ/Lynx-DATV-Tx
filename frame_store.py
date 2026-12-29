"""Frame store for the HDMI input: every picture once, in order.

The source keeps its own time and the programme keeps its own. The programme
used to take "the latest" HDMI picture on each of its 40 ms ticks; whenever
the source's change of picture fell on that moment, a wobble of a millisecond
decided whether it got one twice or missed one, and it jerked for as long as
the two clocks took to drift apart (G8YTZ, 29 Dec 2026).

Here pictures queue in the order they came, and each tick takes the next one.
When in its 40 ms a picture arrives no longer matters. As the clocks drift,
the wait in the queue grows or shrinks; when it has moved most of a picture,
one is skipped or shown twice, once in many minutes. If the picture is
standing still at the time it is done a little sooner, where nobody can see.

The wait averages 60 ms, exactly what a picture waited before (half a tick to
be collected, then one tick to be shown), so the lip-sync does not change.

No GStreamer here, so it can be tested anywhere. Times in milliseconds."""
from collections import deque

FRAME = 40.0
MIDDLE = 60.0
SEEN = 30.0         # this far from the middle: put right now, moving or not
UNSEEN = 24.0       # this far: put right if the picture is standing still
START = MIDDLE - FRAME / 2      # the first picture's wait, to start near the middle
SMOOTH = 0.02       # the average is over about 2 s, so a few late pictures cannot swing it
SETTLE = 100        # ticks before a new average is trusted
AGAIN = 7500        # ticks (5 minutes) between unseen corrections: on a test card it
                    # skipped and repeated in turn (GB3JT, 29 Dec 2026)
LOST = 200.0        # no pictures for this long: the source has gone
DEPTH = 9           # never hold more than this (a tick can run a few pictures late)


class FrameStore:
    def __init__(self):
        self.q = deque()            # (picture, when it came, its fingerprint)
        self.running = False
        self.last = None            # what went out last
        self.last_in = None
        self.wait = None            # smoothed
        self.known = 0              # ticks in the average
        self.since = AGAIN          # ticks since the last correction
        self.clear()

    def clear(self):
        """The counts, between reports."""
        self.n_in = self.n_out = self.repeated = self.skipped = 0
        self.unseen = self.empty = self.over = 0
        self.lo, self.hi, self.total = 1e9, 0.0, 0.0

    def reset(self):
        """The source has gone or changed: start again with the next picture."""
        self.q.clear()
        self.running = False
        self.wait = None

    def put(self, picture, now, mark=None):
        self.q.append((picture, now, mark))
        self.last_in = now
        self.n_in += 1
        while len(self.q) > DEPTH:
            self.q.popleft()
            self.over += 1

    def showing(self, picture):
        """The programme's own picture went out (the store had nothing to do
        with it): held while the first few come in, so nothing goes backwards."""
        self.last = (picture, 0.0, None)

    def _still(self):
        """The next picture is the same as the one after, or the last one."""
        m = self.q[0][2]
        return m is not None and ((len(self.q) > 1 and self.q[1][2] == m)
                                  or (self.last is not None and self.last[2] == m))

    def take(self, now):
        """The tick due at `now`: (picture, first), or (None, False) to leave the
        programme's own. first: the store has just begun, so this is the
        first new picture."""
        if self.last_in is None or now - self.last_in > LOST:
            if self.running or self.q:
                self.reset()
            return None, False
        first = False
        if not self.running:
            if not self.q or now - self.q[0][1] < START:
                return (self.last[0], False) if self.last else (None, False)
            # Nearest the middle: whatever is older than that has had its day.
            while len(self.q) > 1 and now - self.q[0][1] > START + FRAME:
                self.q.popleft()
            self.running = first = True
            self.wait = None
        self.n_out += 1
        if not self.q:
            self.empty += 1                     # late: the last one again, and it catches up
            self.repeated += 1
            self.wait = None
            return self.last[0], False
        age = now - self.q[0][1]
        if self.wait is None:
            self.wait, self.known = age, 0
        self.known += 1
        self.since += 1
        self.wait += (age - self.wait) * max(SMOOTH, 1.0 / self.known)
        off = self.wait - MIDDLE
        if self.known > SETTLE and self.last is not None:
            still = abs(off) >= UNSEEN and self.since > AGAIN and self._still()
            if off <= -SEEN or (off <= -UNSEEN and still):
                self.repeated += 1              # the source is slow: this one waits a tick
                self.unseen += still
                self.wait += FRAME
                self.since = 0
                return self.last[0], False
            if (off >= SEEN or (off >= UNSEEN and still)) and len(self.q) > 1:
                self.q.popleft()                # the source is fast: one never shown
                self.skipped += 1
                self.unseen += still
                self.wait -= FRAME
                self.since = 0
                age = now - self.q[0][1]
        self.lo, self.hi = min(self.lo, age), max(self.hi, age)
        self.total += age
        self.last = self.q.popleft()
        return self.last[0], first

    def report(self):
        """(line, worth noting) for the last while, or (None, False)."""
        if not self.n_out:
            self.clear()
            return None, False
        shown = max(1, self.n_out - self.repeated)
        line = (f"Frame store: {self.n_in} in, {self.n_out} out, {self.repeated} repeated, "
                f"{self.skipped} skipped" + (f" ({self.unseen} of them on a still picture)" if self.unseen else "")
                + (f", {self.empty} came late" if self.empty else "")
                + (f", {self.over} too many" if self.over else "")
                + f", waited {self.total / shown:.0f} ms ({min(self.lo, self.hi):.0f} to {self.hi:.0f})")
        bad = self.repeated + self.skipped - self.unseen > 1
        self.clear()
        return line, bad
