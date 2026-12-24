# Lynx road map

Agreed with Justin G8YTZ, 2 November 2026. In order; each step is tried on Justin's own hardware before it goes to the beta testers.

## 1. Lynx Rx on the Radxa ROCK 5C

- The receiver recognises only the ROCK 5T by name today (`IS_ROCK = BOARD == "rock5t"` in `lynx_platform.py`). Widen that to the RK3588 family, so the 5C takes the ROCK video path (`--hwdec=rkmpp`, `gpu-next`, Wayland).
- Test what differs on the 5C: a single HDMI output (no second receiver output), device names, and 4K H.265.
- One install script for every board: it works out Pi 4, Pi 5, ROCK 5T or ROCK 5C by itself.
- GNSS: Justin has a spare GNSS hat for the 5C, for location and time as on the other receivers.
- Folded into `beta-wip`, then `beta`.

## 2. Beta merged into main

Once the 5C and the current beta (Pi 5 zero-copy H.265, the mpv restart fix, the 90 s start-up wait) have had more testing.

## 3. The Lynx Mixer

Changed 24 December 2026. This replaces "Lynx-Tx takes SRT streams": taking SRT straight into the transmitter ran into problems, and a misbehaving stream must never be able to upset what is on air.

- **A box of its own:** A ROCK 5C (4 GB) in front of Lynx-Tx, feeding it over HDMI. Lynx-Tx keeps no SRT inputs of its own.
- **Inputs over SRT:** Receivers at the repeater site, Remote Rx at other sites, and a Lynx Deck.
- **Diversity combining:** Inputs carrying the same transmission are grouped by their service information, and the one receiving it well goes to air, with the local receiver taking precedence.
- **Until then:** A Remote Rx sends to the main Lynx receiver at the repeater, whose HDMI output feeds the repeater. Companion and the GPIO output follow the Remote Rx's lock while it is selected.

## 4. Lynx Rx inside Lynx-Tx

- First as an off-air quality monitor: is it good on air?
- Later, pre-correction. Suggested route: sample the PA output through a coupler into the SDR's own receive side (PlutoSky and LibreSDR both have one), so Lynx-Tx compares the real transmitted constellation with what it meant to send, on the same box and clock. A DVB receiver's MER says that something is wrong but not what, so it suits the monitor rather than the correction.

## 5. Transmitter quality (Lynx-Tx)

Done (25 November 2026): PA sequencing over Modbus, the forward power check at key-up, Automatic Drive Control (slow temperature compensation, holds on a fault), return loss hold (needs the next PA's reflected probe), power lock. Next, in order:

- **Output quality monitoring:** Sample the PA output through a coupler into the SDR's receive side (and later an Ethernet spectrum analyser): shoulder level and MER, continuously, on air.
- **Linearity-limited drive:** The shoulder level as a second limit in Automatic Drive Control: hold the target power unless the shoulders rise past a threshold.
- **In-service power window:** Act (not only alarm, which Home Assistant already does) when the forward power leaves a window while on air.
- **Return loss fold-back and trip** on the next PA, with real reflected readings.
- **Adaptive pre-correction:** See step 4. Automatic Drive Control gives it a stable operating point.

## 6. A second board: Orange Pi 5 Plus

Added 3 December 2026. ROCK 5T supply has dried up, so Lynx-Tx also runs on the Orange Pi 5 Plus: the same RK3588, so the same encoder, video scaler and Rockchip media libraries, and the same two-port layout the SDR link needs (two 2.5 GbE, Realtek RTL8125BG on PCIe). A 4 GB board is on order, with a copper fin heatsink and fan.

- **Remove the ROCK assumptions:** Board name checks, Ethernet interface names (the SDR port must be chosen, not assumed: the Orange Pi's PCIe ports get different names), fan and temperature paths, and the installer's platform detection.
- **OS:** Armbian Debian 13 (trixie), minimal, vendor kernel (6.1 rk35xx), as on the ROCK 5C receivers. Not current or edge: they lack the hardware encoder.
- **Boot:** From NVMe (M.2 on the underside), bootloader in SPI flash, the SD card kept as the fallback.
- **Power:** 5 V only, 4 A, over USB-C. The exciter chassis moves to one 5 V supply (about 10 A, Mean Well LRS-50-5 class, trimmed to 5.15 to 5.2 V) with a short 5 A USB-C lead; fans on their own buck or boost.
- **Clock:** Fit a coin cell to the RTC connector, so wall-clock time (and the PCR locked to it) survives a power cut before NTP is back.
- **Soak test** on GB3JT before it goes anywhere near GB3OO.

## 7. Confidence monitor on HDMI

Added 3 December 2026. Drive a small monitor from one of the board's HDMI outputs with the picture actually being transmitted: decode the transport stream that goes to the SDR, so the encoder's output is checked, not just the input. The RK3588 decodes on a separate block from the encoder, so it costs the transmission nothing.

- A status strip along the bottom: TX on or off, forward power, bit rate, buffer.
- Later, with the Rx inside Lynx-Tx (step 4), a switch between "as sent" and off air.
- Runs on the ROCK 5T and the Orange Pi 5 Plus alike; the second HDMI output stays free.

## Also open

- ~~Lynx-Tx chat on air: merge `chat-on-air` into main~~ Done: on main, with the programme guide and time.
- Lynx for Enigma2: pin the chat bubbles to the bottom, as on Lynx-Tx.
- Lynx for Apple TV: under way in its own repository. Android TV later.
