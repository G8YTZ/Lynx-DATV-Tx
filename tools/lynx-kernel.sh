#!/bin/bash
# lynx-kernel: bring the ROCK's kernel up to Radxa's current release, for
# Lynx-Tx's Update button. Installed as /usr/local/sbin/lynx-kernel (root's
# copy, so the sudoers rule that lets Lynx-Tx run it cannot be widened by
# editing the repository). It upgrades the kernel and its headers ONLY:
# never U-Boot (a bootloader that fails to start is a visit to the site).
#
#   lynx-kernel upgrade     the kernel packages, then the boot menu checked
#   lynx-kernel bootmenu    only the boot menu checked (the installer)
#
# Why: Radxa's 6.1.84-9-rk2410 carries their fix for 5.1 over the HDMI
# input (cd3a74e, "fix 5.1-channel audio capture"); with older kernels a
# source sending 5.1 starves the receiver's sound and breaks its picture
# (G8YTZ, 17 Dec 2026). The new kernel runs from the next restart.
set -euo pipefail

# The boot menu must never wait for a person: a repeater at a site has no
# one to press a key (G8YTZ, 18 Dec 2026: the menu waited for a choice after
# a kernel upgrade by hand). U-Boot's extlinux menu boots its default after
# "timeout" tenths of a second, but waits for ever when the timeout is 0 or
# missing, or when the default names no entry. Make sure of both. (The
# menu itself stays: at the console a key press still lets you choose.)
bootmenu() {
  local conf=/boot/extlinux/extlinux.conf def first t
  [ -f "$conf" ] || return 0
  first=$(awk '/^label /{print $2; exit}' "$conf")
  [ -n "$first" ] || { logger -t lynx-kernel "boot menu: no entries in $conf, left alone"; return 0; }
  cp -n "$conf" "$conf.lynx-bak" 2>/dev/null || true
  def=$(awk '/^default /{print $2; exit}' "$conf")
  if [ -z "$def" ] || ! grep -qE "^label ${def}([[:space:]]|$)" "$conf"; then
    if grep -q '^default ' "$conf"; then sed -i "s/^default .*/default $first/" "$conf"
    else sed -i "1i default $first" "$conf"; fi
    logger -t lynx-kernel "boot menu: default '${def:-none}' had no entry: now $first"
  fi
  t=$(awk '/^timeout /{print $2; exit}' "$conf")
  if [ -z "$t" ] || [ "$t" = 0 ]; then
    if grep -q '^timeout ' "$conf"; then sed -i 's/^timeout .*/timeout 30/' "$conf"
    else sed -i '1a timeout 30' "$conf"; fi
    logger -t lynx-kernel "boot menu: timeout '${t:-none}' would wait for ever: now 3 s"
  fi
  return 0
}

# --- Armbian (the Orange Pi 5 Plus) ------------------------------------
# Its vendor kernel gained the two HDMI-input sound fixes in Armbian's
# rk-6.1-rkr7.2 on 11 and 19 Dec 2026 (capture kept on the receiver's
# codec; Radxa's cd3a74e for 5.1, our PR #653). Every build from 20 Dec
# 2026 has them. Their stable repository's newest (26.11.6, built 26 Nov)
# has neither, so until a newer stable kernel appears the kernel packages,
# and ONLY those, come from Armbian's rolling repository (beta.armbian.com):
# a pin keeps everything else on stable. Once stable has a newer kernel
# than 26.11.6 (built after the fixes, as every Armbian kernel build takes
# the branch as it stands), the pin and the extra source go by themselves
# and the board is back on stable kernels (G8YTZ, 26 Dec 2026).
# The pin is kept whatever kernel is running until stable is fixed: without
# it a plain "apt upgrade" takes 26.11.6 as newer than trunk.N and puts the
# unfixed kernel back (seen on the bench Orange Pi, 26 Dec 2026: its headers
# went from trunk.181 to 26.11.6 when the stable source came back). Safe to
# run every time: nothing changes when the packages are already right.
ARMBIAN_LAST_UNFIXED=26.11.6
ARM_SRC=/etc/apt/sources.list.d/lynx-armbian-kernel.sources
ARM_PIN=/etc/apt/preferences.d/lynx-armbian-kernel
ARM_PENDING=/var/lib/lynx-kernel/pending

armbian_vendor() {
  [ -f /etc/armbian-release ] || return 1
  ( . /etc/armbian-release; [ "${BRANCH:-}" = vendor ] && [ "${LINUXFAMILY:-}" = rk35xx ] )
}

# The running kernel was built on or after 20 Dec 2026 (uname -v carries the date).
armbian_fixed() {
  local d
  [[ "$(uname -r)" =~ ^6\.1\.[0-9]+-vendor-rk35xx$ ]] || return 1
  d=$(uname -v | grep -oE '[A-Z][a-z]{2} +[0-9]{1,2} [0-9:]+ ([A-Z]{2,5} )?[0-9]{4}' | head -1 |
      awk '{print $1, $2, $NF}')
  [ -n "$d" ] || return 1
  [ "$(date -d "$d" +%Y%m%d 2>/dev/null || echo 0)" -ge 20261220 ]
}

# The packages to move: image and device tree always, headers if installed (DKMS needs them).
armbian_pkgs() {
  local p out="linux-image-vendor-rk35xx linux-dtb-vendor-rk35xx"
  p=linux-headers-vendor-rk35xx
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'ok installed' && out="$out $p"
  echo "$out"
}

stable_candidate() {      # the newest version offered by a repository other than the rolling one
  apt-cache madison linux-image-vendor-rk35xx 2>/dev/null |
    awk -F'|' '$3 ~ /https?:/ && $3 !~ /beta\.armbian\.com/ {gsub(/ /,"",$2); print $2}' |
    sort -V | tail -1
}

armbian_tidy() {          # stable has caught up: back to stable kernels
  local c
  [ -f "$ARM_PIN" ] || [ -f "$ARM_SRC" ] || return 0
  c=$(stable_candidate)
  if [ -n "$c" ] && dpkg --compare-versions "$c" gt "$ARMBIAN_LAST_UNFIXED"; then
    rm -f "$ARM_PIN" "$ARM_SRC"
    logger -t lynx-kernel "Armbian stable now has kernel $c (fixed): rolling kernel pin removed"
    return 1              # tell the caller to update and install from stable
  fi
  return 0
}

armbian_upgrade() {
  local main sig suites comps c pkgs before
  before=$(dpkg-query -W -f='${Version}' linux-image-vendor-rk35xx 2>/dev/null || true)
  export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
  apt-get update -qq
  pkgs=$(armbian_pkgs)
  armbian_tidy || apt-get update -qq
  c=$(stable_candidate)
  if [ -n "$c" ] && dpkg --compare-versions "$c" gt "$ARMBIAN_LAST_UNFIXED"; then
    logger -t lynx-kernel "Armbian: installing stable kernel $c"
    # shellcheck disable=SC2086
    apt-get install -y -qq -o Dpkg::Options::=--force-confold $pkgs
  else
    main=/etc/apt/sources.list.d/armbian.sources
    if grep -qs 'beta\.armbian\.com' "$main"; then
      logger -t lynx-kernel "Armbian: armbian.sources already points at the rolling repository: no pin added"
    else
      sig=$(sed -n 's/^Signed-By:[[:space:]]*//p' "$main" 2>/dev/null | head -1)
      suites=$(sed -n 's/^Suites:[[:space:]]*//p' "$main" 2>/dev/null | head -1)
      comps=$(sed -n 's/^Components:[[:space:]]*//p' "$main" 2>/dev/null | head -1)
      suites=${suites:-$(. /etc/os-release; echo "$VERSION_CODENAME")}
      { echo "Types: deb"; echo "URIs: http://beta.armbian.com"; echo "Suites: $suites"
        echo "Components: ${comps:-main}"; [ -n "$sig" ] && echo "Signed-By: $sig"; } > "$ARM_SRC"
      # Specific record first: these three from the rolling repository
      # (1001 allows the step "down" from 26.11.6 to a trunk version),
      # nothing else from it ever.
      { echo "Package: linux-image-vendor-rk35xx linux-dtb-vendor-rk35xx linux-headers-vendor-rk35xx"
        echo "Pin: origin beta.armbian.com"; echo "Pin-Priority: 1001"; echo
        echo "Package: *"; echo "Pin: origin beta.armbian.com"; echo "Pin-Priority: -1"; } > "$ARM_PIN"
      logger -t lynx-kernel "Armbian: kernel packages pinned to the rolling repository until stable is fixed"
      apt-get update -qq
    fi
    # shellcheck disable=SC2086
    apt-get install -y -qq --allow-downgrades -o Dpkg::Options::=--force-confold $pkgs
  fi
  c=$(dpkg-query -W -f='${Version}' linux-image-vendor-rk35xx 2>/dev/null || true)
  logger -t lynx-kernel "Armbian kernel packages now: $c (were ${before:-none})"
  if [ "$c" != "$before" ]; then
    mkdir -p "$(dirname "$ARM_PENDING")"; date +%s > "$ARM_PENDING"
    echo "LYNX-KERNEL-CHANGED"   # the installer: a restart is needed
  fi
}

case "${1:-}" in
  upgrade) ;;
  bootmenu) bootmenu; exit 0 ;;
  tidy)                   # the installer, each run: drop the pin once stable is fixed
    if armbian_vendor && ! armbian_tidy; then
      apt-get update -qq
      armbian_fixed || armbian_upgrade
    fi
    exit 0 ;;
  *) echo "usage: lynx-kernel upgrade|bootmenu|tidy" >&2; exit 2 ;;
esac
if armbian_vendor; then
  logger -t lynx-kernel "upgrading the Armbian kernel packages (running $(uname -r), $(uname -v))"
  armbian_upgrade
  exit 0
fi
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
logger -t lynx-kernel "upgrading the kernel packages (running $(uname -r))"
apt-get update -qq
apt-get install -y -qq --only-upgrade -o Dpkg::Options::=--force-confold \
    linux-image-rock-5t linux-headers-rock-5t
logger -t lynx-kernel "kernel packages now: $(dpkg-query -W -f='${Version}' linux-image-rock-5t)"
bootmenu
