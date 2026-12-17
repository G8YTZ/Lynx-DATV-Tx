#!/bin/bash
# lynx-hdmirx-audio: how many sound channels the HDMI input's stream
# carries, from the receiver hardware itself (not by listening to it).
# Installed as /usr/local/sbin/lynx-hdmirx-audio (root's copy, so the
# sudoers rule that lets Lynx-Tx run it cannot be widened by editing the
# repository): the receiver's registers are in debugfs, root only.
#
#   lynx-hdmirx-audio        prints 0 (no sound), 2, 4, 6 or 8
#
# AUDIO_PROC_STATUS1 (0x490), bits 17-20: which of the four audio
# sub-packets are present. HDMI sends 2-channel sound in one sub-packet,
# 5.1 in three, 7.1 in four: set by the structure of the stream, as the
# source's audio infoframe declares it, so a 5.1 programme in silence
# still reads 6 (G8YTZ, 17 Dec 2026).
set -eu
for f in /sys/kernel/debug/hdmirx/ctrl /sys/kernel/debug/hdmirx_lab/ctrl; do
    [ -r "$f" ] || continue
    v=$(awk '/^00000490:/ {print $2; exit}' "$f")
    [ -n "$v" ] || continue
    n=$(( ( (16#$v) >> 17 ) & 0xf ))
    c=0
    for b in 1 2 4 8; do (( n & b )) && c=$((c + 2)); done
    echo "$c"
    exit 0
done
echo 0
