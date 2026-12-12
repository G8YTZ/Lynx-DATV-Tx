#!/usr/bin/env python3
"""LynxFax MIC (Monitoring & Information Centre, after the BBC's): every
SNMP status point of the Lynx units on one teletext page, a unit to a
subpage (or two when it has more than a screen's worth).

Reads each unit over SNMP (v2c), the transmitter itself and any Lynx Deck,
Lynx-Edge (and later Lynx-Rx and the combiner) by address, and draws the
pages from the Lynx MIB (mibs/LYNX-MIB.txt): names, state words and units
come from there, so a unit or object added to the MIB appears here with no
change to this file.

    python3 tools/ttx_mic.py --unit 127.0.0.1 --unit "192.168.40.117" \\
        --unit "192.168.40.103 public" --station GB3JT --out preview/
    python3 tools/ttx_mic.py ... --post http://127.0.0.1:8080

A unit is "ADDRESS[:PORT] [COMMUNITY]"; the community defaults to --community
(lynx, as Lynx-Tx and Lynx Deck use; Lynx-Edge's own agent uses public
unless set otherwise). "ups ADDRESS [COMMUNITY]" is an APC UPS's network
card (PowerNet MIB, SNMP v1, community public unless given); a plain address
that is not a Lynx unit is tried as a UPS too, so "ups" is optional.
"""
import argparse
import os
import re
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import teletext  # noqa: E402
import ttx_website as web  # noqa: E402

RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = (chr(c) for c in range(1, 8))
BASE = (1, 3, 6, 1, 4, 1, 8072, 9999, 1)          # lynx
MIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mibs", "LYNX-MIB.txt")
ROWS = 16                                          # rows 6 to 21
CYCLE_S = 15
MAX_SCREENS = 20

# ── SNMP v2c, just enough: GETNEXT walks ──────────────────────

def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _len(len(body)) + body


def _int(n):
    b = n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big", signed=True)
    return _tlv(0x02, b)


def _oid(oid):
    out = bytearray([40 * oid[0] + oid[1]])
    for n in oid[2:]:
        chunk = [n & 0x7F]
        n >>= 7
        while n:
            chunk.append(0x80 | (n & 0x7F))
            n >>= 7
        out += bytes(reversed(chunk))
    return _tlv(0x06, bytes(out))


def _read(buf, i):
    tag = buf[i]
    n = buf[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[i:i + k], "big")
        i += k
    return tag, buf[i:i + n], i + n


def _parse_oid(b):
    out = [b[0] // 40, b[0] % 40]
    n = 0
    for c in b[1:]:
        n = (n << 7) | (c & 0x7F)
        if not c & 0x80:
            out.append(n)
            n = 0
    return tuple(out)


def _value(tag, b):
    if tag == 0x02:                                 # INTEGER
        return int.from_bytes(b, "big", signed=True)
    if tag in (0x41, 0x42, 0x43, 0x46):             # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(b, "big")
    if tag == 0x04:
        return b.decode("utf-8", "replace")
    if tag == 0x06:
        return _parse_oid(b)
    return None                                     # NULL, noSuchObject, endOfMibView


def getnext(host, port, community, oid, timeout=2.0, retries=1, version=1, op=0xA1):
    """One GETNEXT: (next oid, value), or None at the end of the MIB view.
    version 1 is SNMP v2c, 0 is v1 (an APC UPS card); op 0xA0 is a GET."""
    rid = int(time.time() * 1000) & 0x7FFFFFFF
    vb = _tlv(0x30, _oid(oid) + b"\x05\x00")
    pdu = _tlv(op, _int(rid) + _int(0) + _int(0) + _tlv(0x30, vb))
    msg = _tlv(0x30, _int(version) + _tlv(0x04, community.encode()) + pdu)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(retries + 1):
            s.sendto(msg, (host, port))
            try:
                data, _ = s.recvfrom(65535)
            except socket.timeout:
                continue
            _, seq, _ = _read(data, 0)
            i = 0
            for _ in range(2):                      # version, community
                _, _, i = _read(seq, i)
            _, pdu_body, _ = _read(seq, i)
            j = 0
            _, r, j = _read(pdu_body, j)
            if int.from_bytes(r, "big") != rid:
                continue
            _, err, j = _read(pdu_body, j)
            _, _, j = _read(pdu_body, j)
            if int.from_bytes(err, "big"):
                return None
            _, vbl, _ = _read(pdu_body, j)
            _, one, _ = _read(vbl, 0)
            _, oid_b, k = _read(one, 0)
            tag, val, _ = _read(one, k)
            if tag in (0x80, 0x81, 0x82):           # noSuchObject, noSuchInstance, endOfMibView
                return None
            return _parse_oid(oid_b), _value(tag, val)
    raise TimeoutError("not answering")


def walk(host, port, community, root=BASE, limit=400):
    out, oid = {}, root
    for _ in range(limit):
        got = getnext(host, port, community, oid)
        if got is None or got[0][:len(root)] != root:
            break
        oid = got[0]
        out[oid] = got[1]
    return out


# ── The MIB: names, state words, units ────────────────────────

def read_mib(path=MIB):
    """{oid: (name, syntax text, units)} for every object, and the branch
    names {oid: name} (lynxTx, lynxDeck...)."""
    text = re.sub(r"--[^\n]*", "", open(path, encoding="utf-8").read())
    conv = {}
    for m in re.finditer(r"(\w+)\s*::=\s*TEXTUAL-CONVENTION.*?SYNTAX\s+(.*?)\n\s*\n", text, re.S):
        conv[m.group(1)] = " ".join(m.group(2).split())
    parents = {"lynx": BASE}
    defs = []
    for m in re.finditer(r"^(\w+)\s+(OBJECT IDENTIFIER|OBJECT-TYPE|MODULE-IDENTITY|OBJECT-GROUP|"
                         r"MODULE-COMPLIANCE)(.*?)::=\s*\{\s*(\w+)\s+(\d+)\s*\}", text, re.S | re.M):
        defs.append((m.group(1), m.group(2), m.group(3), m.group(4), int(m.group(5))))
    objects, branches = {}, {}
    for _ in range(4):                              # parents may come after children
        for name, kind, body, parent, num in defs:
            if parent not in parents or name in parents:
                continue
            oid = parents[parent] + (num,)
            parents[name] = oid
            if kind == "OBJECT IDENTIFIER" and parent == "lynx":
                branches[oid] = name
            if kind == "OBJECT-TYPE":
                syn = re.search(r"SYNTAX\s+(.*?)\n\s*(UNITS|MAX-ACCESS|ACCESS)", body, re.S)
                units = re.search(r'UNITS\s+"([^"]*)"', body)
                s = " ".join(syn.group(1).split()) if syn else ""
                objects[oid] = (name, conv.get(s, s), units.group(1) if units else "")
    return objects, branches


UNIT_NAMES = {"lynxTx": "Lynx-Tx", "lynxRx": "Lynx-Rx", "lynxDeck": "Lynx Deck",
              "lynxEdge": "Lynx-Edge", "lynxCombiner": "Combiner"}
WORDS = {"Sdr": "SDR", "Pa": "PA", "Cpu": "CPU", "Hdmi": "HDMI", "Cma": "CMA", "Tx": "TX",
         "Rx": "RX", "Ref": "Reference", "Fwd": "Forward", "Mem": "Memory", "Anon": "used",
         "Srt": "SRT", "Rtmp": "RTMP", "Mer": "MER", "Ok": "OK", "By": "by"}
LABELS = {"lynxCpuTemp": "Temperature", "lynxDeckCpuTemp": "Temperature",
          "lynxTxState": "Transmitter", "lynxTxFrequency": "Frequency", "lynxTxPower": "Power setting",
          "lynxFwdPower": "Forward power", "lynxMemAnonMB": "Memory used",
          "lynxDeckState": "Deck", "lynxDeckTimeSynced": "Clock synced",
          "lynxRefState": "10 MHz reference", "lynxFanPercent": "Fan", "lynxCameraState": "Camera",
          "lynxDriveState": "Drive control", "lynxEdgeInputState": "Input",
          "lynxRxState": "Receiver", "lynxRxCpuTemp": "Temperature", "lynxRxFanPercent": "Fan",
          "lynxRxTunerOnline": "Picotuner online", "lynxRxRemotesDown": "Remote Rx down",
          "lynxRxRemotes": "Remote Rx", "lynxRxBatcOnline": "BATC reachable",
          "lynxRxTriWatch": "Tri-Watch", "lynxRxModcod": "MODCOD",
          }
# A receiver's signal figures read 0 while it searches: shown as "-".
ZERO_IS_NONE = {"lynxRxFrequency", "lynxRxSymbolRate", "lynxRxMer",
                "lynxRxMargin", "lynxRxLevel", "lynxRxRemFrequency"}
BAD = {"fault", "lockout", "mutedBySdr", "notAnswering", "playerFault", "stalled", "absent",
       "partlyOn", "tunerOffline"}
WARN = {"holdover", "acquire", "retrying", "restarting", "settling", "bars", "unstable",
        "unknown", "waiting", "held", "searching"}
GOOD = {"onAir", "locked", "live", "playing", "ok", "on", "onTarget", "tracking", "none",
        "receiving"}


def camel_words(s):
    return re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", s)


def label_for(name, branch):
    if name in LABELS:
        return LABELS[name]
    s = name[len("lynx"):] if name.startswith("lynx") else name
    b = branch[len("lynx"):] if branch.startswith("lynx") else ""
    if b and s.startswith(b) and len(s) > len(b):
        s = s[len(b):]
    s = re.sub(r"(MB|DeciC|DeciW|CentiDb|Pct|KHz|Percent)$", "", s)
    if s.startswith("Rem") and not s.startswith("Remote"):
        s = s[3:]
    return sentence(camel_words(s)) or name


def sentence(words):
    """Words to "Sentence case", acronyms (SDR, PA, CPU...) kept."""
    out = []
    for k, w in enumerate(words):
        w = WORDS.get(w, WORDS.get(w.capitalize(), w))
        if not w.isupper():
            w = w.capitalize() if k == 0 else w.lower()
        out.append(w)
    return " ".join(out)


def enum_word(syntax, v):
    m = re.search(r"\{(.*)\}", syntax)
    if not m:
        return None
    for name, num in re.findall(r"(\w+)\((\d+)\)", m.group(1)):
        if int(num) == v:
            return name
    return None


def nice_word(w):
    return sentence(camel_words(w)) or w


def uptime(s):
    d, s = divmod(int(s), 86400)
    h, s = divmod(s, 3600)
    return (f"{d}d {h:02d}h" if d else f"{h}h {s // 60:02d}m")


def render(syntax, units, v):
    """(text, colour) for one value."""
    if v is None:
        return "-", WHITE
    if syntax.startswith("TruthValue"):
        return ("Yes", GREEN) if v == 1 else ("No", WHITE)
    if isinstance(v, int) and "{" in syntax:
        w = enum_word(syntax, v)
        if w is None:
            return str(v), WHITE
        colour = RED if w in BAD else YELLOW if w in WARN else GREEN if w in GOOD else WHITE
        return nice_word(w), colour
    if isinstance(v, str):
        return v or "-", WHITE
    u = units.lower()
    if "tenth" in u or u.startswith("0.1"):
        unit = ("C" if ("degree" in u or "celsius" in u) else "W" if "watt" in u
                else "dBm" if "dbm" in u else "")
        return f"{v / 10:.1f} {unit}".strip(), WHITE
    if "hundredth" in u:
        return f"{v / 100:.2f} dB", WHITE
    if u == "seconds":
        return uptime(v), WHITE
    if u in ("mb", "megabytes"):
        return (f"{v / 1024:.1f} GB" if v >= 1024 else f"{v} MB"), WHITE
    if u == "kbit/s":
        return (f"{v / 1000:.2f} Mb/s" if v >= 1000 else f"{v} kb/s"), WHITE
    if u == "khz":
        return f"{v / 1000:.3f} MHz", WHITE
    if u == "ks/s":
        return f"{v} kS/s", WHITE
    if u == "percent":
        return f"{v}%", WHITE
    if u == "milliseconds":
        return f"{v} ms", WHITE
    return str(v), WHITE


# ── A UPS (APC PowerNet MIB, SNMP v1) ─────────────────────────
# Justin, 12 Dec 2026: GB3OO's APC Smart-UPS 2200 (network card at
# 192.168.60.11, v1, community public), the same points Home Assistant
# reads (docs/home-assistant/lynx_tx_configuration.yaml). A unit line
# "ups ADDRESS [COMMUNITY]" puts it on a subpage of its own.

APC = (1, 3, 6, 1, 4, 1, 318, 1, 1, 1)
UPS_STATUS = {1: ("Unknown", YELLOW), 2: ("On line", GREEN), 3: ("ON BATTERY", RED),
              4: ("On line, boost", YELLOW), 5: ("Timed sleep", RED), 6: ("Software bypass", YELLOW),
              7: ("OFF", RED), 8: ("Rebooting", YELLOW), 9: ("Switched bypass", YELLOW),
              10: ("Bypass: fault", RED), 11: ("Asleep, no mains", RED),
              12: ("On line, trim", YELLOW), 13: ("Eco mode", GREEN), 14: ("Hot standby", YELLOW),
              15: ("Battery test", YELLOW), 16: ("Static bypass", RED),
              17: ("Bypass standby", YELLOW), 18: ("Power saving", GREEN),
              20: ("eConversion", GREEN), 28: ("Self-test", YELLOW)}
UPS_BATTERY = {1: ("Unknown", YELLOW), 2: ("Normal", GREEN), 3: ("LOW", RED), 4: ("FAULT", RED)}
UPS_REPLACE = {1: ("No", GREEN), 2: ("YES", RED)}
UPS_CAUSE = {1: "None", 2: "High mains", 3: "Brownout", 4: "Blackout", 5: "Small sag",
             6: "Deep sag", 7: "Small spike", 8: "Large spike", 9: "Self-test",
             10: "Mains changing"}
UPS_TEST = {1: ("Passed", GREEN), 2: ("FAILED", RED), 3: ("Invalid test", YELLOW),
            4: ("In progress", YELLOW)}
UPS_POINTS = {"model": (1, 1, 1), "status": (4, 1, 1), "capacity": (2, 2, 1), "runtime": (2, 2, 3),
              "battery": (2, 1, 1), "replace": (2, 2, 4), "temp": (2, 2, 2), "bvolts": (2, 2, 8),
              "onbatt": (2, 1, 2), "vin": (3, 2, 1), "vmax": (3, 2, 2), "vmin": (3, 2, 3),
              "fin": (3, 2, 4), "cause": (3, 2, 5), "vout": (4, 2, 1), "fout": (4, 2, 2),
              "load": (4, 2, 3), "amps": (4, 2, 4), "test": (7, 2, 3), "testdate": (7, 2, 4)}


def ups_read(host, port, community):
    """{point: value} by GET, v1; a point the card lacks is left out."""
    out, answers = {}, 0
    for key, tail in UPS_POINTS.items():
        try:
            # An APC card can be slow to answer while it is busy (its web
            # page, Home Assistant's own polls): 3 s, three tries.
            got = getnext(host, port, community, APC + tail + (0,), timeout=3.0, retries=2,
                          version=0, op=0xA0)
        except TimeoutError:
            if not answers:
                raise TimeoutError("no SNMP v1 reply")
            continue
        answers += 1
        if got is not None and got[1] is not None:
            out[key] = got[1]
    if answers and not out:
        raise ValueError("replied, no APC data")
    return out


def ups_lines(v):
    """The UPS's lines, in Home Assistant's words, worst news in red."""
    def mins(ticks):
        m = int(ticks // 6000)
        return f"{m // 60} h {m % 60:02d} min" if m >= 120 else f"{m} min"
    lines = []
    if "model" in v:
        lines.append(("Model", str(v["model"]).strip() or "-", WHITE))
    if "status" in v:
        lines.append(("Status",) + UPS_STATUS.get(v["status"], (str(v["status"]), WHITE)))
    if "capacity" in v:
        c = v["capacity"]
        lines.append(("Battery charge", f"{c}%", GREEN if c >= 90 else YELLOW if c >= 50 else RED))
    if "runtime" in v:
        m = v["runtime"] / 6000
        lines.append(("Runtime", mins(v["runtime"]), GREEN if m >= 15 else YELLOW if m >= 5 else RED))
    if "battery" in v:
        lines.append(("Battery",) + UPS_BATTERY.get(v["battery"], (str(v["battery"]), WHITE)))
    if "replace" in v:
        lines.append(("Replace battery",) + UPS_REPLACE.get(v["replace"], (str(v["replace"]), WHITE)))
    if "temp" in v:
        t = v["temp"]
        lines.append(("Battery temperature", f"{t} C", WHITE if t < 35 else YELLOW if t < 45 else RED))
    if "bvolts" in v:
        lines.append(("Battery voltage", f"{v['bvolts']} V", WHITE))
    if v.get("onbatt"):
        lines.append(("Time on battery", uptime(v["onbatt"] / 100), RED if v.get("status") == 3 else WHITE))
    if "vin" in v:
        lines.append(("Mains in", f"{v['vin']} V" + (f" {v['fin']} Hz" if "fin" in v else ""),
                      RED if v["vin"] < 100 else WHITE))
    if "vmin" in v and "vmax" in v:
        lines.append(("Mains min/max", f"{v['vmin']}/{v['vmax']} V", WHITE))
    if "vout" in v:
        lines.append(("Output", f"{v['vout']} V" + (f" {v['fout']} Hz" if "fout" in v else ""), WHITE))
    if "load" in v:
        ld = v["load"]
        lines.append(("Load", f"{ld}%" + (f" {v['amps']} A" if "amps" in v else ""),
                      WHITE if ld < 80 else YELLOW if ld < 95 else RED))
    if "cause" in v:
        lines.append(("Last transfer", UPS_CAUSE.get(v["cause"], str(v["cause"])), WHITE))
    if "test" in v:
        word, colour = UPS_TEST.get(v["test"], (str(v["test"]), WHITE))
        date = str(v.get("testdate") or "").strip()
        lines.append(("Self-test", (word + " " + date).strip(), colour))
    return lines[:ROWS]


# ── The pages ─────────────────────────────────────────────────

def _col(cols, *ends, skip=()):
    """The first cell whose column name ends with one of ends."""
    for (name, syntax, units), v in cols:
        if name.endswith(ends) and not name.endswith(skip):
            return (name, syntax, units), v
    return None


def table_line(cols, idx):
    """One table row as a line: its name, then state, rate and viewers."""
    name = _col(cols, "Name", skip=("FeedName",)) or _col(cols, "FeedName")
    label = str(name[1]) if name else "Row " + ".".join(map(str, idx))
    parts, colour = [], WHITE
    state = _col(cols, "State", "OnAir")
    if state:
        (n, syn, u), v = state
        if syn.startswith("TruthValue"):
            text, colour = ("On air", GREEN) if v == 1 else ("Off air", WHITE)
        else:
            text, colour = render(syn, u, v)
        parts.append(text)
    rate = _col(cols, "Rate")
    if rate:
        parts.append(render(rate[0][1], rate[0][2], rate[1])[0])
    viewers = _col(cols, "Viewers")
    if viewers and viewers[1]:
        parts.append(f"{viewers[1]} viewers")
    return label, " ".join(parts), colour


def unit_screens(where, values, objects, branches):
    """[(subtitle, [(label, text, colour)])] for one unit's walk: every
    scalar, then every table, a line a row under the table's name."""
    out = []
    by_branch = {}
    for oid, v in sorted(values.items()):
        by_branch.setdefault(oid[:len(BASE) + 1], []).append((oid, v))
    for b, items in sorted(by_branch.items()):
        bname = branches.get(b, "lynx")
        title = f"{UNIT_NAMES.get(bname, bname)} {where}".strip()
        lines, tables = [], {}
        for oid, v in items:
            if oid[-1] == 0 and oid[:-1] in objects:            # a scalar
                name, syntax, units = objects[oid[:-1]]
                text, colour = ("-", WHITE) if name in ZERO_IS_NONE and v == 0 else render(syntax, units, v)
                lines.append((label_for(name, bname), text, colour))
                continue
            for k in range(len(oid) - 1, len(b), -1):           # a table cell: column + index
                col = objects.get(oid[:k])
                if col:
                    entry, idx = oid[:k - 1], oid[k:]
                    tables.setdefault(entry, {}).setdefault(idx, []).append((col, v))
                    break
            else:
                # Not in this copy of the MIB (a unit newer than this
                # transmitter): show it by number rather than leave a blank
                # subpage (G8YTZ, 12 Dec 2026).
                lines.append(("Object " + ".".join(map(str, oid[len(b):])), str(v)[:18], WHITE))
        for entry, rows in sorted(tables.items()):
            table = objects.get(entry[:-1])
            head = label_for(table[0], bname) if table else "Table"
            head = re.sub(r" table$", "", head, flags=re.I)
            lines.append(((head + "s").upper(), "", CYAN))
            for idx, cols in sorted(rows.items()):
                lines.append(table_line(cols, idx))
        for k in range(0, len(lines), ROWS) or [0]:
            out.append((title, lines[k:k + ROWS]))
    return out


def page_rows(title, lines, station, j, n, when):
    rows = web.banner("MIC", title[:36])
    # The full name in double height: 31 characters, room for 35 after the
    # colour codes (Justin, 11 Dec 2026).
    top = BLUE + web.NEWBG + YELLOW + web.DOUBLE + " Monitoring & Information Centre"
    rows[1] = rows[2] = top
    for r, (label, text, colour) in enumerate(lines, 6):
        label = label[:19]
        rows[r] = CYAN + " " + label + " " * (19 - len(label)) + colour + text[:18]
    rows[22] = web.RULE
    foot = f" {station} at {when}"[:30]
    more = f"{j}/{n}" if n > 1 else ""
    rows[23] = WHITE + foot + " " * (38 - len(foot) - len(more)) + YELLOW + more
    rows[24] = teletext.fastext("Logbook", "Watch", "", "Index")
    return rows


def tti(no, subs):
    lines = ["DE,MIC: Monitoring & Information Centre", f"CT,{CYCLE_S},T"]
    many = len(subs) > 1
    for j, rows in enumerate(subs, 1):
        # Subcodes in BCD, as broadcasters number them (subpage 10 is 0x10,
        # which a TV shows as 10, not 0A).
        bcd = int(str(j), 16) if many else 0
        lines += [f"PN,{no:03X}{bcd:02X}", f"SC,{bcd:04X}", "PS,8000"]
        for r in sorted(rows):
            codes = teletext.from_text(rows[r])[:40]
            lines.append(f"OL,{r}," + "".join("\x1b" + chr(c + 0x40) if c < 0x20 else chr(c)
                                              for c in codes))
        lines.append("FL,200,300,100,100,100,8FF")
    return "\r\n".join(lines) + "\r\n"


def parse_unit(s, community):
    parts = s.split()
    if parts and parts[0].lower() == "ups":
        parts = parts[1:]
    host, _, port = parts[0].partition(":")
    return host, int(port or 161), (parts[1] if len(parts) > 1 else community)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--unit", action="append", default=[],
                    help='"ADDRESS[:PORT] [COMMUNITY]", one per unit (repeat); 127.0.0.1 is this transmitter')
    ap.add_argument("--community", default="lynx")
    ap.add_argument("--page", default="643")
    ap.add_argument("--station", default="")
    ap.add_argument("--out", help="also write the TTI file here")
    ap.add_argument("--post", action="append", default=[], help="Lynx-Tx address (repeat)")
    a = ap.parse_args()
    no = teletext.parse_page_no(a.page)
    objects, branches = read_mib()
    when = time.strftime("%H:%M %d %b")
    screens, answered = [], 0
    for u in a.unit or ["127.0.0.1"]:
        words = u.split()
        is_ups = words[0].lower() == "ups"
        given = len(words) > (2 if is_ups else 1)            # a community on the line
        host, port, community = parse_unit(u, "public" if is_ups else a.community)
        where = "" if host in ("127.0.0.1", "localhost") else host if port == 161 else f"{host}:{port}"
        values, why = {}, ""
        if not is_ups:
            try:
                values = walk(host, port, community)
            except (OSError, TimeoutError, ValueError, IndexError) as e:
                why = str(e)
        if not values and host not in ("127.0.0.1", "localhost"):
            # Not a Lynx unit (or no answer to v2c): an APC UPS card answers
            # v1 only, so it is tried that way, "ups" before the address or
            # not (Justin, 12 Dec 2026: "nothing else has this").
            try:
                points = ups_read(host, port, community if given else "public")
            except (OSError, TimeoutError, ValueError, IndexError) as e:
                points = None
                why = str(e)
            if points:
                answered += 1
                screens.append((f"UPS {where}", ups_lines(points)))
                continue
        if why or is_ups:
            screens.append((f"Unit {host}", [("Status", "Not answering", RED),
                                             ("Address", f"{host}:{port}", WHITE),
                                             ("Tried", "Lynx v2c, UPS v1" if not is_ups else "UPS, SNMP v1", WHITE),
                                             ("Reason", (why or "no reply")[:18], WHITE)]))
            continue
        if not values:
            screens.append((f"Unit {host}", [("Status", "No Lynx objects", RED),
                                             ("Address", f"{host}:{port}", WHITE),
                                             ("Community", community, WHITE)]))
            continue
        answered += 1
        screens += unit_screens(where, values, objects, branches)
    # More than the website's nine: a unit to a subpage, and a repeater site
    # soon has ten (GB3JT, 12 Dec 2026: the UPS fell off the end as the
    # tenth). Twenty at 15 s each is a five-minute round; the Fastext keys
    # and the subpage number let a viewer step through instead of waiting.
    screens = screens[:MAX_SCREENS]
    subs = [page_rows(t, lines, a.station.upper(), j, len(screens), when)
            for j, (t, lines) in enumerate(screens, 1)]
    text = tti(no, subs)
    name = f"P{no:03X}"
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, name + ".tti"), "w", encoding="latin-1", newline="") as f:
            f.write(text)
    failed = 0
    for base in a.post:
        try:
            web.send(base, name, text)
        except Exception as e:
            print(f"{base}: {name} not sent: {e}", file=sys.stderr)
            failed += 1
    print(f"MIC page {no:03X}: {answered} of {len(a.unit or [1])} units answered, {len(subs)} screens"
          + (", sent" if a.post and not failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
