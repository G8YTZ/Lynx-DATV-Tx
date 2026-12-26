#!/bin/bash
# ============================================================
#  Lynx-DATV-Tx installer
#
#  One script, everything: packages (GNU Radio with Ron Economos W6RZ's
#  DVB-S2 blocks), TSDuck, the video loopback, Ron's gr-atsc3, the patched Rockchip HEVC encoder,
#  fan control,
#  Lynx-Tx itself, the direct link to the SDR and the service that
#  starts it at boot.
#
#  For a Radxa ROCK 5T on Radxa's Debian 12 image, run as the normal
#  user (radxa on a ROCK; on Armbian the one made at first boot), not root:
#
#    curl -sSL https://raw.githubusercontent.com/G8YTZ/Lynx-DATV-Tx/main/install.sh | bash
#
#  Safe to run again: each step checks whether it is already done, so a
#  second run only updates the code and fills in anything missing.
#  About 15 minutes on a fresh ROCK (timed 20 Oct 2026), most of it compiling.
# ============================================================
set -euo pipefail

REPO_URL="https://github.com/G8YTZ/Lynx-DATV-Tx.git"
BRANCH=""
if [ "${1:-}" = "--branch" ] && [ -n "${2:-}" ]; then BRANCH="$2"; shift 2; fi

APP_DIR="$HOME/lynx-tx"
# Re-run on an installed Tx: stay on the branch it is on (it once moved a
# beta Tx to main, 18 Dec 2026). A fresh install: main, unless --branch.
if [ -z "$BRANCH" ]; then
  BRANCH=$(git -C "$APP_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
  [ -n "$BRANCH" ] && [ "$BRANCH" != "HEAD" ] || BRANCH="main"
fi
SRC_DIR="$HOME/src"
MEDIA_DIR="/srv/lynxdeck/media"
SDR_PORT="${LYNX_SDR_PORT:-enP4p65s0}"     # the ROCK 5T's second RJ45; on the Orange Pi 5 Plus the inner (left) one
ARCH_LIB="/usr/lib/aarch64-linux-gnu"
PLUGIN="$ARCH_LIB/gstreamer-1.0/libgstrockchipmpp.so"

step() { echo; echo "=== $* ==="; }
note() { echo ">>> $*"; }
warn() { echo "!!! $*"; WARNINGS+=("$*"); }
WARNINGS=()

echo "=== Lynx-DATV-Tx installer (branch: $BRANCH) ==="

# --- Sanity ---------------------------------------------------
if [ "$(id -u)" = "0" ]; then
  echo "Run this as your normal user (radxa on a ROCK, the one you made on Armbian), not root: it uses sudo where it must."; exit 1
fi
if [ "$(uname -m)" != "aarch64" ]; then
  echo "This is for the ROCK 5T (aarch64); this machine is $(uname -m)."; exit 1
fi
. /etc/os-release
note "System: $PRETTY_NAME, kernel $(uname -r)"
sudo -v

# --- 1. Packages ----------------------------------------------
step "1/9 Packages"
# Debian's "restart services?" screen (needrestart) cannot be answered when
# the installer comes through a pipe (curl | bash): it hung on an older ROCK,
# 23 Oct 2026. Restart them automatically instead, and no other questions.
if [ -d /etc/needrestart ]; then
  echo "\$nrconf{restart} = 'a';" | sudo tee /etc/needrestart/conf.d/lynx-tx.conf >/dev/null
fi
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  git curl jq ca-certificates \
  python3 python3-fastapi python3-uvicorn python3-pydantic python3-yaml python3-numpy python3-gi \
  python3-pil fonts-dejavu-core \
  ffmpeg v4l-utils avahi-daemon avahi-utils \
  gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-libav gir1.2-gstreamer-1.0 \
  gnuradio gnuradio-dev libiio-utils mosquitto-clients sshpass \
  cmake build-essential pkg-config pybind11-dev python3-pybind11 \
  libspdlog-dev libgmp-dev liborc-0.4-dev \
  network-manager dnsmasq-base chrony

# chrony, not systemd-timesyncd (installing it removes timesyncd). The
# pictures and sound are stamped from the ROCK's own clock, while the
# PlutoSky's GNSS-locked DAC paces the stream and its PCR, so the ROCK's
# clock must agree with GNSS over the long run or the stream's slack slowly
# drains (about 72 ms an hour at 20 ppm). chrony disciplines the clock's
# rate as well as its time, settles quickly after a power cut, and keeps the
# crystal's measured error in its drift file, so the clock stays close even
# while NTP is out of reach.
sudo systemctl enable --now chrony >/dev/null 2>&1 || true

if ! gst-inspect-1.0 mpph265enc >/dev/null 2>&1; then
  echo "The Rockchip hardware encoder (mpph265enc) is missing."
  echo "Lynx-Tx needs Radxa's own Debian image for the ROCK 5T, which includes it."; exit 1
fi

# --- 2. Lynx-Tx ----------------------------------------------
step "2/9 Lynx-Tx"
if [ -d "$APP_DIR/.git" ] && [ "$(git -C "$APP_DIR" remote get-url origin)" != "$REPO_URL" ] &&
   [ "$(git -C "$APP_DIR" remote get-url origin).git" != "$REPO_URL" ]; then
  warn "$APP_DIR comes from $(git -C "$APP_DIR" remote get-url origin), not $REPO_URL: code left as it is."
elif [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch -q origin "$BRANCH"
  git -C "$APP_DIR" checkout -q "$BRANCH"
  git -C "$APP_DIR" pull -q --ff-only origin "$BRANCH"
  note "Updated to $(git -C "$APP_DIR" log -1 --format='%h %s')"
else
  git clone -q -b "$BRANCH" "$REPO_URL" "$APP_DIR"
  note "Installed $(git -C "$APP_DIR" log -1 --format='%h %s')"
fi
mkdir -p "$APP_DIR/config"
if [ ! -f "$APP_DIR/config/lynx_tx.yaml" ]; then
  cp "$APP_DIR/lynx_tx.example.yaml" "$APP_DIR/config/lynx_tx.yaml"
  note "Config created: set your callsign on the page or in config/lynx_tx.yaml"
fi
sudo mkdir -p "$MEDIA_DIR" && sudo chown "$USER": "$MEDIA_DIR"

# --- 3. TSDuck ------------------------------------------------
step "3/9 TSDuck"
if command -v tsp >/dev/null && command -v tstabcomp >/dev/null; then
  note "Already installed: $(tsp --version 2>&1 | head -1)"
else
  # TSDuck stopped building for Debian 12 after 3.39 (newer releases are
  # Debian 13 and Ubuntu only), so take the newest release that still has a
  # debian${VERSION_ID} arm64 package, else the last known one: 3.39-3956.
  url=$(curl -sSL "https://api.github.com/repos/tsduck/tsduck/releases?per_page=30" 2>/dev/null |
        jq -r --arg v "debian${VERSION_ID}_arm64.deb" \
        '[.[]?.assets[]? | select(.name | startswith("tsduck_") and endswith($v)) | .browser_download_url][0] // empty' \
        2>/dev/null || true)
  if [ -z "$url" ]; then
    url="https://github.com/tsduck/tsduck/releases/download/v3.39-3956/tsduck_3.39-3956.debian${VERSION_ID}_arm64.deb"
  fi
  tmp=$(mktemp -d); chmod 755 "$tmp"   # apt reads it as user _apt
  curl -fsSL -o "$tmp/tsduck.deb" "$url" ||
    { echo "Could not download TSDuck from $url"; echo "Install it by hand from github.com/tsduck/tsduck/releases, then re-run."; exit 1; }
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "$tmp/tsduck.deb"; rm -rf "$tmp"
  note "Installed $(basename "$url")"
fi

# --- 4. Video loopback (the media player's way into the encoder) ---
step "4/9 Video loopback /dev/video10"
if ! modinfo v4l2loopback >/dev/null 2>&1; then
  # The kernel's headers, for building it: Radxa names them after the kernel
  # (linux-headers-6.1.84-9-rk2410); Armbian after its branch and family
  # (linux-headers-vendor-rk35xx on the Orange Pi 5 Plus, 18 Dec 2026). Read
  # in a subshell: armbian-release sets its own BRANCH.
  HDRS="linux-headers-$(uname -r)"
  if ! apt-cache show "$HDRS" >/dev/null 2>&1 && [ -f /etc/armbian-release ]; then
    HDRS=$(. /etc/armbian-release; echo "linux-headers-${BRANCH}-${LINUXFAMILY}")
  fi
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "$HDRS" v4l2loopback-dkms ||
    warn "Could not install v4l2loopback ($HDRS): the media player will not work until it is."
fi
# Deliberately without exclusive_caps: with it, ffmpeg's format probe fails
# on a device nothing has written to yet (see lynx_tx.py, LOOPBACK_DEVICE).
echo "v4l2loopback" | sudo tee /etc/modules-load.d/lynx-tx.conf >/dev/null
echo 'options v4l2loopback video_nr=10 max_width=3840 max_height=2160 card_label="Lynx Deck"' |
  sudo tee /etc/modprobe.d/lynx-tx-v4l2loopback.conf >/dev/null
if [ ! -e /dev/video10 ]; then
  sudo modprobe v4l2loopback 2>/dev/null || warn "v4l2loopback did not load; check after a restart."
fi
[ -e /dev/video10 ] && note "/dev/video10 ready"

# Contiguous memory for 4K: Radxa's image reserves 256 MB, shared by HDMI in,
# the decoder, the encoder and RGA. One 4K frame is 16.6 MB; after hours on
# air there was no such gap left, HDMI in failed its allocation and its error
# path corrupted the kernel (ROCK froze, 18 and 19 Oct 2026). 1 GB fixes it.
# /etc/kernel/cmdline is Radxa's master copy; extlinux.conf is what boots.
CMA_REBOOT=0
if [ -f /etc/kernel/cmdline ] && ! grep -q 'cma=' /etc/kernel/cmdline; then
  sudo sed -i '1s/$/ cma=1024M/' /etc/kernel/cmdline; CMA_REBOOT=1
fi
if [ -f /boot/extlinux/extlinux.conf ] && grep -qE '^[[:space:]]*append ' /boot/extlinux/extlinux.conf &&
   grep -E '^[[:space:]]*append ' /boot/extlinux/extlinux.conf | grep -qv 'cma='; then
  sudo cp -n /boot/extlinux/extlinux.conf /boot/extlinux/extlinux.conf.lynx-bak
  sudo sed -i '/^[[:space:]]*append /{/cma=/!s/$/ cma=1024M/}' /boot/extlinux/extlinux.conf
  CMA_REBOOT=1
fi
# Armbian (the Orange Pi 5 Plus, 18 Dec 2026) boots from /boot/armbianEnv.txt,
# not extlinux: kernel arguments go on its extraargs line, and the HDMI
# input is off in the board's device tree until its overlay is listed
# (rk3588-hdmirx.dtbo). Without it there is no HDMI picture and no
# rockchip-hdmiin sound card.
ARMENV=/boot/armbianEnv.txt
arm_extra() {   # arm_extra NAME VALUE: set NAME=VALUE on extraargs, once
  [ -f "$ARMENV" ] || return 0
  grep -qE "^extraargs=(.* )?$1=$2( |\$)" "$ARMENV" && return 0
  [ -f "$ARMENV.lynx-bak" ] || sudo cp "$ARMENV" "$ARMENV.lynx-bak"
  if grep -q '^extraargs=' "$ARMENV"; then
    sudo sed -i -E "/^extraargs=/{s/ ?$1=[^ ]*//g; s/\$/ $1=$2/; s/^extraargs= /extraargs=/}" "$ARMENV"
  else
    echo "extraargs=$1=$2" | sudo tee -a "$ARMENV" >/dev/null
  fi
  CMA_REBOOT=1
}
if [ -f "$ARMENV" ]; then
  arm_extra cma 1024M
  PREFIX=$(sed -n 's/^overlay_prefix=//p' "$ARMENV"); PREFIX=${PREFIX:-rk3588}
  if [ -f "/boot/dtb/rockchip/overlay/$PREFIX-hdmirx.dtbo" ] &&
     ! grep -qE '^overlays=(.* )?hdmirx( |$)' "$ARMENV"; then
    [ -f "$ARMENV.lynx-bak" ] || sudo cp "$ARMENV" "$ARMENV.lynx-bak"
    if grep -q '^overlays=' "$ARMENV"; then
      sudo sed -i -E '/^overlays=/{s/$/ hdmirx/; s/^overlays= /overlays=/}' "$ARMENV"
    else
      echo "overlays=hdmirx" | sudo tee -a "$ARMENV" >/dev/null
    fi
    CMA_REBOOT=1; note "HDMI input switched on (Armbian overlay hdmirx): after a restart"
  elif ! grep -qE '^overlays=(.* )?hdmirx( |$)' "$ARMENV"; then
    warn "No HDMI-input overlay found in /boot/dtb/rockchip/overlay: the HDMI input may be off."
  fi
fi
# Memory above 4 GB: RGA (the 2D engine used for scaling and the carousel)
# cannot reach it ("RGA_MMU unsupported memory larger than 4G"), and its
# failure path corrupts the kernel: segfaults, an Oops, then a frozen ROCK
# (12 GB dev ROCK, 30 Nov and 1 Dec 2026). On the RK3588 the RAM below 4 GB
# stops at 0xefffffff (registers fill the rest), so mem=4G still put 258 MB
# above the line. mem=3584M keeps every byte below it; Lynx-Tx uses well
# under 1 GB. Applies to any board with RAM above 4 GB, and replaces an
# earlier mem= setting.
MEM_LIMIT=3584M
if sudo grep -qE '^ *1[0-9a-f]{8}-[0-9a-f]+ : System RAM' /proc/iomem ||
   grep -qsE '(^| )mem=4G( |$)' /etc/kernel/cmdline; then
  if [ -f /etc/kernel/cmdline ] && ! grep -qE "(^| )mem=$MEM_LIMIT( |\$)" /etc/kernel/cmdline; then
    sudo sed -i -E "1{s/(^| )mem=[^ ]*//g; s/\$/ mem=$MEM_LIMIT/}" /etc/kernel/cmdline; CMA_REBOOT=1
  fi
  if [ -f /boot/extlinux/extlinux.conf ] &&
     grep -E '^[[:space:]]*append ' /boot/extlinux/extlinux.conf | grep -qvE "(^| )mem=$MEM_LIMIT( |\$)"; then
    sudo cp -n /boot/extlinux/extlinux.conf /boot/extlinux/extlinux.conf.lynx-bak
    sudo sed -i -E "/^[[:space:]]*append /{s/ mem=[^ ]*//g; s/\$/ mem=$MEM_LIMIT/}" /boot/extlinux/extlinux.conf
    CMA_REBOOT=1
  fi
  arm_extra mem "$MEM_LIMIT"
  if grep -qE "(^| )mem=$MEM_LIMIT( |\$)" /proc/cmdline; then
    :
  elif grep -qsE "(^| |=)mem=$MEM_LIMIT( |\$)" /boot/extlinux/extlinux.conf "$ARMENV"; then
    CMA_REBOOT=1; note "Memory limited to $MEM_LIMIT, all below 4 GB, for the 2D engine (RGA): takes effect after a restart"
  else
    warn "Could not set mem=$MEM_LIMIT: with RAM above 4 GB the 2D engine (RGA) can crash the ROCK."
  fi
fi
# HDMI in gets a fixed block of its own (no-map, below 4 GB), never lent to
# the page cache: tools/lynx-hdmirx-mem.dts. Radxa's u-boot-update lists
# every .dtbo in /boot/dtbo as an fdtoverlay.
# DISABLED 19 Oct 2026: on the dev ROCK this was followed within minutes by
# memory corruption (segfaults everywhere, panic on restart). Not to return
# until proven on a spare ROCK. Set LYNX_HDMIRX_OVERLAY=1 only for that test.
if [ "${LYNX_HDMIRX_OVERLAY:-0}" = 1 ] && [ -d /boot/dtbo ] && [ ! -f /boot/dtbo/lynx-hdmirx-mem.dtbo ]; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y device-tree-compiler >/dev/null 2>&1 || true
  if sudo dtc -@ -q -I dts -O dtb -o /boot/dtbo/lynx-hdmirx-mem.dtbo "$APP_DIR/tools/lynx-hdmirx-mem.dts" &&
     command -v u-boot-update >/dev/null && sudo u-boot-update >/dev/null; then
    CMA_REBOOT=1; note "HDMI in: fixed 256 MB block, after a restart"
  else
    warn "Could not add the HDMI-in memory overlay: 4K HDMI in may fail after hours on air."
  fi
fi
# No swap: a live 4K chain must never be paged out, and 400 MB of real use
# in 8 GB never needs it. Radxa's image swaps to compressed RAM (zramswap).
if systemctl is-enabled zramswap.service >/dev/null 2>&1; then
  sudo systemctl disable --now zramswap.service >/dev/null 2>&1 && note "Swap off (zramswap)"
fi
if grep -q 'cma=' /proc/cmdline; then
  :
elif grep -qs 'cma=' /boot/extlinux/extlinux.conf "$ARMENV"; then
  # Set, by this run or an earlier one, but not active until a restart.
  CMA_REBOOT=1; note "Contiguous memory set to 1 GB: takes effect after a restart"
else
  warn "Could not set cma=1024M on the kernel command line: 4K HDMI in may fail after hours on air."
fi

# --- 5. gr-atsc3 (ATSC 3.0) ----------------------------------
step "5/9 gr-atsc3, Ron Economos W6RZ (ATSC 3.0 modulator)"
# Older gr-atsc3 installed itself as gnuradio.atsc3, current builds as plain
# atsc3 (its blocks then say "import atsc3"): either is fine.
atsc3_ok() { python3 -c "import atsc3" 2>/dev/null || python3 -c "from gnuradio import atsc3" 2>/dev/null; }
if atsc3_ok; then
  note "Already installed"
else
  mkdir -p "$SRC_DIR"
  [ -d "$SRC_DIR/gr-atsc3/.git" ] || git clone https://github.com/drmpeg/gr-atsc3 "$SRC_DIR/gr-atsc3"
  if (cd "$SRC_DIR/gr-atsc3" && mkdir -p build && cd build &&
      cmake .. && make -j"$(nproc)" && sudo make install && sudo ldconfig) &&
     atsc3_ok; then
    note "Built and installed"
  else
    warn "gr-atsc3 did not build or import: ATSC 3.0 mode will not start until it does."
  fi
fi

# --- 6. Patched HEVC encoder (live QP floor for hybrid rate control) ---
step "6/9 Rockchip HEVC encoder, patched for live rate control"
if grep -q "rc:fqp_min_p" "$PLUGIN" 2>/dev/null; then
  note "Patched encoder already installed"
else
  if SRC_DIR="$SRC_DIR" APP_DIR="$APP_DIR" ARCH_LIB="$ARCH_LIB" PLUGIN="$PLUGIN" \
     bash -euo pipefail <<'BUILD'
    # plugins-base dev would drag in an older Mesa than Radxa's, so only
    # its headers are unpacked privately; nothing in the system changes.
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y meson ninja-build libgstreamer1.0-dev librockchip-mpp-dev librga-dev liborc-0.4-dev
    GSTDEV="$SRC_DIR/gstdev"; rm -rf "$GSTDEV"; mkdir -p "$GSTDEV"; cd "$GSTDEV"
    apt-get download libgstreamer-plugins-base1.0-dev
    dpkg -x libgstreamer-plugins-base1.0-dev_*.deb .
    PC="$GSTDEV/usr/lib/aarch64-linux-gnu/pkgconfig"
    sed -i "s|^prefix=.*|prefix=$GSTDEV/usr|" "$PC"/*.pc
    for l in "$GSTDEV"/usr/lib/aarch64-linux-gnu/*.so; do
      [ -e "$l" ] || ln -sf "$ARCH_LIB/$(readlink "$l")" "$l"
    done
    rm -rf "$SRC_DIR/gst-rockchip-src"
    git clone -q --depth 1 https://github.com/radxa-pkg/gstreamer-rockchip.git "$SRC_DIR/gst-rockchip-src"
    cd "$SRC_DIR/gst-rockchip-src"
    git apply "$APP_DIR/patches/gst-rockchip-live-qp-floor.patch"
    PKG_CONFIG_PATH="$PC" meson setup build
    ninja -C build
    built=$(find build -name libgstrockchipmpp.so | head -1)
    [ -n "$built" ]
    # Keep Radxa's plugin as .stock, so a package upgrade cannot quietly
    # replace ours and it can always be put back.
    sudo dpkg-divert --local --rename --divert "$PLUGIN.stock" --add "$PLUGIN"
    sudo cp "$built" "$PLUGIN"
    rm -rf "$HOME/.cache/gstreamer-1.0"
BUILD
  then
    note "Patched encoder installed (Radxa's original kept as $PLUGIN.stock)"
  else
    warn "Patched encoder did not build: Lynx-Tx will run with plain CBR rate control."
  fi
fi

# --- 7. Restart and Shut down buttons --------------------------
step "7/9 Restart, Shut down, Update and Network"
# The Network card's helper: root's own copy, so the sudoers rule cannot be
# widened by editing the repository.
sudo install -o root -g root -m 755 "$APP_DIR/tools/lynx-net.sh" /usr/local/sbin/lynx-net
# The Update button's kernel helper: Radxa's kernel packages only, never U-Boot.
sudo install -o root -g root -m 755 "$APP_DIR/tools/lynx-kernel.sh" /usr/local/sbin/lynx-kernel
# The HDMI input's sound channels, read from the receiver (debugfs, root only).
sudo install -o root -g root -m 755 "$APP_DIR/tools/lynx-hdmirx-audio.sh" /usr/local/sbin/lynx-hdmirx-audio
echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff, /usr/bin/systemctl restart lynx-tx, /usr/local/sbin/lynx-net, /usr/local/sbin/lynx-kernel upgrade, /usr/local/sbin/lynx-hdmirx-audio" |
  sudo tee /etc/sudoers.d/lynx-tx >/dev/null
sudo chmod 440 /etc/sudoers.d/lynx-tx
sudo visudo -c -f /etc/sudoers.d/lynx-tx >/dev/null && note "sudoers rule in place"

# Radxa's kernel 6.1.84-9 or later: their fix for 5.1 sound over the HDMI
# input. An older rk2410 kernel is upgraded here (kernel packages only,
# never U-Boot), and the restart below runs it (18 Dec 2026).
sudo /usr/local/sbin/lynx-kernel bootmenu      # never waits for a person
KREL=$(uname -r)
if [[ "$KREL" =~ ^6\.1\.84-([0-9]+)-rk2410 ]] && [ "${BASH_REMATCH[1]}" -lt 9 ]; then
  note "Kernel $KREL: installing Radxa's newer kernel (5.1 sound over HDMI), a few minutes"
  if sudo /usr/local/sbin/lynx-kernel upgrade; then
    CMA_REBOOT=1; note "New kernel installed: it runs after the restart"
  else
    warn "Kernel upgrade failed: 5.1 over HDMI needs 6.1.84-9 or later (stereo works meanwhile)"
  fi
fi
# Armbian's vendor kernel (the Orange Pi 5 Plus): HDMI-in sound needs a
# build from 20 Dec 2026 or later. Until Armbian's stable repository has one,
# the kernel packages alone come from its rolling repository, pinned (nothing
# else), whatever kernel is running: without the pin, apt takes stable's
# 26.11.6 as newer and puts the unfixed kernel back. Once stable catches up
# the pin goes by itself (tools/lynx-kernel.sh, 26 Dec 2026).
if [ -f /etc/armbian-release ] && [[ "$KREL" =~ ^6\.1\.[0-9]+-vendor-rk35xx$ ]]; then
  note "Armbian kernel: checking for the HDMI sound fixes (a few minutes if a new kernel is needed)"
  if KOUT=$(sudo /usr/local/sbin/lynx-kernel upgrade); then
    KVER=$(dpkg-query -W -f='${Version}' linux-image-vendor-rk35xx 2>/dev/null || echo "?")
    if [ -f /etc/apt/preferences.d/lynx-armbian-kernel ]; then
      note "Kernel packages $KVER from Armbian's rolling repository (pinned until stable has the fixes)"
    else
      note "Kernel packages $KVER from Armbian's stable repository"
    fi
    if [[ "$KOUT" == *LYNX-KERNEL-CHANGED* ]]; then
      CMA_REBOOT=1; note "Kernel packages changed: the new kernel runs after the restart"
    fi
  else
    warn "Kernel update failed: HDMI-in sound may be silent until Armbian's kernel is built from 20 Dec 2026 or later"
  fi
fi

# --- 8. Direct link to the SDR ---------------------------------
step "8/9 Direct link to the SDR ($SDR_PORT)"
# The ROCK's SSH key: Lynx-Tx puts it on a PlutoSky by itself the first time
# it sees one (tezuka_prep.py), then never needs a password again.
[ -f "$HOME/.ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -f "$HOME/.ssh/id_ed25519"
# The SDR's address. NetworkManager's shared mode runs dnsmasq with its own
# range (.10 to .254), and a dhcp-range line of ours only adds a second one:
# the Sky got .236 on one clean install and .10 on the next (20 Oct 2026),
# even with ipv4.shared-dhcp-range set. A reservation that matches any
# board (MAC wildcard) gives the first SDR .2 whatever NetworkManager's
# range; a replacement board gets an address from the range until the old
# lease lapses, and Lynx-Tx finds it either way.
sdr_dhcp() {
  sudo mkdir -p /etc/NetworkManager/dnsmasq-shared.d
  printf 'dhcp-host=*:*:*:*:*:*,192.168.254.2\n' |
    sudo tee /etc/NetworkManager/dnsmasq-shared.d/lynx-sdr.conf >/dev/null
}
# Tidy up after an older installer, which on a second run could add the
# connection again: keep the first lynx-sdr, delete any others.
dupes=$(nmcli -g NAME,UUID con show 2>/dev/null | awk -F: '$1=="lynx-sdr"{print $2}' | tail -n +2)
for u in $dupes; do
  if sudo nmcli con delete uuid "$u" >/dev/null; then note "Removed a duplicate lynx-sdr connection"; fi
done
# Radxa's image gives every port NetworkManager's automatic DHCP connection
# ("Wired connection 2" on this one), which would fight lynx-sdr for the port.
# Those are removed; a connection someone set up by hand is left alone.
# (Read into a variable first: with pipefail, "loop | grep -q" fails.)
have_ours=0; theirs=""
while IFS=: read -r name uuid; do
  [ -n "$uuid" ] || continue
  if [ "$(nmcli -g connection.interface-name con show "$uuid" 2>/dev/null)" != "$SDR_PORT" ]; then continue; fi
  if [ "$name" = "lynx-sdr" ]; then have_ours=1
  elif [ "$(nmcli -g ipv4.method con show "$uuid" 2>/dev/null)" = "auto" ]; then
    if sudo nmcli con delete uuid "$uuid" >/dev/null; then note "Removed '$name', the automatic DHCP connection on $SDR_PORT"; fi
  else theirs="$name"
  fi
done < <(nmcli -g NAME,UUID con show 2>/dev/null)
if ! ip link show "$SDR_PORT" >/dev/null 2>&1; then
  warn "No port called $SDR_PORT: set up the direct link by hand (Installation Guide, Section 5.2), or re-run with LYNX_SDR_PORT=<name>."
elif [ "$have_ours" = 1 ]; then
  sdr_dhcp
  sudo nmcli con up lynx-sdr >/dev/null 2>&1 || true
  note "lynx-sdr already set up: this board 192.168.254.1, SDR gets 192.168.254.2"
elif [ -n "$theirs" ]; then
  warn "$SDR_PORT has your own connection '$theirs': left as it is. Lynx-Tx expects the SDR on its own link (Installation Guide, Section 5.2)."
else
  # The ROCK is 192.168.254.1 and hands the SDR 192.168.254.2 by DHCP, so
  # the SDR needs no setting up.
  sudo nmcli con add type ethernet ifname "$SDR_PORT" con-name lynx-sdr \
    ipv4.method shared ipv4.addresses 192.168.254.1/24 ipv6.method disabled >/dev/null
  sdr_dhcp
  sudo nmcli con up lynx-sdr >/dev/null 2>&1 || true
  note "lynx-sdr: ROCK 192.168.254.1, SDR gets 192.168.254.2"
fi

# --- Fan: hold the SoC at a steady 40 C --------------------------------
# The same fan control as the Lynx Receiver (tools/lynx_fan.py): on at 35 C
# at its slowest reliable speed, faster as needed to hold 40 C, off below
# 30 C. Radxa's image otherwise leaves the fan at full speed even when cool.
# The kernel's 60 C fan step and 85 C CPU throttling stay as the safety net.
# Settings: /etc/default/lynx-fan.
step "Fan control (steady 40 C)"
sudo install -m 755 "$APP_DIR/tools/lynx_fan.py" /usr/local/sbin/lynx-fan
[ -f /etc/default/lynx-fan ] || sudo tee /etc/default/lynx-fan >/dev/null <<'FAN'
# Lynx fan control - see tools/lynx_fan.py
LYNX_FAN_SET_C=40
LYNX_FAN_ON_C=35
LYNX_FAN_OFF_C=30
LYNX_FAN_MIN_PWM=128
FAN
sudo tee /etc/systemd/system/lynx-fan.service >/dev/null <<'FAN'
[Unit]
Description=Lynx fan control (hold the SoC at a steady temperature)
After=systemd-modules-load.service

[Service]
EnvironmentFile=-/etc/default/lynx-fan
ExecStart=/usr/bin/python3 /usr/local/sbin/lynx-fan
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
FAN
sudo systemctl daemon-reload
sudo systemctl enable lynx-fan.service >/dev/null 2>&1
if sudo systemctl restart lynx-fan.service && sleep 3 && systemctl is-active --quiet lynx-fan.service; then
  note "Fan: holding 40 C ($(journalctl -u lynx-fan -n 1 -o cat 2>/dev/null | sed 's/^lynx-fan: //'))"
else
  warn "Fan control did not start: journalctl -u lynx-fan -n 20"
fi

# --- Monitoring: SNMP for Home Assistant and the like ----------------
# mibs/LYNX-MIB.txt, served by snmpd through tools/lynx-snmp-agent.py from
# Lynx-Tx's /api/health. Read-only, community "lynx". Nothing on the
# transmit path depends on it.
step "Monitoring (SNMP)"
if sudo DEBIAN_FRONTEND=noninteractive apt-get install -y snmpd >/dev/null 2>&1; then
  sudo install -D -m 755 "$APP_DIR/tools/lynx-snmp-agent.py" /usr/local/lib/lynx-tx/lynx-snmp-agent.py
  sudo install -D -m 644 "$APP_DIR/mibs/LYNX-MIB.txt" /usr/share/snmp/mibs/LYNX-MIB.txt
  # Debian's snmpd answers only the ROCK itself: open it to the network.
  sudo sed -i 's/^agentaddress .*/agentaddress udp:161,udp6:[::1]:161/' /etc/snmp/snmpd.conf
  sudo mkdir -p /etc/snmp/snmpd.conf.d
  sudo tee /etc/snmp/snmpd.conf.d/lynx.conf >/dev/null <<'SNMP'
view   lynxview  included  .1.3.6.1.2.1.1
view   lynxview  included  .1.3.6.1.4.1.8072.9999.1
rocommunity lynx default -V lynxview
pass_persist .1.3.6.1.4.1.8072.9999.1.1 /usr/bin/python3 /usr/local/lib/lynx-tx/lynx-snmp-agent.py
SNMP
  sudo systemctl enable snmpd >/dev/null 2>&1
  sudo systemctl restart snmpd && note "SNMP: community 'lynx', MIB in mibs/LYNX-MIB.txt (docs/lynx_tx_monitoring_guide.docx)"
else
  warn "Could not install snmpd: no SNMP monitoring."
fi

# --- UDP buffers -----------------------------------------------
# SRT feeds and the local UDP hops ask for socket buffers of several MB;
# Linux quietly caps them at net.core.rmem_max (about 200 kB as shipped),
# so a busy encoder lost packets (GB3OO and GB3JT, 7 Dec 2026: 16,000 to
# 18,000 UdpRcvbufErrors each). Takes effect for sockets opened afterwards.
sudo tee /etc/sysctl.d/90-lynx.conf >/dev/null <<'SYSCTL'
# Lynx-Tx: room for large UDP socket buffers (SRT, TSDuck, ffmpeg)
net.core.rmem_max = 16777216
net.core.rmem_default = 4194304
net.core.wmem_max = 16777216
SYSCTL
sudo sysctl -q -p /etc/sysctl.d/90-lynx.conf && note "UDP buffers: up to 16 MB"

# --- System log ------------------------------------------------
# A clip the hardware decoder disliked logged an error a second, and the
# journal reached 1.9 GB (GB3OO, 11 Dec 2026). Capped, so no flood can
# fill the disk; restarting journald leaves Lynx-Tx running and logging.
if [ ! -f /etc/systemd/journald.conf.d/lynx-tx.conf ]; then
  sudo mkdir -p /etc/systemd/journald.conf.d
  printf '[Journal]\nSystemMaxUse=500M\n' | sudo tee /etc/systemd/journald.conf.d/lynx-tx.conf >/dev/null
  sudo systemctl restart systemd-journald
fi
note "System log: at most 500 MB"

# --- 9. Service ------------------------------------------------
step "9/9 Service: start at boot"
sudo tee /etc/systemd/system/lynx-tx.service >/dev/null <<EOF
[Unit]
Description=Lynx-DATV-Tx
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/python3 $APP_DIR/lynx_tx.py
Restart=on-failure
# Stop Lynx-Tx first (it mutes the SDR while IQ is still flowing), and only
# then the pipeline: never leave the SDR radiating a stale DAC buffer.
KillMode=mixed
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable lynx-tx >/dev/null 2>&1
sudo systemctl restart lynx-tx
sleep 3
systemctl is-active --quiet lynx-tx && note "lynx-tx running" || warn "lynx-tx did not start: journalctl -u lynx-tx -n 50"

# --- Done -------------------------------------------------------
IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
echo
echo "=== Done ==="
echo "Open http://${IP:-<rock address>}:8080"
echo "Connect the SDR to the board's second Ethernet port ($SDR_PORT; far right on a ROCK 5T) and power it: it appears on the Transmit card."
if [ ${#WARNINGS[@]} -gt 0 ]; then
  echo; echo "Finished with warnings:"; for w in "${WARNINGS[@]}"; do echo "  - $w"; done
fi
if [ "$CMA_REBOOT" = 1 ]; then
  echo
  echo "************************************************************"
  echo "  RESTART NEEDED: the memory settings (or a new kernel) only"
  echo "  take effect after a restart. Transmitting before it can"
  echo "  freeze the ROCK."
  echo "************************************************************"
  # stdin is this script when run through curl | bash, so ask on the terminal.
  ans=""
  if [ -r /dev/tty ] && read -r -t 120 -p "Restart now? [Y/n] " ans </dev/tty; then :; else ans=""; echo; fi
  case "$ans" in
    [nN]*) echo "Then restart before transmitting: sudo reboot" ;;
    *) echo "Restarting. Give it a minute, then open http://${IP:-<rock address>}:8080"; sudo systemctl reboot ;;
  esac
fi
