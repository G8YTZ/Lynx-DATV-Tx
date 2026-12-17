#!/bin/bash
# lynx-kernel: bring the ROCK's kernel up to Radxa's current release, for
# Lynx-Tx's Update button. Installed as /usr/local/sbin/lynx-kernel (root's
# copy, so the sudoers rule that lets Lynx-Tx run it cannot be widened by
# editing the repository). It upgrades the kernel and its headers ONLY:
# never U-Boot (a bootloader that fails to start is a visit to the site).
#
#   lynx-kernel upgrade
#
# Why: Radxa's 6.1.84-9-rk2410 carries their fix for 5.1 over the HDMI
# input (cd3a74e, "fix 5.1-channel audio capture"); with older kernels a
# source sending 5.1 starves the receiver's sound and breaks its picture
# (G8YTZ, 17 Dec 2026). The new kernel runs from the next restart.
set -euo pipefail
[ "${1:-}" = "upgrade" ] || { echo "usage: lynx-kernel upgrade" >&2; exit 2; }
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
logger -t lynx-kernel "upgrading the kernel packages (running $(uname -r))"
apt-get update -qq
apt-get install -y -qq --only-upgrade -o Dpkg::Options::=--force-confold \
    linux-image-rock-5t linux-headers-rock-5t
logger -t lynx-kernel "kernel packages now: $(dpkg-query -W -f='${Version}' linux-image-rock-5t)"
