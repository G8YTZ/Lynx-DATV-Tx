# Lynx-Tx beta: what's new, and how to update

> **29 December 2026:** Everything below is now in `main`, and the two branches are the same. Existing users of `main`: run the installer once after this update. For 5.1 and the HDMI input, see the [Surround Sound Guide](lynx_tx_surround_guide.docx).

The `beta` branch has the latest features, for testing before they go into `main`. These notes cover the beta of 21 December 2026. Please report anything odd, with the log lines around it.

## Moving to beta, or updating an existing Tx

A fresh install takes beta with `bash -s -- --branch beta` on the end of the install command (see the Installation Guide). To move an existing Tx to beta:

    cd ~/lynx-tx && git fetch && git checkout beta && git pull
    ./install.sh --branch beta

**Run the installer once after updating.** The Update button only pulls the code and restarts; it cannot add what needs root or apt. This beta needs three such pieces, and the installer adds them:

1. **avahi-utils:** The Tx announces itself on the network, so a Lynx Deck finds it by itself.
2. **The HDMI channel-count helper:** The Tx reads from the source whether its sound is 5.1 or 2.0.
3. **Radxa's kernel 6.1.84-9 or later:** Their fix for 5.1 sound over the HDMI input. On an older kernel the installer installs it (kernel packages only, never U-Boot).

The installer is safe to run again: it keeps your settings, and it stays on the branch the Tx is already on (older installers moved a beta Tx back to main, which is why the command above still says `--branch beta`). At the end it asks to restart (and restarts by itself if nobody answers within 2 minutes). After the restart the Tx runs the new kernel.

If anything is still missing, a **Run the installer** badge appears in the top bar; hover over it for the list and the command. A **Kernel update** badge means a source is sending 5.1 over HDMI and this kernel is too old for it (on an Orange Pi it shows whenever the kernel is too old). The Update button never installs a kernel: with the Tx off air, click the badge to install it now (a few minutes, then the ROCK restarts by itself).

The boot menu is checked whenever a kernel is installed: it always boots the newest kernel after a short wait and never waits for a key press (a backup is kept as `/boot/extlinux/extlinux.conf.lynx-bak`). At the console, a key press still lets you choose the rescue entry.

## What's new

### Analogue input: 2m receivers in the programme sound

New card on the Tx page: **Analogue input (mixed into the programme sound)**. One or two 2m receivers are mixed into the programme's own sound, so viewers always hear the talkback alongside the pictures. There is no second sound track to choose: a Zgemma or VLC plays only one track at a time, so the receivers go into the main one.

1. **Two receivers as a stereo pair:** receiver A on the left, receiver B on the right (front left and front right in 5.1). This works for AAC, AC-3 2.0 and AC-3 5.1.
2. **Where to plug in:** with Input set to **auto**, the ROCK's own 3.5 mm jack (the ring nearest the sleeve). It has only one microphone input, so it takes one receiver. For two receivers use a USB stereo line input and type its name in the Input box, for example `plughw:CARD=Device,DEV=0`; the card lists the sound cards it can see.
3. **Levels:** feed it the rig's own audio, squelched by the rig (CTCSS and RF squelch), so only real overs come through. The input clips at about +2 dBu, so line-up level (0 dBu, PPM 4) wants about 20 dB of pad to sit at -18 dBFS. **Trim (dB)** adjusts it after that.
4. **Each receiver is processed like the 2m input on the ATEM:** high-pass at 250 Hz, low-pass at 4 kHz, a noise gate (60 dB down below the gate level, to keep out any hiss left between overs), a 2:1 compressor from -30 dBFS, +10 dB make-up and a limiter at -12 dBFS. **Gate (dBFS)** is -50 by default; -96 turns the gate off.
5. **Bandwidth:** **250 Hz to 4 kHz** for 2m receivers (the default), or **20 Hz to 15 kHz** for announcements.
6. **Channel:** **Stereo pair (two receivers)**, or for one receiver on the jack (a mono input) **Mono to the left**, **Mono to the right** or **Mono to both**.
7. **What the card shows:** whether sound is arriving, each side's peak level, and whether its gate is **open** or **gated**. If the input fails, the programme carries on with silence in place of the receivers.

Changes on this card take effect on air at once, without stopping the transmission: only the receivers drop out for a second while their input restarts.

### The HDMI input

1. **The Lynx Tx slate:** with no pictures on the HDMI input (a Lynx Deck restarting, a cable out), the Tx now puts up its own slate, LYNX TX in gold with "waiting for the valves to warm up", in place of colour bars. If you prefer colour bars, put `fallback_picture: bars` in the config.
2. **One clean cut back:** the camera's pictures must run for 10 seconds without a break before they replace the slate, so a Lynx Deck's own start-up screens never reach air, and the cut back is a single clean change with a fresh keyframe.
3. **The receiver is left alone while on air:** the Tx no longer questions the ROCK's HDMI receiver while the camera is on air, which stopped the glitches seen with an ATEM at 1080p50. The capture is never stopped while the source is changing, and a mixer that stops responding is restarted by itself.
4. **Re-plugging the source:** if pictures trickle in but are never steady for 45 seconds, the Tx re-plugs the input from its end (it rewrites its EDID, the same as pulling the cable), at most every 2 minutes and never while a good picture is on air. A Lynx Deck that finds the ROCK's plain default name on its cable now asks the Tx to do the same.
5. **5.1 from a Lynx source again:** a Lynx Deck saying "5.1" is believed straight away; an old reading from the HDMI receiver no longer holds it at stereo.

### Orange Pi 5 Plus

The installer now finds Armbian's kernel headers and sets Armbian's boot settings (`/boot/armbianEnv.txt`), and an old configuration no longer stops the mixer starting. GB3JT, the development transmitter, now runs on one, with 5.1 sound; its set-up is in the Installation Guide.

### Smaller fixes

- **Stream and SRT cards:** a field changed and then left without pressing Enter is no longer lost.

### 5.1 sound over HDMI (from the beta of 18 December)

1. **AC-3 5.1 or 2.0, as the programme is.** In 5.1 mode the Tx sends AC-3 5.1 for a surround programme and AC-3 2.0 for a stereo one, and gives the bits 2.0 saves to the picture.
2. **Signalled, never guessed.** The Tx never judges the sound by what it hears (no VOX). It goes by, in order: a Lynx source's own message (a Lynx Deck tells the Tx what each clip is), then the receiver's count of the channels in the HDMI stream, then stereo.
3. **The HDMI input always takes 8 channels,** whatever the Tx transmits. Switching the Tx between AAC and AC-3 changes nothing on the cable, which the RK3588's HDMI receiver does not like. In AAC mode, 5.1 is folded down to stereo (centre and surrounds mixed in), so nothing is lost.
4. **Lip-sync:** The HDMI sound is held back by the camera pipeline's own delay, measured as it runs.

### Finding each other (from the beta of 18 December)

1. **The Tx names itself in its HDMI EDID** ("LYNX" and the callsign), with a number of its own, and **announces itself on the network** (mDNS, `_lynx-tx._tcp`). A Lynx Deck reads the name off its HDMI cable and matches the number, so it finds the right Tx even with several on the network.
2. **Lynx signalling:** A Lynx source tells the Tx its programme's sound over the network (`POST /sound` on port 8090). This is the signalling the separate Lynx mixer will use for its SRT inputs.

### Staying on air (from the beta of 18 December)

1. **HDMI safety net:** If the HDMI picture fails three times in two minutes with a good signal present, the Tx rewrites its own EDID, the same as pulling the cable, at most once a minute.
2. **The picture never depends on the sound:** HDMI sound runs separately, with silence while there is none.

### Logging (from the beta of 18 December)

**Syslog server (Settings, Logging card):** An address, or `address:port` if not 514; empty is off (the default). The Tx's log and the mixer's go there as they happen, over UDP: nothing kept on the ROCK, nothing to install, and a server that is unreachable has no effect on the Tx. A Synology's Log Center takes them (Log Receiving, BSD format, UDP 514). The mixer's 10-second encoder figures go only when something is notable, or every 10 minutes.

Without a syslog server, the logs are lost at a restart. To keep them across restarts while chasing a problem:

    sudo mkdir -p /var/log/journal /etc/systemd/journald.conf.d
    echo -e "[Journal]\nStorage=persistent\nSystemMaxUse=50M" | sudo tee /etc/systemd/journald.conf.d/lynx.conf
    sudo systemctl restart systemd-journald

## On the roadmap: the Lynx Mixer

The Lynx Mixer is planned as a box of its own, a ROCK 5C (4 GB), in front of Lynx-Tx. Its inputs are SRT streams: from receivers at the repeater site, from remote receivers at other sites, and from a Lynx Deck. Its diversity combiner groups the inputs that carry the same transmission (by their service information), so a station heard at more than one receive site reaches air from whichever is receiving it well, with the local receiver taking precedence. The Mixer feeds Lynx-Tx over HDMI, so a misbehaving SRT stream can never upset the transmitter itself; Lynx-Tx keeps no SRT inputs of its own. The Lynx signalling in this beta (a source telling the Tx its sound, 5.1 or stereo) is the same signalling the Mixer will use for its SRT inputs.

## What to look for in the log

Each automatic recovery logs a line of its own, so a soak test shows which are needed:

| Line | Meaning |
|---|---|
| `HDMI stuck unstable ... writing the EDID again` | The safety net re-plugged the HDMI input |
| `sound signal: ... says 5.1` | A Lynx source told the Tx its clip's sound |
| `camera sound: 5.1 (signalled by the source)` | The receiver's own channel count was used |
| `no channel count from the receiver just now` | HDMI sound starting up, or the helper missing |
| `camera: pictures never steady for 45 s - writing the EDID again` | The Tx re-plugged a source whose pictures never settled |
| `camera: asked by ... - writing the EDID again` | A Lynx Deck asked the Tx to re-plug |
| `camera: pictures steady for 10 s - the camera is back on air` | The cut back from the slate |
| `2m receiver: sound arriving` or `2m receiver: silence (...)` | The 2m receivers' input started, or has nothing |
