"""The Tx's fallback slate: the station's name in Deco gold, "waiting for the
valves to warm up", and a row of glowing valves (18 Dec 2026). Shown when
the HDMI input has no pictures (a Lynx Deck rebooting, a cable out).

Drawn once, at the programme size, when the mixer starts, and held.

    python3 slate.py GB3JT out.png [1920 1080]
"""
from __future__ import annotations

import sys
from pathlib import Path

FONTS = Path(__file__).resolve().parent / "assets" / "fonts"
F_CAP = FONTS / "julius-sans-one-latin-400-normal.woff"

# the station clock's palette (Lynx Deck clock/make_clock.py)
GOLD = (214, 178, 96)
GOLD_MID = (132, 110, 60)
FRAME = (96, 80, 46)
BRIGHT = (196, 164, 96)
TEXT = (226, 196, 128)
TEXT_SOFT = (150, 128, 84)
CAPTION = "WAITING FOR THE VALVES TO WARM UP"


def _valve(d, g, cx, base_y, w, h):
    """One valve, drawn at the design's scale: glass, getter, anode, a
    glowing heater (on g, the glow layer, blurred later), bakelite base."""
    top = base_y - h
    gy = base_y - h * 0.33
    for r, a in ((w * 1.7, 34), (w * 1.1, 60), (w * 0.65, 96)):           # warm halo
        g.ellipse([cx - r, gy - r, cx + r, gy + r], fill=(255, 118, 32, a))
    d.rounded_rectangle([cx - w / 2, top, cx + w / 2, base_y], radius=w / 2,
                        fill=(46, 34, 22, 110), outline=(206, 176, 116, 190), width=3)
    d.chord([cx - w / 2 + 5, top + 4, cx + w / 2 - 5, top + w * 0.75], 180, 360,
            fill=(150, 144, 136, 210))                                      # silvered getter
    aw, ah = w * 0.56, h * 0.40
    ay = top + h * 0.28
    d.rectangle([cx - aw / 2, ay, cx + aw / 2, ay + ah], fill=(78, 72, 64, 255),
                outline=(34, 31, 27, 255), width=3)                         # anode
    for k in (-0.25, 0, 0.25):
        d.line([cx + aw * k, ay + 6, cx + aw * k, ay + ah - 6], fill=(46, 43, 38, 255), width=2)
    fy = ay + ah + h * 0.06
    g.ellipse([cx - aw * 0.55, fy - h * 0.06, cx + aw * 0.55, fy + h * 0.10], fill=(255, 176, 74, 230))
    d.line([cx - aw * 0.32, fy, cx - aw * 0.1, fy + h * 0.06, cx + aw * 0.1, fy,
            cx + aw * 0.32, fy + h * 0.06], fill=(255, 196, 110, 255), width=4)   # the heater
    d.line([cx - w * 0.32, top + w * 0.55, cx - w * 0.32, base_y - w * 0.35],
           fill=(255, 238, 205, 80), width=6)                               # a glint on the glass
    d.rounded_rectangle([cx - w * 0.56, base_y - 6, cx + w * 0.56, base_y + h * 0.14], radius=8,
                        fill=(30, 23, 16, 255), outline=(116, 96, 58, 255), width=3)   # bakelite base
    for k in (-0.32, -0.11, 0.11, 0.32):
        d.line([cx + w * k, base_y + h * 0.14, cx + w * k, base_y + h * 0.2], fill=(176, 156, 112, 255), width=4)


def render(title: str, w: int = 1920, h: int = 1080):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    S = 2
    W, H = 1920 * S, 1080 * S                     # drawn at 3840 x 2160, then sized
    img = Image.new("RGB", (W, H), (6, 5, 4))
    d = ImageDraw.Draw(img)
    for i in range(24, 0, -1):                    # a soft lift in the middle
        k = i / 24
        c = int(4 + 22 * (1 - k) ** 1.6)
        d.ellipse([W / 2 - W * 0.55 * k, H / 2 - H * 0.7 * k, W / 2 + W * 0.55 * k, H / 2 + H * 0.7 * k],
                  fill=(c, int(c * 0.95), int(c * 0.85)))
    # the surround: fine rule, nested corner brackets, a diamond in each corner
    fx0, fy0, fx1, fy1 = 55 * S, 35 * S, W - 55 * S, H - 35 * S
    d.rectangle([fx0, fy0, fx1, fy1], outline=FRAME, width=S)
    for cx, cy, kx, ky in ((fx0, fy0, 1, 1), (fx1, fy0, -1, 1), (fx1, fy1, -1, -1), (fx0, fy1, 1, -1)):
        for off, ln in ((0, 140), (12, 100), (25, 60)):
            x, y = cx + kx * off * S, cy + ky * off * S
            d.line([(x, y + ky * ln * S), (x, y), (x + kx * ln * S, y)], fill=BRIGHT, width=S)
        dx, dy, r = cx + kx * 41 * S, cy + ky * 41 * S, 5 * S
        d.polygon([(dx, dy - r), (dx + r, dy), (dx, dy + r), (dx - r, dy)], fill=BRIGHT)

    def font(size):
        try:
            return ImageFont.truetype(str(F_CAP), int(size))
        except OSError:
            return ImageFont.load_default()

    def tracked(cy, text, fnt, fill, track):
        widths = [d.textlength(c, font=fnt) for c in text]
        x = W / 2 - (sum(widths) + track * (len(text) - 1)) / 2
        b = fnt.getbbox("A")
        y = cy - (b[1] + b[3]) / 2
        for c, cw in zip(text, widths):
            d.text((x, y), c, font=fnt, fill=fill)
            x += cw + track

    tracked(250 * S, title.upper(), font(118 * S), TEXT, 40 * S)
    ry, rw = 352 * S, 520 * S                      # gold rule, diamonds at centre and ends
    d.line([(W / 2 - rw / 2, ry), (W / 2 + rw / 2, ry)], fill=GOLD_MID, width=S)
    for x, r in ((W / 2, 9 * S), (W / 2 - rw / 2, 5 * S), (W / 2 + rw / 2, 5 * S)):
        d.polygon([(x, ry - r), (x + r, ry), (x, ry + r), (x - r, ry)], fill=GOLD)
    tracked(418 * S, CAPTION, font(34 * S), TEXT_SOFT, 12 * S)

    # five valves on a shelf, the glow on a layer of its own, blurred
    glass = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd, gg = ImageDraw.Draw(glass), ImageDraw.Draw(glow)
    base_y, vw, vh, gap = 880 * S, 92 * S, 250 * S, 190 * S
    for i in range(5):
        _valve(gd, gg, W / 2 + (i - 2) * gap, base_y, vw, vh)
    d.line([(W / 2 - 2.6 * gap, base_y + vh * 0.2 + 2 * S), (W / 2 + 2.6 * gap, base_y + vh * 0.2 + 2 * S)],
           fill=FRAME, width=2 * S)                                         # the shelf
    small = glow.resize((W // 4, H // 4)).filter(ImageFilter.GaussianBlur(14))
    img = Image.alpha_composite(img.convert("RGBA"), small.resize((W, H)))
    img = Image.alpha_composite(img, glass).convert("RGB")
    return img.resize((w, h), Image.LANCZOS)


if __name__ == "__main__":
    title = sys.argv[1] if len(sys.argv) > 1 else "LYNX TX"
    out = sys.argv[2] if len(sys.argv) > 2 else "slate.png"
    w, h = (int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else (1920, 1080)
    render(title, w, h).save(out)
    print("saved", out)
