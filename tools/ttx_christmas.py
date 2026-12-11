#!/usr/bin/env python3
"""LynxFax's Christmas card: a tree with a flashing star, candles with
flashing flames, falling snow, in teletext mosaics (level 1).

    python3 tools/ttx_christmas.py [--station GB3OO] [--page 150] [--out folder]

Writes P150.tti (config/seasonal/ by default: under config/, which git
ignores, so a new card never blocks an update; teletext/seasonal/P150.tti
in the repository is only an example). Send it to a Lynx-Tx with

    curl -X POST --data-binary @config/seasonal/P150.tti http://ROCK:8080/api/teletext/page/P150

and set "First page" on the LynxFax card to 150, so a set opens on the card
when the viewer presses TEXT (the PMT's initial page). Back to 100 in January.

The picture is drawn on a 78 x 45 pixel grid (2 x 3 pixels a character,
columns 1 to 39, rows 5 to 19), each pixel a colour letter; a character can
hold one colour, and every change of colour (or of flashing) needs an empty
character before it for the control code, which is checked here.
"""
import argparse
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, FLASH, STEADY, NEWBG, BLACKBG = "\x0d", "\x08", "\x09", "\x1d", "\x1c"
COLOUR = {"R": 1, "G": 2, "Y": 3, "B": 4, "M": 5, "C": 6, "W": 7}

TOP, ROWS = 5, 15                    # picture rows 5 to 19
W, H = 78, ROWS * 3                  # pixels: columns 1 to 39


def picture(seed=1965):
    px = [["." for _ in range(W)] for _ in range(H)]

    def put(x, y, c):
        if 0 <= x < W and 0 <= y < H:
            px[y][x] = c

    cx = 38                           # the tree's middle (character 20)
    # The star: flashing yellow, a diamond over the top.
    for y, half in ((0, 0), (1, 2), (2, 4), (3, 2), (4, 0)):
        for x in range(cx - half, cx + half + 2):
            put(x, y, "y")
    # The tree: three tiers, each wider, in green.
    y = 6
    for tier, (rows, start, grow) in enumerate(((8, 2, 2), (8, 5, 2), (8, 8, 2))):
        for i in range(rows):
            half = start + i * grow
            for x in range(cx - half, cx + half + 2):
                put(x, y, "G")
            y += 1
    # The trunk.
    for yy in range(y, y + 5):
        for x in range(cx - 3, cx + 5):
            put(x, yy, "R")
    # Candles, two each side: a flashing flame, a white candle, a red holder.
    for x0 in (3, 9, 67, 73):
        for yy, w in ((20, 0), (21, 1), (22, 1), (23, 0)):
            for x in range(x0 - w, x0 + 2 + w):
                put(x, yy, "y")
        for yy in range(24, 39):
            for x in range(x0 - 1, x0 + 3):
                put(x, yy, "W")
        for yy in range(39, 42):
            for x in range(x0 - 3, x0 + 5):
                put(x, yy, "R")
    # Snow: white flakes in the sky, each with room on its row for its
    # colour code and clear of everything else.
    rnd = random.Random(seed)

    def busy(cr, cc):
        return any(px[cr * 3 + k // 2][cc * 2 + k % 2] != "." for k in range(6))
    for _ in range(400):
        cr, cc = rnd.randrange(0, 10), rnd.randrange(1, W // 2)
        if any(busy(cr, c) for c in range(max(0, cc - 3), min(W // 2, cc + 4))):
            continue
        k = rnd.randrange(6)
        put(cc * 2 + k % 2, cr * 3 + k // 2, "s")
    return px


def cells(px):
    """Pixels to characters: [(colour letter or None, flash, mosaic bits)]
    per row; a character with more than one colour is an error."""
    out = []
    for r in range(ROWS):
        row = []
        for c in range(W // 2):
            bits, colours = 0, set()
            for k in range(6):
                p = px[r * 3 + (k >> 1)][c * 2 + (k & 1)]
                if p != ".":
                    bits |= 1 << k
                    colours.add(p)
            if len(colours) > 1 and "s" in colours:
                colours.discard("s")                  # a flake beside something: no flake
                bits = 0
                for k in range(6):
                    if px[r * 3 + (k >> 1)][c * 2 + (k & 1)] not in (".", "s"):
                        bits |= 1 << k
                if colours == {"W"}:
                    pass
            if len(colours) > 1:
                if False:
                    pass
                else:
                    raise SystemExit(f"row {r + TOP} character {c + 1}: colours {sorted(colours)}")
            col = colours.pop() if colours else None
            row.append((col, bits))
        out.append(row)
    return out


def encode(row):
    """One picture row to 40 teletext codes, mosaics, with the colour and
    flash controls in the empty characters before each change; snow that
    has no room for its control is left out."""
    want = []
    for col, bits in row:
        if col is None:
            want.append(None)
        else:
            colour = {"s": "W", "y": "Y"}.get(col, col)
            want.append((COLOUR[colour], col == "y", bits))
    codes = [" "] * 40
    fg, flash = None, False
    i = 0
    for c, w in enumerate(want):
        pos = c + 1                                   # column 0 is the first control
        if w is None:
            continue
        colour, fl, bits = w
        need = []
        if fl != flash and not fl:
            need.append(STEADY)
        if colour != fg:
            need.append(chr(0x10 + colour))
        if fl != flash and fl:
            need.append(FLASH)
        free = []
        j = pos - 1
        while j >= 0 and len(free) < len(need) and codes[j] == " " and (j == 0 or want[j - 1] is None):
            free.insert(0, j)
            j -= 1
        if len(free) < len(need):
            if row[c][0] == "s":
                continue                              # a flake with no room: no flake
            raise SystemExit(f"no room for {len(need)} control(s) before column {pos}")
        for k, code in zip(free, need):
            codes[k] = code
        fg, flash = colour, fl
        codes[pos] = chr(0x20 + (bits & 0x1F) + ((bits & 0x20) << 1))
        i += 1
    return "".join(codes)


def page(station):
    rows = {}
    top = RED + NEWBG + YELLOW + DOUBLE + "  MERRY CHRISTMAS"
    rows[1] = rows[2] = top
    rows[3] = RED + NEWBG + WHITE + f"  from everyone at {station}"
    rows[4] = " "
    for r, row in enumerate(cells(picture())):
        rows[TOP + r] = bytes(ord(ch) for ch in encode(row))
    bottom = GREEN + DOUBLE + "   and a Happy New Year!"
    rows[21] = rows[22] = bottom
    rows[23] = WHITE + " 73 de G8YTZ" + CYAN + "   Index: 100"
    rows[24] = teletext.fastext("Logbook", "Watch", "", "Index")
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--station", default="GB3OO")
    ap.add_argument("--page", default="150")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "..", "config", "seasonal"))
    a = ap.parse_args()
    no = teletext.parse_page_no(a.page)
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"P{no:03X}.tti")
    rows = page(a.station.upper())
    for r, t in rows.items():
        if len(t if isinstance(t, bytes) else teletext.from_text(t)) > 40:
            raise SystemExit(f"row {r}: {len(teletext.from_text(t))} characters")
    # Written here, not by teletext.write_tti: mosaics are raw codes, and
    # the English set's mapping would turn the mosaic "#" into 0x5F and
    # drop the solid block (0x7F).
    lines = [f"DE,Merry Christmas from {a.station.upper()}", f"PN,{no:03X}00", "SC,0000", "PS,8000"]
    for r in sorted(rows):
        codes = rows[r] if isinstance(rows[r], bytes) else teletext.from_text(rows[r])
        text = "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c) for c in codes[:40])
        lines.append(f"OL,{r},{text}")
    lines.append("FL,200,300,100,100,100,8FF")
    with open(path, "w", encoding="latin-1", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
