"""Which way of turning HDMI RGB into NV16 keeps up? Run with lynx-tx stopped:
python3 tools/hdmi_convert_test.py /dev/video0   (G8YTZ, 29 Dec 2026)"""
import gi, os, sys, time
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
D = sys.argv[1]; CK = Gst.SystemClock.obtain()
RAW = "video/x-raw,format=BGR,width=1920,height=1080,framerate=25/1"
N = "video/x-raw,format=NV16"
SRC = os.environ.get("SRC", "v4l2src device=%s" % D)
HW = "mpph264enc rc-mode=fixqp qp-init=16 qp-min=16 qp-max=16 gop=25 ! h264parse ! mppvideodec format=NV16 ! "
def run(name, src, chain, copy=False):
    try:
        p = Gst.parse_launch(f"{src} ! {RAW} ! identity name=a ! {chain}{'' if copy else N + ' ! '}identity name=z ! fakesink sync=false")
    except Exception as e:
        print(f"{name}: cannot build: {e}", flush=True); return
    p.use_clock(CK); n = {"a": 0, "z": 0}; ages = []; cp = []; on = [False]
    def a(pad, i):
        if on[0]: n["a"] += 1
        if copy:
            b = i.get_buffer(); t = time.monotonic(); b.extract_dup(0, b.get_size())
            if on[0]: cp.append((time.monotonic() - t) * 1000)
        return Gst.PadProbeReturn.OK
    def z(pad, i):
        if on[0]:
            n["z"] += 1; ages.append((CK.get_time() - p.get_base_time() - i.get_buffer().pts) / 1e6)
        return Gst.PadProbeReturn.OK
    p.get_by_name("a").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, a)
    p.get_by_name("z").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, z)
    p.set_state(Gst.State.PLAYING); time.sleep(3); on[0] = True; c0 = sum(os.times()[:2]); t0 = time.monotonic()
    time.sleep(8); dt = time.monotonic() - t0; cpu = 100 * (sum(os.times()[:2]) - c0) / dt; on[0] = False
    m = p.get_bus().pop_filtered(Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL); time.sleep(2)
    if m: print(f"{name}: failed: {m.parse_error()[0].message} {(m.parse_error()[1] or '')[-160:]}", flush=True); return
    if copy: print(f"{name}: {n['a']/dt:.1f} a second, copy {sum(cp)/max(1,len(cp)):.0f} ms, worst {max(cp or [0]):.0f}", flush=True); return
    print(f"{name}: in {n['a']/dt:.1f}, out {n['z']/dt:.1f} a second, delay {sum(ages)/max(1,len(ages)):.0f} ms, worst {max(ages or [0]):.0f}, processor {cpu:.0f}%", flush=True)
f = Gst.ElementFactory.find("mpph264enc")
if f:
    for t in f.get_static_pad_templates():
        if t.direction == Gst.PadDirection.SINK: print("encoder takes:", t.get_caps().to_string()[:420])
print("rga:", [x.get_name() for x in Gst.Registry.get().get_feature_list(Gst.ElementFactory) if "rga" in x.get_name().lower()],
      "device", os.path.exists("/dev/rga"), "library", os.popen("ldconfig -p | grep -m1 librga").read().strip())
run("1 as now", SRC, "videoconvert n-threads=4 ! ")
run("2 plain copy only", SRC, "", copy=True)
if "v4l2" in SRC: run("3 shared memory, processor converts", SRC + " io-mode=dmabuf", "videoconvert n-threads=4 ! ")
run("4 video hardware converts", SRC, HW)
if "v4l2" in SRC: run("5 shared memory, video hardware converts", SRC + " io-mode=dmabuf", HW)
