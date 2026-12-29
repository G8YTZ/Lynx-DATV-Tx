"""Does the video hardware turn RGB into the same colours as the processor?
Colour bars through both, compared bar by bar (Y, Cb, Cr). No HDMI and no
transmitter needed, but stop lynx-tx first (G8YTZ, 29 Dec 2026)."""
import sys

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402
Gst.init(None)
W, H = 1920, 1080
SW = "videoconvert ! "
HW = ("mpph264enc rc-mode=fixqp qp-init=16 qp-min=16 qp-max=16 gop=25 ! h264parse ! "
      "mppvideodec format=NV16 ! videorate ! videoscale ! ")
NAMES = ["white", "yellow", "cyan", "green", "magenta", "red", "blue"]


def bars(conv):
    p = Gst.parse_launch(f"videotestsrc num-buffers=20 pattern=smpte ! video/x-raw,format=BGR,width={W},"
                         f"height={H},framerate=25/1 ! {conv}video/x-raw,format=NV16,width={W},height={H} ! "
                         "appsink name=s sync=false max-buffers=1 drop=false")
    s = p.get_by_name("s")
    p.set_state(Gst.State.PLAYING)
    last = None
    while True:
        x = s.emit("try-pull-sample", 5 * Gst.SECOND)
        if x is None:
            break
        last = x
    m = p.get_bus().pop_filtered(Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    if last is None:
        raise SystemExit("no picture: " + (m.parse_error()[0].message if m else "?"))
    b = last.get_buffer()
    gi.require_version("GstVideo", "1.0")
    from gi.repository import GstVideo
    vm = GstVideo.buffer_get_video_meta(b)
    off, st = (vm.offset, vm.stride) if vm else ([0, W * H], [W, W])
    out = []
    for i in range(7):
        x, y = int((i + 0.5) * W / 7) & ~1, H // 4
        c = b.extract_dup(off[1] + y * st[1] + x, 2)
        out.append((b.extract_dup(off[0] + y * st[0] + x, 1)[0], c[0], c[1]))
    return out, last.get_caps().get_structure(0).get_string("colorimetry")


a, ca = bars(SW)
b, cb = bars(SW if "--self" in sys.argv else HW)
worst = 0
for n, p, q in zip(NAMES, a, b):
    d = max(abs(i - j) for i, j in zip(p, q))
    worst = max(worst, d)
    print(f"{n:8} processor {p}  hardware {q}  difference {d}")
print(f"labelled: processor {ca}, hardware {cb}")
print("COLOURS MATCH" if worst <= 3 else f"COLOURS DIFFER by up to {worst}")
