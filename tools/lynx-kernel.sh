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

case "${1:-}" in
  upgrade) ;;
  bootmenu) bootmenu; exit 0 ;;
  *) echo "usage: lynx-kernel upgrade|bootmenu" >&2; exit 2 ;;
esac
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
logger -t lynx-kernel "upgrading the kernel packages (running $(uname -r))"
apt-get update -qq
apt-get install -y -qq --only-upgrade -o Dpkg::Options::=--force-confold \
    linux-image-rock-5t linux-headers-rock-5t
logger -t lynx-kernel "kernel packages now: $(dpkg-query -W -f='${Version}' linux-image-rock-5t)"
bootmenu
