#!/bin/bash
# try.sh name=value ...   set lab parameters, restart the audio, report.
# (arecord needs 10 ms periods here: its default ones give "Input/output error")
# e.g.  ./try.sh lab_cfg3=0x76543210      ./try.sh lab_ovr=0
P=/sys/module/rk_hdmirx_lab/parameters
for kv in "$@"; do
    k=${kv%%=*}; v=${kv#*=}
    [[ $v == 0x* ]] && v=$((v))
    echo "$v" | sudo tee $P/$k >/dev/null
done
echo 1 | sudo tee $P/lab_restart >/dev/null
sleep 3
D=/sys/kernel/debug/hdmirx_lab/ctrl
sudo grep -E "^0000048|^0000049" $D
sudo dmesg | grep -E "lab:|underflow|overflow|restart audio|audio o" | tail -4
N=$(sudo dmesg | grep -c underflow); sleep 2; M=$(sudo dmesg | grep -c underflow)
echo "underflows in 2 s: $((M-N))"
timeout 5 arecord -q -D hw:CARD=rockchiphdmiin,DEV=0 --period-time=10000 --buffer-time=200000 -c 8 -f S32_LE -r 48000 -d 2 /tmp/lab.wav && \
python3 - <<'PY'
import wave, array, math
w = wave.open('/tmp/lab.wav'); n = w.getnchannels()
a = array.array('i', w.readframes(w.getnframes()))
f = len(a)//n
print("slot levels dB:", "  ".join(f"{20*math.log10(math.sqrt(sum(a[i*n+c]**2 for i in range(0,f,8))/max(1,f//8))/2**31+1e-12):6.1f}" for c in range(n)))
PY
