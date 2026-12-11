#!/usr/bin/env python3
"""LynxFax, Lynx-Tx's teletext: EBU teletext pages in DVB (ETSI EN 300 472).

Pages are TTI files (the MRG format used by vbit2, Teefax and edit.tf) in
one folder. Every page is sent in turn, a header first (with the clock),
then its rows, then its Fastext links, so a receiver with teletext (VLC,
Enigma2 boxes such as the Zgemma, many TVs with a DVB tuner) finds it on
the teletext key, with the coloured keys jumping between pages.

The encoding follows ETS 300 706 (teletext itself) and EN 300 472 (how
DVB carries it):

  - every line is 42 bytes: two Hamming 8/4 address bytes (magazine and
    row), then 40 bytes, odd parity for text, Hamming for control;
  - lines go in PES packets (stream_id 0xBD, data_identifier 0x10), three
    to a TS packet, each as a data unit 0x02 (EBU teletext), 44 bytes:
    the line position, the framing code 0xE4, then the 42 bytes;
  - every byte after the line position is sent bit-reversed: DVB carries
    them in the order they would leave on a VBI line, first bit first.

    from teletext import Teletext
    ttx = Teletext("pages", pid=0x103, kbps=50)
    pkt = ttx.packet(pts90)              # one 188-byte TS packet

Run on its own it prints what it would send:
    python3 teletext.py --dir pages --dump
"""
import argparse
import datetime
import os
import sys
import time

try:
    from zoneinfo import ZoneInfo
except ImportError:                     # Python < 3.9
    ZoneInfo = None

# Hamming 8/4 (ETS 300 706 8.2), teletext bit order (bit 1 = LSB).
H84 = (0x15, 0x02, 0x49, 0x5E, 0x64, 0x73, 0x38, 0x2F,
       0xD0, 0xC7, 0x8C, 0x9B, 0xA1, 0xB6, 0xFD, 0xEA)
REV = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))

# Seconds a page with subpages shows each one, unless its file says (CT).
CYCLE_S = 8


def parity(c):
    """Odd parity on a 7-bit character."""
    c &= 0x7F
    return c | (0x80 if bin(c).count("1") % 2 == 0 else 0)


def ham(n):
    return H84[n & 0x0F]


def mrag(mag, row):
    """The two address bytes: magazine (8 is sent as 0) and row."""
    return bytes((ham((mag & 7) | ((row & 1) << 3)), ham(row >> 1)))


# The English character set (ETS 300 706 15.2, national option 000):
# what to send for the characters that differ from ASCII.
ENGLISH = {"£": 0x23, "#": 0x5F, "←": 0x5B, "½": 0x5C, "→": 0x5D, "↑": 0x5E,
           "—": 0x60, "¼": 0x7B, "‖": 0x7C, "¾": 0x7D, "÷": 0x7E}


def from_text(s):
    """Plain text (as Python sees it) to teletext codes, English set."""
    out = bytearray()
    for ch in s:
        if ch in ENGLISH:
            out.append(ENGLISH[ch])
        elif ord(ch) < 0x20 or 0x20 <= ord(ch) < 0x7F:
            out.append(ord(ch))
        else:
            out.append(0x20)
    return bytes(out)


def fastext(red="", green="", yellow="", cyan=""):
    """Row 24's four coloured-key labels, each centred in its quarter of the
    row (a colour code and nine characters), so the spacing looks even
    whatever the words (Justin, 11 Dec 2026)."""
    return "".join(chr(code) + label[:9].center(9)
                   for code, label in ((1, red), (2, green), (3, yellow), (6, cyan)))


# -- pages --------------------------------------------------------------------

class Subpage:
    def __init__(self):
        self.rows = {}                  # row -> 40 bytes of 7-bit codes
        self.links = None               # six page numbers (mag*0x100 + pp)
        self.subcode = 0
        self.cycle = CYCLE_S


def decode_ol(text):
    """One OL line's text to 40 7-bit codes. Control codes come either as
    ESC then the code + 0x40, or with the top bit set (0x80-0x9F)."""
    out = bytearray()
    i = 0
    while i < len(text) and len(out) < 40:
        c = ord(text[i])
        if c == 0x1B and i + 1 < len(text):
            i += 1
            out.append((ord(text[i]) - 0x40) & 0x7F)
        else:
            out.append(c & 0x7F)
        i += 1
    return bytes(out).ljust(40, b" ")


def parse_page_no(s):
    """'100', '1FF', '8 9 9'... as mag*0x100 + pp (hex digits, mag 1-8)."""
    v = int(s.strip()[:3], 16)
    mag = v >> 8
    if not 1 <= mag <= 8:
        raise ValueError(f"page {s}: magazine must be 1 to 8")
    return v


def read_tti(path):
    """A TTI file to (page number, [Subpage...]). A file may hold one page
    with several subpages, each starting at its own PN line."""
    page_no = None
    subs = []
    sub = None
    cycle = CYCLE_S
    with open(path, encoding="latin-1") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            if len(line) < 3 or line[2] != ",":
                continue
            key, val = line[:2], line[3:]
            if key == "PN":
                n = int(val.strip(), 16)          # mppss
                page_no = n >> 8 if n > 0xFFF else n
                if not 0x100 <= page_no <= 0x8FF:
                    raise ValueError(f"{path}: page number {val}")
                sub = Subpage()
                sub.cycle = cycle
                subs.append(sub)
            elif key == "CT":
                try:
                    cycle = max(1, int(val.split(",")[0]))
                except ValueError:
                    pass
                if sub:
                    sub.cycle = cycle
            elif key == "SC" and sub:
                try:
                    sub.subcode = int(val.strip(), 16) & 0x3F7F
                except ValueError:
                    pass
            elif key == "OL":
                if sub is None:
                    sub = Subpage()
                    subs.append(sub)
                row, _, text = val.partition(",")
                try:
                    r = int(row)
                except ValueError:
                    continue
                if 1 <= r <= 24:
                    sub.rows[r] = decode_ol(text)
            elif key == "FL":
                if sub is None:
                    continue
                try:
                    sub.links = [parse_page_no(x) for x in val.split(",")[:6]]
                except ValueError:
                    sub.links = None
    if page_no is None:
        raise ValueError(f"{path}: no PN line")
    # Several subpages and none numbered: number them 1, 2, 3...
    if len(subs) > 1 and all(s.subcode == 0 for s in subs):
        for i, s in enumerate(subs, 1):
            s.subcode = i
    return page_no, subs


def write_tti(path, page_no, rows, links=None, description="", subcode=0):
    """Write a one-subpage TTI file. rows: {row: text}, with control codes as
    characters below 0x20 and the English £ etc. as themselves. Written to a
    temporary name and renamed, so a reader never sees half a page."""
    lines = [f"DE,{description}", f"PN,{page_no:03X}00", f"SC,{subcode:04X}",
             "PS,8000"]
    for r in sorted(rows):
        codes = from_text(rows[r])[:40]
        text = "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c) for c in codes)
        lines.append(f"OL,{r},{text}")
    if links:
        lines.append("FL," + ",".join(f"{p:03X}" for p in links))
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="latin-1", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


# -- lines ---------------------------------------------------------------------

# " LynxFax 100 Thu 10 Dec 12:34/56", as CEEFAX and ORACLE did it.
HEADER_TEMPLATE = "\x07{service}\x03{page}\x07{date}{time}"


def header_line(page_no, subcode, erase, text):
    """Packet X/0: the page address, its subcode and control bits, then 32
    characters of header (the decoder writes columns 0-7 itself)."""
    mag = page_no >> 8
    pp = page_no & 0xFF
    c4 = 1 if erase else 0
    b = bytearray(mrag(mag, 0))
    b += bytes((ham(pp & 0xF), ham(pp >> 4),
                ham(subcode & 0xF), ham(((subcode >> 4) & 0x7) | (c4 << 3)),
                ham((subcode >> 8) & 0xF), ham((subcode >> 12) & 0x3),
                ham(0),                 # C7-C10: none
                ham(0x1)))              # C11 serial; C12-C14 000: English
    b += bytes(parity(c) for c in text[:32].ljust(32, b" "))
    return bytes(b)


def row_line(mag, row, codes):
    return mrag(mag, row) + bytes(parity(c) for c in codes)


def fastext_line(page_no, links):
    """Packet X/27/0: the six links (red, green, yellow, blue, the index
    key, and one the decoder may use), each to any subpage."""
    mag = page_no >> 8
    b = bytearray(mrag(mag, 27))
    b.append(ham(0))                    # designation code 0: Fastext links
    for link in (list(links) + [0x8FF] * 6)[:6]:
        lmag = (link >> 8) & 7
        rel = lmag ^ (mag & 7)          # the magazine, relative to this one
        pp = link & 0xFF
        b += bytes((ham(pp & 0xF), ham(pp >> 4),
                    ham(0xF), ham(0x7 | ((rel & 1) << 3)),
                    ham(0xF), ham(0x3 | ((rel >> 1) & 1) << 2 | ((rel >> 2) & 1) << 3)))
    b.append(ham(0xF))                  # link control: row 24 shown
    b += b"\x00\x00"                    # page check word: not used
    return bytes(b)


# -- the service ---------------------------------------------------------------

class Teletext:
    """Pages from a folder, as a never-ending stream of TS packets."""

    LINES_PER_PACKET = 3

    def __init__(self, folder, pid=0x103, kbps=50, service="LynxFax",
                 tz="Europe/London", rescan_s=2.0, log=None):
        self.folder = folder
        self.pid = pid
        self.service = service
        self.tz = ZoneInfo(tz) if (tz and ZoneInfo) else None
        self.rescan_s = rescan_s
        self.log = log or (lambda *x: print("[ttx]", *x, file=sys.stderr, flush=True))
        # TS packets a second, from the rate asked for.
        self.packets_per_s = max(1.0, kbps * 1000.0 / 1504.0)
        self.pages = {}                 # page number -> [Subpage]
        self.sent = {}                  # page number -> what went last
        self.mtimes = {}
        self.cc = 0
        self.field = 0
        self.queue = []
        self.order = []
        self.pos = 0
        self.next_scan = 0.0
        self.yellow = None              # (page, label): the yellow key, from yellow.json
        self.yellow_mtime = None
        self.scan(force=True)

    # Pages are re-read when a file changes, so a page written by another
    # program (the logbook) goes on air within a couple of seconds.
    def scan(self, force=False):
        now = time.monotonic()
        if not force and now < self.next_scan:
            return
        self.next_scan = now + self.rescan_s
        self.read_yellow()
        try:
            names = sorted(n for n in os.listdir(self.folder) if n.lower().endswith(".tti"))
        except OSError:
            names = []
        seen = {}
        changed = force
        for n in names:
            p = os.path.join(self.folder, n)
            try:
                seen[p] = os.stat(p).st_mtime_ns
            except OSError:
                continue
        if seen != self.mtimes:
            changed = True
        if not changed:
            return
        pages = {}
        for p in seen:
            try:
                no, subs = read_tti(p)
            except (OSError, ValueError) as e:
                self.log(f"skipped {os.path.basename(p)}: {e}")
                continue
            if subs:
                pages[no] = subs
        if pages.keys() != self.pages.keys():
            self.log(f"{len(pages)} pages: " + " ".join(f"{k:03X}" for k in sorted(pages)))
        self.pages = pages
        self.mtimes = seen
        self.order = sorted(pages)

    # The yellow key (11 Dec 2026, Justin: the weather on yellow): yellow.json
    # in the pages folder, {"page": "800", "label": "Weather"}, puts that page
    # on the yellow key of every page whose yellow key is spare (blank), its
    # label in row 24 too. The index keeps Next: the weather is listed on it. Written by Lynx-Tx while the
    # weather is on; gone, and the pages are as their files say.
    def read_yellow(self):
        path = os.path.join(self.folder, "yellow.json")
        try:
            m = os.stat(path).st_mtime_ns
        except OSError:
            self.yellow, self.yellow_mtime = None, None
            return
        if m == self.yellow_mtime:
            return
        self.yellow_mtime = m
        try:
            import json
            with open(path) as f:
                d = json.load(f)
            self.yellow = (parse_page_no(str(d["page"])), str(d.get("label") or "")[:9])
            self.sent.clear()           # pages change: send them with erase
        except (OSError, ValueError, KeyError) as e:
            self.log(f"yellow.json: {e}")
            self.yellow = None

    def with_yellow(self, page_no, sub):
        """(rows, links) with the yellow key put to the weather where it is spare."""
        rows, links = sub.rows, sub.links
        if not self.yellow or not links or len(links) < 3:
            return rows, links
        target, label = self.yellow
        if page_no >> 8 == target >> 8:     # the weather's own pages keep theirs
            return rows, links
        row = rows.get(24)
        if row is None:
            return rows, links
        y, c = row.find(b"\x03"), row.find(b"\x06")
        if y < 0 or c < y:
            return rows, links
        spare = not row[y + 1:c].strip()
        if not spare:
            return rows, links
        width = c - y - 1
        new = row[:y + 1] + label.encode("latin-1", "replace")[:width].center(width) + row[c:]
        links = list(links)
        links[2] = target
        return {**rows, 24: new}, links

    def now_local(self):
        return datetime.datetime.now(self.tz) if self.tz else datetime.datetime.now()

    def header_text(self, page_no):
        t = self.now_local()
        text = HEADER_TEMPLATE.format(service=self.service[:8],
                                      page=f"{page_no:03X}",
                                      date=t.strftime("%a %d %b"), time="")
        codes = from_text(text)[:24].ljust(24, b" ")
        return codes + t.strftime("%H:%M/%S").encode()   # clock: columns 32-39

    def page_lines(self, page_no):
        subs = self.pages[page_no]
        if len(subs) > 1:
            total = sum(s.cycle for s in subs)
            at = time.time() % total
            for sub in subs:
                if at < sub.cycle:
                    break
                at -= sub.cycle
        else:
            sub = subs[0]
        mag = page_no >> 8
        # Erase (C4) only when what is sent has changed, as Ceefax did:
        # set on every pass, some sets blank the page and redraw it.
        rows, links = self.with_yellow(page_no, sub)
        key = (sub.subcode, tuple(sorted(rows.items())), tuple(links or ()))
        erase = self.sent.get(page_no) != key
        self.sent[page_no] = key
        lines = [header_line(page_no, sub.subcode, erase, self.header_text(page_no))]
        for r in sorted(rows):
            lines.append(row_line(mag, r, rows[r]))
        if links:
            lines.append(fastext_line(page_no, links))
        # Then a filler header (page 8FF, never shown): it closes this page
        # at once. Without it, each page was closed only by the next page's
        # header, and libzvbi (VLC, ffmpeg) lost every other page: 100, 300,
        # 600 and 800 decoded, 200, 500 and 700 never (10 Dec 2026).
        lines.append(self.idle_line(page_no))
        return lines

    def idle_line(self, shown=0x100):
        """A header for page 8FF (never shown): between pages, and in place
        of them when there are none, so receivers still see the clock. Its
        text names the page just sent, so a rolling header reads 100, 200,
        300... as Ceefax's did, never 8FF (10 Dec 2026)."""
        return header_line(0x8FF, 0x3F7F, False, self.header_text(shown))

    def next_line(self):
        if not self.queue:
            self.scan()
            if self.order:
                if self.pos >= len(self.order):
                    self.pos = 0
                no = self.order[self.pos]
                self.pos += 1
                self.queue = self.page_lines(no)
            else:
                self.queue = [self.idle_line()]
        return self.queue.pop(0)

    def data_unit(self, line):
        """EN 300 472 data unit 0x02: field parity and line offset, the
        framing code, then the 42 bytes, bit-reversed."""
        self.field ^= 1 if self.unit_in_pes == 0 else 0
        offset = 7 + self.unit_in_pes
        self.unit_in_pes += 1
        return (bytes((0x02, 0x2C, 0xC0 | (self.field << 5) | offset, 0xE4))
                + line.translate(REV))

    def packet(self, pts):
        """One TS packet: a whole PES of three lines, stamped with pts
        (90 kHz). PES header data is padded to 0x24 bytes, as EN 300 472
        asks, so the PES is exactly 184 bytes."""
        self.unit_in_pes = 0
        units = b"".join(self.data_unit(self.next_line())
                         for _ in range(self.LINES_PER_PACKET))
        pts &= (1 << 33) - 1
        pts_b = bytes((0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF,
                       0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF,
                       0x01 | ((pts << 1) & 0xFE)))
        body = bytes((0x84, 0x80, 0x24)) + pts_b + b"\xff" * 31 + b"\x10" + units
        pes = b"\x00\x00\x01\xbd" + len(body).to_bytes(2, "big") + body
        assert len(pes) == 184, len(pes)
        head = bytes((0x47, 0x40 | ((self.pid >> 8) & 0x1F), self.pid & 0xFF,
                      0x10 | self.cc))
        self.cc = (self.cc + 1) & 0x0F
        return head + pes


# -- the PMT -------------------------------------------------------------------

def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def teletext_descriptor(language=b"eng", initial=0x100):
    """Descriptor 0x56: the language and the initial page (type 1)."""
    mag = (initial >> 8) & 7
    return bytes((0x56, 5)) + language[:3] + bytes(((0x01 << 3) | mag, initial & 0xFF))


class PmtPatcher:
    """Adds the teletext stream to a PMT on its way through: stream type
    0x06 (PES private data) with the teletext descriptor. The section's
    version goes up by one, so a receiver that kept a copy without
    teletext reads it again. Only single-packet PMTs (ffmpeg's always are)."""

    def __init__(self, pmt_pid, ttx_pid, language="eng", initial=0x100):
        self.pmt_pid = pmt_pid
        self.entry = (bytes((0x06, 0xE0 | (ttx_pid >> 8), ttx_pid & 0xFF))
                      + (0xF000 | 7).to_bytes(2, "big")
                      + teletext_descriptor(language.encode()[:3], initial))
        self.ttx_pid = ttx_pid
        self.cache = (None, None)

    def patch(self, p):
        if p[1] & 0x40 == 0 or ((p[1] & 0x1F) << 8 | p[2]) != self.pmt_pid:
            return p
        if self.cache[0] == p[4:]:
            return p[:4] + self.cache[1]
        afc = (p[3] >> 4) & 3
        if afc != 1:
            return p
        ptr = p[4]
        s = 5 + ptr
        if p[s] != 0x02:
            return p
        slen = ((p[s + 1] & 0x0F) << 8) | p[s + 2]
        end = s + 3 + slen                  # after the CRC
        if end > 188 or end + len(self.entry) > 188:
            return p
        body = bytearray(p[s:end - 4])
        # Already listed (a second Lynx-Tx stage, say): leave it.
        i = 12 + (((body[10] & 0x0F) << 8) | body[11])
        while i + 5 <= len(body):
            if ((body[i + 1] & 0x1F) << 8 | body[i + 2]) == self.ttx_pid:
                return p
            i += 5 + (((body[i + 3] & 0x0F) << 8) | body[i + 4])
        body += self.entry
        n = len(body) + 4 - 3
        body[1] = (body[1] & 0xF0) | (n >> 8)
        body[2] = n & 0xFF
        # A new version, and a different one for different teletext
        # settings: with the same version after a restart, a receiver or a
        # re-multiplexer (Lynx-Edge's zap) keeps the PMT it has, so a new
        # first page never reached them (GB3OO, 10 Dec 2026).
        v = (body[5] >> 1) & 0x1F
        bump = 1 + crc32_mpeg(self.entry) % 31          # 1 to 31: never the original
        body[5] = (body[5] & 0xC1) | (((v + bump) & 0x1F) << 1)
        sec = bytes(body) + crc32_mpeg(body).to_bytes(4, "big")
        out = p[4:s] + sec
        out = out + b"\xff" * (184 - len(out))
        self.cache = (p[4:], out)
        return p[:4] + out


# -- on its own ---------------------------------------------------------------

def _dump(folder):
    t = Teletext(folder)
    if not t.order:
        print("no pages")
        return
    for no in t.order:
        subs = t.pages[no]
        print(f"page {no:03X}: {len(subs)} subpage(s)"
              + (f", links {' '.join(f'{x:03X}' for x in subs[0].links)}" if subs[0].links else ""))
        for r in sorted(subs[0].rows):
            print(f"  {r:2d} " + "".join(chr(c) if c >= 0x20 else "." for c in subs[0].rows[r]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", required=True, help="folder of TTI pages")
    ap.add_argument("--dump", action="store_true", help="list the pages as read")
    a = ap.parse_args()
    _dump(a.dir)
