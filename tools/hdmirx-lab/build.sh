#!/bin/bash
# Build the lab driver on the ROCK against its own kernel headers.
set -e
cd "$(dirname "$0")/src"
K=/lib/modules/$(uname -r)/build
for h in linux/rk_hdmirx_config.h linux/rk_hdmirx_class.h linux/rockchip/rockchip_sip.h \
         media/v4l2-controls_rockchip.h soc/rockchip/rockchip-system-status.h; do
    [ -f "$K/include/$h" ] || [ -f "$K/include/uapi/$h" ] || echo "MISSING header: $h"
done
make -j4 2>&1 | grep -vE "^make\[|^  (CC|LD|MODPOST)" || true
ls -l rk_hdmirx_lab.ko
