#!/usr/bin/env python3
"""LynxFax's clock cracker: Ceefax's engineering test page, as on the BBC
video disc (P199), here on P123 (TIM on the old UK dials, then 123: the
speaking clock).

    python3 tools/ttx_clock_cracker.py [--page 123] [--out folder]

Rows 2 to 23 alternate the English set's divide sign (0x7E) and solid
block (0x7F). With odd parity, sent LSB first, they give teletext's longest
runs of ones and fewest transitions: a weak data slicer lost its clock and
the page broke up. Over DVB-S2 the teletext rides as data under the
error correction, so on LynxFax it is a tribute, and a check that every
receiver's parity handling and font line up in a clean grid.

Writes P123.tti (config/seasonal/ by default: under config/, which git
ignores). Send it to a Lynx-Tx with

    curl -X POST --data-binary @config/seasonal/P123.tti http://ROCK:8080/api/teletext/page/P123

Its DE line starts "Index:", so Lynx-Tx lists it on the index (when the
website card writes the index).
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

DIVIDE, BLOCK = 0x7E, 0x7F           # English set: divide sign, solid block


def page():
    rows = {1: b"Engineering Test Page - Clock Cracker 01"}
    for r in range(2, 24):
        rows[r] = bytes([DIVIDE, BLOCK] * 19) + b"%02d" % r
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--page", default="123")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "..", "config", "seasonal"))
    a = ap.parse_args()
    no = teletext.parse_page_no(a.page)
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"P{no:03X}.tti")
    rows = page()
    for r, t in rows.items():
        if len(t) != 40:
            raise SystemExit(f"row {r}: {len(t)} characters, 40 wanted")
    # Raw codes, not teletext.write_tti: the English set's mapping would
    # turn 0x7E and 0x7F into something else.
    lines = ["DE,Index: Clock cracker", f"PN,{no:03X}00",
             "SC,0000", "PS,8000"]
    for r in sorted(rows):
        lines.append("OL,%d,%s" % (r, rows[r].decode("latin-1")))
    lines.append("FL,200,300,100,100,100,8FF")
    with open(path, "w", encoding="latin-1", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
