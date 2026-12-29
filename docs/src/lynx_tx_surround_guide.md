title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: Surround Sound Guide: 5.1, the HDMI Input and Lip-sync
version: Version 1.0  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

Lynx-Tx can transmit AC-3 5.1 surround sound from its HDMI input. A surround programme goes out as AC-3 5.1 and a stereo one as AC-3 2.0, and the bits that stereo saves go to the picture.

The usual source is a Lynx Deck, which tells the Tx what each clip is. Set up the Deck with its own [HDMI and Surround Guide](https://github.com/G8YTZ/lynx-deck/blob/main/docs/HDMI_and_Surround_Guide.md).

# 2. Before You Start

- **Lynx-Tx from 29 December 2026 or later.** Press the Update button.
- **Run the installer once after updating.** The Update button can't add system packages or a kernel. If anything is missing, a **Run the installer** badge appears in the top bar.

```
cd ~/lynx-tx && ./install.sh
```

- **A kernel with the HDMI sound fix.** On a ROCK 5T this is Radxa's 6.1.84-9 or later; on an Orange Pi 5 Plus, Armbian's fixed vendor kernel. The installer brings either one. Without it, 5.1 over HDMI doesn't work.

!> Running the installer restarts the board, so the transmitter goes off air. Do it when nobody is watching, and never for the first time on a remote site that you can't get to.

# 3. Settings

On the Tx page, in the encoder settings:

| Setting | For 5.1 | For stereo only |
|---|---|---|
| Sound | **5.1 surround (Dolby Digital AC-3)** | **Stereo (AAC)** |
| Audio bitrate | 384 or 448 kb/s | 192 kb/s |
| Programme size | Follow HDMI | Follow HDMI |

In 5.1 mode, stereo programmes go out as AC-3 2.0 at 192 kb/s. The difference goes to the picture, so choosing 448 kb/s costs nothing while the programme is stereo.

In stereo mode, a 5.1 source is folded down: the centre and surrounds are mixed into left and right, so nothing but the sub channel is lost.

# 4. How the Tx Decides

The Tx never listens to the sound to work out what it is. A 5.1 programme can have long passages with only the front speakers working, and guessing from that would be wrong. It goes by these, in order:

- **First, what the source says:** A Lynx Deck sends a message at each clip change and every few seconds after. It's believed for 6 seconds, so a Deck that stops is soon ignored.
- **Then, the number of channels in the HDMI stream,** as the board's HDMI receiver counts them.
- **Otherwise, stereo.**

The HDMI input itself always accepts 8 channels, whatever the Tx is transmitting, so changing the sound setting never changes anything on the cable.

> Any equipment can use the same message: a POST to `/sound` on port 8090, with `{"lynx": 1, "type": "sound", "input": "cam", "channels": 6, "src": "my-player"}`. Use 6 for 5.1 or 2 for stereo, and repeat it every 2 or 3 seconds.

# 5. The Picture

## 5.1 Use 25 Pictures a Second

Lynx-Tx transmits 25 pictures a second. Set the source to 1080p25, or 4K at 25. A 50p source works, and the Tx takes every second picture.

## 5.2 Raspberry Pi and Other RGB Sources

A Raspberry Pi sends RGB, which has to be converted before encoding. Until 29 December 2026 that was done in the HDMI receiver's own memory. It took about 35 ms of the 40 ms available for each picture, and when it ran over, every second picture was lost. The Tx now copies the picture out first, which brings the whole job down to about 10 ms. There's nothing to set.

## 5.3 Checking for Lost Pictures

The Tx writes its HDMI figures to its log every 10 seconds:

```
sudo journalctl -u lynx-tx --since "-2min" | grep "HDMI smooth"
```

With a moving picture at 25p, look for about 250 pictures in, with none dropped by the driver.

- **Pictures used twice and missed:** Almost always 0, thanks to the frame store below. A single one every now and then is normal.
- **A still or test card:** Every picture is the same as the one before, so the figures mean nothing.
- **A 50p source:** Only every second picture is counted, as only those are used.

## 5.4 The Frame Store

The source and the Tx run on separate clocks, which slowly drift past each other. The frame store takes up the difference: pictures go out in the order they came in, and one is repeated or skipped only when the clocks have drifted by most of a picture. If the picture is standing still at the time, it's done then, where nobody can see it. It adds no delay, so the lip-sync doesn't change.

There's nothing to set. To see it at work:

```
sudo journalctl -u lynx-tx --since "-2min" | grep "Frame store"
```

If you ever need to turn it off, add `frame_store: false` to `config/lynx_tx.yaml` and restart Lynx-Tx.

# 6. Lip-sync

The Tx measures the delay through its own picture path as it runs, and holds the HDMI sound back to match. Set the source's lip-sync at the source: on a Lynx Deck, **Sound held back by** (0.2 seconds on GB3OO and GB3JT).

If a small error remains that the source can't correct, add this to the `encoder` section of `config/lynx_tx.yaml` and restart Lynx-Tx. Positive figures hold the sound back further:

```
  hdmi_sound_delay_ms: 40
```

If the sound is ever out by a second or more, don't try to trim it. Save the log first, then restart Lynx-Tx:

```
sudo journalctl -u lynx-tx --since "-10min" --no-pager > ~/lipsync.txt
sudo systemctl restart lynx-tx
```

> This has been seen once, on GB3OO after an ATEM took several attempts to lock. The cause isn't known yet, so the log would be useful. Look for the lines starting "AV timing".

# 7. When the Source Disappears

- **The slate:** With no picture on the HDMI input, the Tx shows its own slate, "waiting for the valves to warm up". For colour bars instead, add `fallback_picture: bars` to `config/lynx_tx.yaml`.
- **Coming back:** The source's pictures must run for 10 seconds without a break before they go on air, so start-up screens are never seen.
- **Never steady:** If pictures arrive but don't settle for 45 seconds, the Tx re-plugs the input from its own end, as if you had pulled the cable.

You can ask for that yourself, at most once a minute. It causes a short blip on air:

```
curl -X POST "http://<tx-address>:8090/replug?src=me"
```

# 8. Problems and Cures

| What you see | What to do |
|---|---|
| Always stereo on air | Check **Sound** is set to 5.1, then look at the Deck's badges for **TOLD ... 5.1** |
| The Deck says NOT TOLD | Type the Tx's address in the Deck's Settings, and allow TCP port 8090 from the Deck to the Tx |
| The Deck shows RK-UHD | It has read the board's factory name. Update the Deck to 1.11.1, or use the re-plug command in section 7 |
| Speakers in the wrong places | Run the installer and restart: the kernel's HDMI sound fix is probably missing |
| No sound at all on an Orange Pi 5 Plus | The same: it needs Armbian's fixed vendor kernel |
| Jerky motion | Check the source is at 25p, then section 5.3 |

# 9. The Programme Guide

With a Lynx Deck as the guide's source, programme starts and lengths are exact to the second, so a receiver's now and next changes as the clip starts. The Tx asks the Deck every 5 minutes; press **Refresh** on the EPG and time card to do it at once. This needs Lynx Deck 1.11 or later.
