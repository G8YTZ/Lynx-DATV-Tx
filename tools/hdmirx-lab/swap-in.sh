#!/bin/bash
# Put the lab driver in place of the built-in one, until the next reboot.
# A reboot always brings back Radxa's own driver: nothing is installed.
set -e
DEV=fdee0000.hdmirx-controller
KO="$(dirname "$0")/src/rk_hdmirx_lab.ko"
sudo systemctl stop lynx-tx || true
if [ -e /sys/bus/platform/drivers/rk_hdmirx/$DEV ]; then
    echo "unbinding the built-in driver"
    echo $DEV | sudo tee /sys/bus/platform/drivers/rk_hdmirx/unbind >/dev/null
fi
lsmod | grep -q rk_hdmirx_lab && sudo rmmod rk_hdmirx_lab
sudo insmod "$KO" "$@"
sleep 3
ls -l /sys/bus/platform/drivers/rk_hdmirx_lab/ | grep -q $DEV && echo "lab driver bound" || echo "lab driver NOT bound: see dmesg"
ls /dev/video* ; arecord -l | grep -i hdmi || echo "no HDMI-in sound card yet"
sudo dmesg | tail -8
