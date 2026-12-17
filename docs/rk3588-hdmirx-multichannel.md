# RK3588 HDMI input: multichannel (5.1) LPCM capture fails

Findings from the Lynx-Tx bench, 17 December 2026. Written to send to Radxa
and to the author of the mainline snps_hdmirx audio patch.

## Set-up

- Receiver: Radxa ROCK 5T (RK3588), Radxa kernel 6.1.84-8-rk2410, vendor
  driver `rockchip_hdmirx` (drivers/media/platform/rockchip/hdmirx/rk_hdmirx.c,
  branch linux-6.1-stan-rkr1). Sound card `rockchip,hdmiin` (i2s7_8ch),
  capture offers 2 or 8 channels.
- Source: Raspberry Pi 4 (kernel 6.18.50+rpt-rpi-v8, vc4 HDMI), 1080p25 RGB,
  `speaker-test -D hdmi:CARD=vc4hdmi0,DEV=0 -c 6`.
- EDID on the receiver: the default, with an 8-channel LPCM SAD added
  (`0f 07 07`) and speaker allocation 0x0F. Note: re-setting the EDID with
  `v4l2-ctl --set-edid` alone left the source reading the old one, even across
  a source reboot; `--clear-edid`, a pause, then `--set-edid` worked.

## What we saw

1. Stereo works: 0x480 AUDIO_PROC_CONFIG0 = 0x00000002, 0x490
   AUDIO_PROC_STATUS1 = 0x00020100 (sub-packet 0 present), capture clean.

2. Source sending 6-channel LPCM: 0x490 = 0x0b0e0108, present bits 17-19 set
   (three sub-packets), no flat bits. The receiver sees true 5.1.

3. The driver sees `ch > 2` and `hdmirx_enable_audio_output()` sets
   SPEAKER_ALLOC_OVR_EN (0x480 = 0x00010002, 0x48c = 0xffffffff). From then
   on, every 200 ms:

   ```
   hdmirx_delayed_work_audio: audio underflow 0x2000003, with fs valid 48000
   hdmirx_audio_fifo_init
   ```

   The FIFO fill level is about 3 (empty). Each FIFO reset interrupts the I2S
   clocks, so `arecord` on the hdmiin card fails with "Input/output error",
   whether 2 or 8 channels are captured. (Earlier, in the same state, an
   8-channel capture ran but every slot was digital silence; with the source
   in stereo and 8 channels captured, the one pair appeared in all four
   slot pairs.)

4. Clearing SPEAKER_ALLOC_OVR_EN through debugfs (`echo "480 2" >
   /sys/kernel/debug/hdmirx/ctrl`) stops the underflows at once and the
   driver logs "audio on". But capture still fails with an I/O error, at 2
   or 8 channels: nothing reaches i2s7. A reboot is needed to recover.

## Questions

- What else does the Synopsys RX need for layout-1 (multichannel) audio on
  I2S: the I2S lane enables, the channel-to-lane map, the FIFO thresholds
  (currently THR 0x20/0x160, MUTE 0x8/0x178, sized for stereo)?
- What is AUDIO_PROC_CONFIG3 (written 0xffffffff for multichannel)?
- Does i2s7_8ch need its RX lanes (SDI0-3) configured to match?

Mainline's snps_hdmirx audio patch (v4, July 2026) sets max_i2s_channels = 8
but, like the vendor driver, configures only I2S_EN, so it is likely to
behave the same with a multichannel source.

## Lynx-Tx's position meanwhile

HDMI input stays stereo (EDID offers stereo only); 5.1 comes in by SRT or
from the Tx's own player. The 8-channel path is kept in the code behind
`HDMI_8` for a fixed driver.
