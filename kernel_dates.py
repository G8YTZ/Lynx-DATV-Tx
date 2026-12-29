"""Which kernels carry the HDMI-input sound fixes. Shared by switcher.py
(which turns 5.1 capture on) and lynx_tx.py (the kernel badge), so the
two never disagree. No imports beyond the standard library."""
import re
import time

# Armbian's vendor kernel (the Orange Pi 5 Plus): the rk-6.1-rkr7.2 branch
# took the capture fix on 11 Dec 2026 (98b7aec) and Radxa's 5.1 fix, our
# PR #653, on 19 Dec 2026 (3a4a4d2). Every kernel built from 20 Dec has both.
# The version string is 6.1.x-vendor-rk35xx for every build, so the build
# date in `uname -v` is what tells them apart.
ARMBIAN_FIXED_FROM = (2026, 12, 20)


def armbian_fixed(release: str, version: str) -> bool:
    if not re.match(r"6\.1\.\d+-vendor-rk35xx$", release):
        return False
    m = re.search(r"\b([A-Z][a-z]{2}) +(\d{1,2}) [\d:]+ (?:[A-Z]{2,5} )?(\d{4})\b", version)
    if not m:
        return False
    try:
        t = time.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y")
    except ValueError:
        return False
    return (t.tm_year, t.tm_mon, t.tm_mday) >= ARMBIAN_FIXED_FROM
