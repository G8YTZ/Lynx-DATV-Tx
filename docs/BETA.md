# Lynx-Tx beta: what's new, and how to update

The `beta` branch has the latest features, for testing before they go into `main`. These notes cover the beta of 18 December 2026. Please report anything odd, with the log lines around it.

## Moving to beta, or updating an existing Tx

A fresh install takes beta with `bash -s -- --branch beta` on the end of the install command (see the Installation Guide). To move an existing Tx to beta:

    cd ~/lynx-tx && git fetch && git checkout beta && git pull
    ./install.sh --branch beta

**Run the installer once after updating.** The Update button only pulls the code and restarts; it cannot add what needs root or apt. This beta needs three such pieces, and the installer adds them:

1. **avahi-utils:** The Tx announces itself on the network, so a Lynx Deck finds it by itself.
2. **The HDMI channel-count helper:** The Tx reads from the source whether its sound is 5.1 or 2.0.
3. **Radxa's kernel 6.1.84-9 or later:** Their fix for 5.1 sound over the HDMI input. On an older kernel the installer installs it (kernel packages only, never U-Boot).

The installer is safe to run again: it keeps your settings. At the end it asks to restart (and restarts by itself if nobody answers within 2 minutes). After the restart the Tx runs the new kernel.

If anything is still missing, a **Run the installer** badge appears in the top bar; hover over it for the list and the command. A **Kernel update** badge means the new kernel is not installed yet: with the Tx off air, click it to install it now (a few minutes, then the ROCK restarts by itself).

The boot menu is checked whenever a kernel is installed: it always boots the newest kernel after a short wait and never waits for a key press (a backup is kept as `/boot/extlinux/extlinux.conf.lynx-bak`). At the console, a key press still lets you choose the rescue entry.

## What's new

### 5.1 sound over HDMI

1. **AC-3 5.1 or 2.0, as the programme is.** In 5.1 mode the Tx sends AC-3 5.1 for a surround programme and AC-3 2.0 for a stereo one, and gives the bits 2.0 saves to the picture.
2. **Signalled, never guessed.** The Tx never judges the sound by what it hears (no VOX). It goes by, in order: a Lynx source's own message (a Lynx Deck tells the Tx what each clip is), then the receiver's count of the channels in the HDMI stream, then stereo.
3. **The HDMI input always takes 8 channels,** whatever the Tx transmits. Switching the Tx between AAC and AC-3 changes nothing on the cable, which the RK3588's HDMI receiver does not like. In AAC mode, 5.1 is folded down to stereo (centre and surrounds mixed in), so nothing is lost.
4. **Lip-sync:** The HDMI sound is held back by the camera pipeline's own delay, measured as it runs.

### Finding each other

1. **The Tx names itself in its HDMI EDID** ("LYNX" and the callsign), with a number of its own, and **announces itself on the network** (mDNS, `_lynx-tx._tcp`). A Lynx Deck reads the name off its HDMI cable and matches the number, so it finds the right Tx even with several on the network.
2. **Lynx signalling:** A Lynx source tells the Tx its programme's sound over the network (`POST /sound` on port 8090). This is the signalling the separate Lynx mixer will use for its SRT inputs.

### Staying on air

1. **HDMI safety net:** If the HDMI picture fails three times in two minutes with a good signal present, the Tx rewrites its own EDID, the same as pulling the cable, at most once a minute.
2. **The picture never depends on the sound:** HDMI sound runs separately, with silence while there is none.

### Logging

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
