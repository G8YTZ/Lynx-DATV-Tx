title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: Streaming Guide: Stream Out, SRT Out and the Edge Server
version: Version 1.0  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

Lynx-Tx can send what it transmits to the internet as well as on air, in two independent ways:

- **Stream out (RTMP):** The programme to a streaming server such as BATC's, as H.265 exactly as transmitted (Enhanced RTMP) or as H.264 re-encoded on the ROCK's video hardware.
- **SRT out:** The whole transport stream exactly as transmitted (both programmes, the programme guide, the NIT and the time), with the modulator's padding left out and no encoding at all. It goes to an edge server, normally a [Lynx-Edge](https://github.com/G8YTZ/Lynx-Edge), which serves the viewers and BATC.

Both run apart from the transmitter. If the internet or the far end goes, only that output stops, and it retries on its own. This has been tested on air: with the edge server stopped for a full minute, the multiplexer never ran late and the picture on air never moved.

> Point SRT out at an edge server, never at viewers directly. The repeater's line then carries one stream, however many people watch.

# 2. Stream Out Settings

Open the **Stream out (RTMP)** card on the page.

| Setting | What it does |
|---|---|
| Stream | Turns Stream out on. |
| Also while the transmitter is off | Encodes and streams the programme with no RF at all; the SDR and PA are left alone. |
| Video | **H.265 as transmitted:** No second encode, sent as Enhanced RTMP; needs a server that accepts H.265. **H.264 (hardware):** For servers that take only H.264, such as the BATC streamer. |
| H.264 size | 720p, 1080p or 2160p, for H.264 only. |
| kb/s | For H.264: about 2,500 for 720p, 4,000 to 6,000 for 1080p, 15,000 or more for 4K. |
| Server | The RTMP address, for example rtmp://rtmp.batc.org.uk/live. |
| Stream key | Kept on the ROCK and never shown; leave the box empty to keep the saved one. |

Stereo sound is copied; 5.1 becomes stereo AAC. H.265 over RTMP needs Stream out's own ffmpeg (6.1 or later): `sudo bash tools/install-stream-ffmpeg.sh`. TX On and TX Off each interrupt the stream for a few seconds. The log is in /tmp/lynx-stream.log.

> When an edge server takes the SRT feed, it is usually better to send BATC's stream from the edge server than from the repeater: the repeater's line then carries one stream only.

# 3. SRT Out Settings

Open the **SRT out (as transmitted, to an edge server)** card on the page.

| Setting | What it does |
|---|---|
| Send | Turns SRT out on. |
| Also while the transmitter is off | Keeps the feed going with the transmitter off. |
| Far end | The edge server's address or name, without the port. |
| Port | The edge server's SRT port for this repeater (9000 for the first). |
| Latency (ms) | How long the far end waits for lost packets to be resent. See section 4. |
| Rate cap (Mb/s) | The fastest a burst may leave the ROCK. See section 5. Default 12; 0 for none. |
| Stream ID | Only if the far end asks for one. |
| Passphrase | 10 to 79 characters, the same at both ends, for AES encryption. Kept on the ROCK and never shown. |

Lynx-Tx is the **caller**: it dials the edge server, so nothing needs opening at the repeater site. Changes take effect when you press **Save**; the feed reconnects within a few seconds. The log is in /tmp/lynx-srt.log.

> Put only the address in **Far end**. "192.168.70.70:9000" there fails with "Name or service not known": the port has its own box.

# 4. Choosing the Latency

The latency is the time the far end allows for a lost packet to be asked for and sent again. SRT uses the larger of the two ends' settings, so set it **at both ends**: on Lynx-Tx and on the edge server's input.

- **Rule of thumb:** About four times the round trip to the edge server.
- **With a rate cap,** add the time a burst takes to leave (section 5): with a cap of 12 Mb/s, use **400 ms**.
- **Over a satellite link** such as Starlink, allow 1,500 to 2,000 ms: the round trip jumps at every satellite handover.

**Measuring the round trip:** A ping often gets no answer from a router, but SRT measures its own round trip on the live stream and writes it into every acknowledgement. Capture 15 seconds on the ROCK and send the file to anyone with an SRT analyser:

```
sudo timeout 15 tcpdump -ni any -w /tmp/rtt.pcap udp port 9000
```

GB3OO to its edge server at Honywood measured 9.2 ms, steady to within half a millisecond.

# 5. The Rate Cap

**Why it is needed:** The tap reaches SRT out in clumps, about one every half second. Uncapped, SRT sends each clump at the full speed of the network card: GB3OO's measured up to 290 Mb/s for an instant. A site whose upload is slower than that clips the top off every clump. GB3OO's line uploads at about 49 Mb/s, and lost 0.7% of the stream that way. SRT resent every packet, so nothing was lost on screen, but it was patching the stream all the time.

**What the cap does:** It sets SRT's own sending limit, so each clump leaves over a fraction of a second instead of all at once. The stream's timing is not touched; only the gaps between packets change. On GB3OO, a cap of 12 Mb/s cut the real loss by 96%, from 0.64% to 0.03%.

**Choosing the cap:**

- **Under a quarter of the site's upload speed.** SRT lets small groups of packets through together, so the real peaks run at about three times the cap. 12 Mb/s suits a 50 Mb/s upload.
- **Several times the stream's own rate,** so there is room for resends: 12 Mb/s against a 2 to 3 Mb/s stream.
- **The latency must cover the wait.** At 12 Mb/s a clump takes up to about 170 ms to leave, so 400 ms latency leaves plenty for resends.
- **0 turns it off.** On a fast line with a buffering router, as at GB3JT's test bench, no loss was seen either way.

> Find the site's real upload speed with the gateway's own speed test, not the line's advertised speed. GB3OO's fibre is fast to the building, but its upload to the internet is about 49 Mb/s.

The cap is set in Mb/s on the page; Lynx-Tx passes it to SRT in bytes per second (12 Mb/s is 1,500,000).

# 6. Routes to the Edge Server

**Over a site-to-site VPN** (UniFi Site Magic, for example): The far end is the edge server's private address. Nothing faces the internet. If the VPN runs through a hub, the feed depends on the hub's internet too.

**Straight over the internet:** The far end is the edge server's public name. At the edge server's end:

- **Port forward** the SRT port (UDP) to the edge server, **from the repeater's fixed address only.**
- **Allow it on the edge server's own firewall** as well, from the same address: `sudo ufw allow proto udp from ADDRESS to any port 9000`.
- **Use a passphrase,** so the stream is encrypted on the open internet.
- **Check the far end's address is fixed.** If the ISP offers reverse DNS for it, it almost certainly is.

GB3OO runs the direct route: a forward at Honywood locked to GB3OO's fixed address, the edge server's firewall opened to the same address, 400 ms latency and a 12 Mb/s cap. Switching between the routes is just a change of **Far end**.

# 7. Checking It Is Healthy

- **On Lynx-Tx:** The SRT out card shows "Sending to ..." with the rate and how long it has been up.
- **On the edge server:** The input card should show **0 restarts** hour after hour.
- **The transmitter is untouched:** The [prio] lines in /tmp/lynx-tx-pipeline.log should read "sound late 0, picture late 0" whatever SRT out is doing.

```
grep prio /tmp/lynx-tx-pipeline.log | tail -5
```

**Which way the stream comes in:** On a Linux edge server, `sudo timeout 10 tcpdump -ni eno1 -c 5 udp port 9000` shows the sender's address: the repeater's public address on the direct route, its private address over the VPN.

# 8. Lessons from December 2026

These are the faults found while setting up GB3OO's and GB3JT's feeds, and what fixed them.

| Symptom | Cause | Fix |
|---|---|---|
| Hundreds of restarts a day on the feed to the edge server; the sender quits cleanly within seconds | A Windows site box sending SRT. The SRT library in TSDuck's Windows build (libsrt 1.5.7) drops the connection when fed the tap's clumps, although the network is clean. Receiving on Windows is fine. | Send from Linux: Lynx-Tx's own SRT out straight to the edge server. |
| Edge server refuses redials: "too many client connections already established" | The edge server's listener still held the dead session. | Lynx-Edge 0.16.7 and later: one session per ingest, so a new caller gets in about a second after the old one ends. |
| About 0.5 to 1% of packets lost, always in the middle of a clump; round trip flat | The site's upload is slower than the clumps (GB3OO: 49 Mb/s). | The rate cap (section 5). |
| Sound warbles or breaks up after smoothing the stream with TSDuck's regulate | regulate re-times the stream from its clock references; a variable-rate stream ends up sent slower than it arrives. | Do not re-time the stream. Use the rate cap, which leaves the timing alone. |
| "Connection timed out" on a new direct route, with the port forward correct | The edge server's own firewall allowed the SRT port only from private addresses. | Allow the repeater's public address on the edge server too. |
| A device on the edge server's own network cannot watch, though everyone else can | The router does not loop traffic back from its public address; then a block rule above the new allow rule. | Point the public name at the edge server's local address in the router's own DNS, allow the viewing port from the local network, and put that rule above any block. |

# 9. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | December 2026 | First edition: Stream out, SRT out, the rate cap, routes, and the December 2026 fixes |
