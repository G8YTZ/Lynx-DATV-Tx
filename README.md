# Lynx-Tx

A 4K DATV transmitter you drive from a web page. A Radxa ROCK 5T mixes, encodes and modulates; a Pluto-class SDR on its own cable puts it on air. DVB-S2 and ATSC 3.0 from one box, with DVB-T2 coming soon.

Companion to the [Lynx DATV Receiver](https://github.com/G8YTZ/lynx-datv-receiver): same family, opposite direction.

**Status: Stable.** In service on the GB3OO and GB3JT repeaters. Feedback and bug reports welcome.

**Branches:** `main` is the stable release and the recommended version to deploy; the installer uses it. `beta` has the latest features, for testing before they go into `main` (install it with `bash -s -- --branch beta` on the end of the install command). What's new in beta, and how to move an existing Tx to it: [docs/BETA.md](docs/BETA.md).

![Lynx-Tx wiring: Radxa ROCK 5T](docs/wiring.svg)

**Orange Pi 5 Plus:** [its own wiring diagram](docs/wiring-orangepi.svg). Its Ethernet sockets are the other way round from the ROCK 5T: seen from the HDMI side, the SDR goes in the **left** (inner) socket and the LAN in the **right** (edge) one.

## Features

- **Vision mixer:** Camera (HDMI, up to 4K) and the built-in 4K media player run all the time; the cut happens in front of the encoder, with no break on air; with no pictures on the HDMI input (a Lynx Deck restarting, a cable out) the Lynx Tx slate goes on air, "waiting for the valves to warm up", and the camera comes back in one clean cut once its pictures have run steadily for 10 seconds
- **Surround sound:** AC-3 5.1 for a 5.1 programme and AC-3 2.0 for a stereo one, as the source says (a Lynx Deck tells the Tx what each clip is), with the bits stereo saves given to the picture; the HDMI input always takes 8 channels, so changing the sound mode never upsets the cable
- **Hardware HEVC:** The RK3588's encoder does 4K25 at about a quarter of one core, with frame-by-frame rate control and sound always ahead of pictures
- **DVB-S2 and ATSC 3.0** made on the ROCK by Ron Economos W6RZ's gr-dtv and gr-atsc3; DVB-T2 coming soon
- **Any Pluto-class SDR with Ethernet,** found automatically on its own cable; a PlutoSky or LibreSDR on Tezuka is prepared by itself, its 10 MHz reference held through a failure
- **Broadcast habits:** The SDR mutes itself if the ROCK stops, auto-recover with lockout, alarm lamps on the page, and SNMP alarms to Home Assistant
- **PA control:** Driver and PA supplies sequenced over a Modbus relay board, read back before any drive, and the forward power checked at key-up
- **Automatic Drive Control:** Holds the forward power at a target as the PA warms and cools, never above the power slider, and holds still rather than chase a fault; return loss protection with a reflected power probe
- **Programme guide and time:** Now and next and 8 days ahead, from a Lynx Deck's schedule or Bitfocus Companion, with network time and automatic BST changeover; while the built-in Media player is on air, the whole guide names the clip (Now, Next and the listing ahead), and the schedule returns when you cut back; BATC chat on air
- **Stream out and SRT out:** What is on air to BATC by RTMP (H.265 as transmitted, or H.264 on the video hardware), and the whole transport stream as transmitted to an edge server such as [Lynx-Edge](https://github.com/G8YTZ/Lynx-Edge) by SRT, encrypted if you like; a rate cap stops a slow site upload clipping the stream; both run apart from the transmitter
- **LynxFax teletext:** Real EBU teletext, our own CEEFAX, in the DVB stream (EN 300 472), shown on the teletext key by VLC, Enigma2 boxes and TVs with a DVB tuner, with Fastext coloured keys; pages are TTI files (draw them in edit.tf), and other machines can send pages in, such as pages made from the repeater's website (tools/ttx_website.py) or from chosen sections of the repeater's own wiki page, on the BATC wiki or any MediaWiki wiki, updated whenever the wiki is edited (tools/ttx_wiki.py, the LynxFax wiki card); page 200 keeps itself up to date from the repeater's QRZ logbook (LynxFax logbook card: callsign and the logbook's API key); the same logbook's new contacts go on [TropoSpot](https://tropospot.m0cke.co.uk), M0CKE's live map, under the repeater's own account (TropoSpot card, every 15 minutes by default); MIC, the Monitoring & Information Centre (page 642 by default), shows every SNMP status point of the transmitter, Lynx Deck and Lynx-Edge, a unit to a subpage; Met Office weather from page 800; live power cuts from the network operator on page 820; National Highways road closures (England's motorways and major A roads, the Dartford Crossing and the Severn bridges) on page 830; the LynxFax cards on a page of their own
- **Analogue input (2m receivers):** One or two 2m receivers mixed into the programme's own sound, left and right, from the board's 3.5 mm jack (one receiver) or a USB stereo line input (two), each through a noise gate, compressor and limiter set as on a studio desk (250 Hz to 4 kHz, gate at -50 dBFS; or 20 Hz to 15 kHz for announcements); feed each one the rig's own audio, squelched by the rig's CTCSS and RF squelch
- **Power cut resilient:** Back on air by itself after a restart (an update, a crash or a power cut) if it was on air before, through the usual PA sequencing and forward power check, but never after TX Off, a lockout or a PA fault (set `resume_tx: false` in the config to turn it off); a fixed LAN address set from the page, and a power slider padlock
- **One page** for source, encoder, identity, frequency, power, TX on and off, restart and shut down

## Getting started

On a ROCK 5T running Radxa's Debian 12 image, one command installs everything:

```bash
curl -sSL https://raw.githubusercontent.com/G8YTZ/Lynx-DATV-Tx/main/install.sh | bash
```

The [Installation Guide](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_install_guide.docx) takes you from a blank SD card to a first transmission, including the SDR.

## Documentation

- [`lynx_tx_install_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_install_guide.docx): Blank SD card to working transmitter, the SDR, troubleshooting, NVMe, PlutoSky from flash, bill of materials
- [`lynx_tx_drive_control_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_drive_control_guide.docx): PA sequencing, forward power, Automatic Drive Control and return loss protection
- [`lynx_tx_monitoring_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_monitoring_guide.docx): Alarms, auto-recover and lockout, SNMP and Home Assistant
- [`home-assistant/`](docs/home-assistant/): GB3OO's working Home Assistant set-up, ready to copy: [the sensors](docs/home-assistant/lynx_tx_configuration.yaml), [a complete dashboard page](docs/home-assistant/lynx_tx_dashboard.yaml) and [the alarms](docs/home-assistant/lynx_tx_alarms.yaml). Search for `CHANGE-ME`
- [`lynx_tx_streaming_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_streaming_guide.docx): Stream out and SRT out, latency, the rate cap, routes to the edge server, and lessons from setting up GB3OO and GB3JT
- [`lynx_tx_lynxfax_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_lynxfax_guide.docx): All of LynxFax teletext in one guide: turning it on, page numbers and the coloured keys, the index, the logbook and TropoSpot, pages from the repeater's website and wiki, MIC, the Met Office weather, power cuts from your network operator, National Highways road closures, how much it downloads, your own pages and the Christmas card
- [`lynx_tx_surround_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_surround_guide.docx): AC-3 5.1 sound, the HDMI input, smooth motion and lip-sync, with a Lynx Deck or another source
- [`lynx_tx_media_guide.docx`](https://github.com/G8YTZ/Lynx-DATV-Tx/raw/main/docs/lynx_tx_media_guide.docx): Preparing clips to play out, with a DaVinci Resolve walkthrough, and how the programme guide follows the Media player
- [`LYNX-MIB.txt`](mibs/LYNX-MIB.txt): The SNMP MIB for the whole Lynx family (Lynx-Tx, Lynx Deck and Lynx-Edge)

## Requirements

- Radxa ROCK 5T (8 GB or more), running Radxa's own Debian 12 image
- A PlutoSky R2 or LibreSDR on [Tezuka firmware](https://github.com/F5OEO/tezuka_fw/releases) v0.3.24 or later, on its own Cat 6 lead to the ROCK's second Ethernet port
- Ideally a GNSS 10 MHz reference
- For PA control and Automatic Drive Control: a Modbus TCP relay board with a forward power detector
- A receiver. For DVB-S2: the [Lynx DATV Receiver](https://github.com/G8YTZ/lynx-datv-receiver) with a [BATC PicoTuner](https://wiki.batc.org.uk/PicoTuner_Ethernet_Interface), or a Zgemma (or other Enigma2 box) with Lynx for Enigma2, which also shows LynxFax and the Lynx bar. For ATSC 3.0: an [HDHomeRun FLEX 4K](https://shop.silicondust.com/shop/product/hdfx-4k/)
- To watch over the internet: Lynx for Apple TV, iPhone and iPad, or Lynx for Enigma2, by SRT from an edge server such as [Lynx-Edge](https://github.com/G8YTZ/Lynx-Edge)

## Credits

- **Ron Economos W6RZ:** gr-dtv (DVB-S2) and gr-atsc3, and the rate utilities
- **Evariste F5OEO:** Tezuka firmware
- **Christos SV1EIA:** The LibreSDR's 10 MHz disciplining
- **DL1JM:** The LibreSDR DVB-S2 firmware this project started on
- **TSDuck** for the transport stream tools, and **Radxa** for the ROCK 5T

## Licence

GPL-3.0. See [LICENSE](LICENSE).

Justin Cockett, G8YTZ
