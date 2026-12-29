"""Send log lines to a syslog server (UDP, RFC 3164), 18 Dec 2026.

Off unless a server is set (the Settings page, or `syslog_server` in the
config): nothing kept on the SD card, nothing to install, no root. A
station's Tx and Deck can then be read side by side on one server (a
Synology's Log Center, rsyslog, ...).

    server: "192.168.40.10" or "logs.example:5514" ("" = off)
"""
from __future__ import annotations

import re
import socket
import sys
import threading
import time

_lock = threading.Lock()
_state = {"addr": None, "sock": None, "tag": "lynx", "host": socket.gethostname(), "server": ""}

# facility "user" (1); severities: 3 error, 4 warning, 6 info
SEV = {"error": 3, "warning": 4, "info": 6}


def parse(server: str):
    """(host, port) from "host" or "host:port"; None for empty. ValueError
    if it is not an address."""
    v = (server or "").strip()
    if not v:
        return None
    m = re.fullmatch(r"\[?([A-Za-z0-9.\-:]+?)\]?(?::(\d{1,5}))?", v)
    if not m or (m.group(2) and not 0 < int(m.group(2)) < 65536):
        raise ValueError("a syslog server is an address or name, with :port if not 514")
    return m.group(1), int(m.group(2) or 514)


def configure(server: str, tag: str):
    """Point the sender at a server ("" = off). Raises ValueError for an
    address that is not one. Fire and forget: UDP, never waits."""
    hp = parse(server)
    with _lock:
        if _state["sock"] is not None:
            _state["sock"].close()
        _state.update(addr=None, sock=None, tag=tag, server=(server or "").strip())
        if hp:
            # A name is looked up once, here: never per line, so a slow or
            # broken DNS can never hold up logging. Not found: off, said once.
            try:
                fam, _, _, _, sa = socket.getaddrinfo(hp[0], hp[1], type=socket.SOCK_DGRAM)[0]
            except OSError as e:
                print(f"[syslog] cannot find {hp[0]} ({e}): not sending", file=sys.__stderr__)
                return
            _state["addr"] = sa
            _state["sock"] = socket.socket(fam, socket.SOCK_DGRAM)
            _state["sock"].setblocking(False)


def server() -> str:
    return _state["server"]


def send(msg: str, severity: str = "info"):
    """One line to the server, if one is set. Never raises, never blocks."""
    st = _state
    if not st["addr"] or st["sock"] is None:
        return
    msg = str(msg).rstrip()
    if not msg:
        return
    if severity == "info":
        low = msg.lower()
        if "error" in low or "failed" in low or "traceback" in low:
            severity = "error"
        elif "warning" in low or "unstable" in low or "stuck" in low:
            severity = "warning"
    pri = 8 + SEV.get(severity, 6)
    t = time.localtime()
    stamp = time.strftime("%b ", t) + f"{t.tm_mday:2d}" + time.strftime(" %H:%M:%S", t)
    line = f"<{pri}>{stamp} {st['host']} {st['tag']}: {msg}"[:1400]
    try:
        st["sock"].sendto(line.encode("utf-8", "replace"), st["addr"])
    except OSError:
        pass


# a web server's line for a request that went fine: not worth sending
_ACCESS_OK = re.compile(r'"(GET|POST|PUT|HEAD|OPTIONS) \S+ HTTP/[\d.]+" [23]\d\d\b')


class Tee:
    """Wraps stdout/stderr: everything still goes where it went, and each
    whole line also goes to the syslog server."""

    def __init__(self, stream):
        self._s = stream
        self._buf = ""

    def write(self, text):
        n = self._s.write(text)
        if _state["addr"]:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if not _ACCESS_OK.search(line):    # not every page poll
                    send(line)
            if len(self._buf) > 4000:
                send(self._buf)
                self._buf = ""
        return n

    def flush(self):
        return self._s.flush()

    def __getattr__(self, name):
        return getattr(self._s, name)


def tee_std():
    if not isinstance(sys.stdout, Tee):
        sys.stdout = Tee(sys.stdout)
    if not isinstance(sys.stderr, Tee):
        sys.stderr = Tee(sys.stderr)
