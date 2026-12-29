"""Frame synchroniser for the HDMI input.

The source keeps its own time and the programme keeps its own. The programme
takes the latest HDMI picture on each of its 40 ms ticks; when the source's
picture change falls right on that moment, a wobble of a millisecond decides
whether it gets the old picture again or skips one, and it jerks for as long
as the two clocks take to drift apart (G8YTZ, 29 Dec 2026).

So each picture is held back a little, by just enough to put the change in
the middle of the gap between two takes. As the clocks drift the hold follows,
and when it has moved a whole picture it steps back by one: one picture
repeated or skipped in several minutes, instead of a run of them.

No GStreamer here, so it can be tested anywhere. Times in milliseconds."""

PERIOD = 40.0
TARGET = 25.0       # the change, this long after the programme's tick (the take is just after it)
TOL = 5.0           # leave the hold alone within this
LOW, HIGH = 15.0, 63.0      # the hold's range: wider than a picture, so it never hunts at the ends
MIDDLE = (LOW + HIGH) / 2


def near(x):
    """x to within half a picture either side of 0."""
    return (x + PERIOD / 2) % PERIOD - PERIOD / 2


class FrameSync:
    def __init__(self):
        self.hold = MIDDLE
        self.tick = None        # the programme's latest tick
        self.phases = []        # where the source's changes fall, with no hold
        self.steps = 0          # whole pictures stepped
        self.error = None

    def ticked(self, now):
        self.tick = now

    def picture(self, due):
        """A picture that would be handed over at `due` with no hold."""
        if self.tick is not None and len(self.phases) < 200:
            self.phases.append((due - self.tick) % PERIOD)

    def update(self):
        """Once a second or so: the hold to use from now, or None to leave it."""
        got, self.phases = self.phases, []
        if len(got) < 10:
            return None
        ref = got[0]
        dev = sorted(near(p - ref) for p in got)
        phase = ref + dev[len(dev) // 2]                # the median, round the circle
        self.error = near(TARGET - (phase + self.hold))
        if abs(self.error) <= TOL:
            return None
        hold = self.hold + self.error
        if hold < LOW:
            hold += PERIOD
            self.steps += 1
        elif hold > HIGH:
            hold -= PERIOD
            self.steps += 1
        self.hold = hold
        return hold
