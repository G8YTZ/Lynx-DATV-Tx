#!/usr/bin/env python3
"""Writes Lynx-Tx's starter LynxFax (teletext) pages (teletext/P100.tti, P300.tti).

Edit the text here and run it again, or draw pages in edit.tf and save
them as TTI into config/teletext/ on the ROCK. Control codes:

    \\x01-\\x07  text red, green, yellow, blue, magenta, cyan, white
    \\x11-\\x17  mosaics in the same colours
    \\x0d       double height (repeat the row below), \\x0c normal
    \\x1d       new background (the current colour), \\x1c black background

    python3 tools/ttx_make_pages.py [folder]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
DOUBLE, NORMAL, NEWBG, BLACKBG = "\x0d", "\x0c", "\x1d", "\x1c"
GBLUE = "\x14"
RULE = GBLUE + "," * 39                       # a blue mosaic line


def banner(title, sub):
    """Rows 1-3: a blue band, the title in double height."""
    top = BLUE + NEWBG + YELLOW + DOUBLE + " " + title
    return {1: top, 2: top, 3: BLUE + NEWBG + WHITE + " " + sub, 4: RULE}


def entry(text, page):
    """An index line: the text, dots, the page number at the right."""
    dots = 34 - len(text)
    return WHITE + " " + text + " " + "." * (dots - 1) + YELLOW + page


FASTEXT = teletext.fastext("Logbook", "Watch", "", "Index")
LINKS = [0x200, 0x300, 0x100, 0x100, 0x100, 0x8FF]


def index():
    rows = banner("LynxFax", "The GB3OO pages")
    rows.update({
        6: YELLOW + " Welcome to LynxFax on GB3OO",
        8: WHITE + " The repeater's own pages, sent in the",
        9: WHITE + " same signal as the pictures.",
        11: CYAN + " INDEX",
        12: entry("Logbook: stations worked", "200"),
        13: entry("How to watch GB3OO", "300"),
        15: GREEN + " More pages coming soon.",
        21: RULE,
        22: WHITE + " Press the" + RED + "red" + WHITE + "button for the logbook.",
        24: FASTEXT,
    })
    return rows


def watch():
    rows = banner("HOW TO WATCH", "On air, on line and on the sofa")
    rows.update({
        6: YELLOW + " Lynx Receiver",
        7: WHITE + " For the Raspberry Pi: DATV from the",
        8: WHITE + " repeaters, straight to your TV.",
        10: YELLOW + " Lynx-Enigma2",
        11: WHITE + " For Enigma2 satellite boxes such",
        12: WHITE + " as the Zgemma H11S: the repeaters",
        13: WHITE + " are already tuned in.",
        15: YELLOW + " Lynx for Apple TV",
        16: GREEN + " Free on Apple TestFlight: see",
        17: GREEN + " gb3oo.co.uk/lynx-amateur-tv",
        18: YELLOW + " On line",
        19: WHITE + " Live on the BATC streamer.",
        21: RULE,
        22: WHITE + " LynxFax: teletext on GB3OO.",
        24: FASTEXT,
    })
    return rows


def main():
    folder = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "teletext")
    os.makedirs(folder, exist_ok=True)
    for no, rows, de in ((0x100, index(), "GB3OO index"),
                         (0x300, watch(), "How to watch GB3OO")):
        for r, t in rows.items():
            n = len(teletext.from_text(t))
            if n > 40:
                raise SystemExit(f"page {no:X} row {r}: {n} characters, 40 at most")
        teletext.write_tti(os.path.join(folder, f"P{no:03X}.tti"), no, rows, LINKS, de)
        print(f"wrote P{no:03X}.tti")


if __name__ == "__main__":
    main()
