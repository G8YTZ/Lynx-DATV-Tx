title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: LynxFax Guide: Teletext on Your Repeater
version: Version 1.2  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

**LynxFax** is Lynx-Tx's teletext service: real EBU teletext, our own Ceefax, carried in the DVB stream to the standard (EN 300 472). Viewers press TEXT, or the red button, and get pages of news about the repeater: who has been on, how to watch, the weather, and anything else you care to publish.

It is received by:

- **Lynx for Enigma2** (a Zgemma or similar), with Lynx's own LynxFax viewer, on air and over SRT.
- **Lynx for Apple TV, iPhone and iPad**, on the arrow keys and centre button.
- **VLC**, from its teletext track.
- **TVs and set-top boxes with a DVB tuner** and a TEXT key, where they can receive the repeater.

Because SRT viewing through Lynx-Edge carries the transmission bit for bit, the teletext reaches internet viewers as well as those on air.

Most pages make themselves. Lynx-Tx builds them from places you already keep up to date and refreshes them when those change:

| Pages | Made from | Card on the page |
|---|---|---|
| 100 | The index, listing every page on air | LynxFax website (Write the index) |
| 200 | The repeater's QRZ logbook | LynxFax logbook |
| 300 | How to watch: a starter page, yours to edit | (a file) |
| 400 onwards | Pages of the repeater's website (WordPress) | LynxFax website |
| Your choice (610 onwards suggested) | Sections of the repeater's wiki page (MediaWiki) | LynxFax wiki |
| 642 | MIC: every unit's SNMP status points | LynxFax MIC |
| 800 onwards | Met Office weather: see the Weather Guide | LynxFax weather |
| 820 | Power cuts from your network operator: see the Power Cuts Guide | LynxFax power cuts |
| 150 | A seasonal card, such as Christmas | (a tool) |

# 2. Turning Teletext On

All the LynxFax cards are on a page of their own: press **LynxFax** in the row of buttons at the top of any Lynx-Tx page (**Transmitter** takes you back). Open the **LynxFax teletext (press the red button)** card, the first on the page.

| Setting | What it does |
|---|---|
| Send teletext | Puts LynxFax in programme 1. |
| Rate (kb/s) | Taken off the picture while teletext is on. **50** is plenty: it sends a page about every quarter of a second. |
| PID | The stream's teletext PID. Leave it at its default unless it clashes with something of your own. |
| First page | The page a receiver opens on when the viewer presses TEXT. **100**, the index, except for a seasonal card (Section 10.2). |

Press **Save**. Changing these settings restarts the transmission for a moment.

> Teletext needs **sound priority** on (Encoder tweaks), as it is by default. It is not sent in ATSC 3.0.

The card lists the pages on air. Each page's header row shows **LynxFax**, the page number, the date and a running clock, as Ceefax did.

# 3. Page Numbers and the Coloured Keys

Pages run from 100 to 899. Each page made by Lynx-Tx has the four coloured keys along the bottom row, each label centred in its quarter of the row:

| Key | On the index | On the website and wiki pages | On the logbook and how to watch |
|---|---|---|---|
| Red | **Logbook** (200) | **Logbook** (200) | **Logbook** (200) |
| Green | The wiki's first page (**Lynx**), else **Watch** (300) | **Previous**: the page before | **Watch** (300) |
| Yellow | **Weather**, else **Next** | **Next**: the page after | **Weather** while the weather is on |
| Cyan | **Index** (100) | **Index** (100) | **Index** (100) |

On the index, green and yellow are shortcuts to the main sections, as Ceefax's index was: the wiki and the weather, when they are on. A label has nine characters, so a longer title gives its first word (the wiki's "Lynx family" shows as **Lynx**). On the website and wiki pages, green and yellow step back and forth through the pages, like turning the pages of a magazine; from the first and last they go back to the index. Inside the weather pages they step through the towns instead (the Weather Guide).

Choose page numbers with room between the groups, so each card has its own block: 400s for the website, 600s for the wiki, 800s for the weather. The wiki and weather cards refuse a number another card already uses, and 100, 200 and 300 are LynxFax's own.

# 4. The Index and How to Watch (100 and 300)

The first time teletext is turned on, Lynx-Tx copies its **starter pages** into `config/teletext/` on the ROCK: an index (100) and a How to watch page (300). From then on they are yours: an update never overwrites a page there. Deleting a starter page from `config/teletext/` brings the original back at the next TX On.

- **The index:** Tick **Write the index (page 100) from these** on the LynxFax website card, and Lynx-Tx keeps page 100 up to date: the logbook, how to watch, the website pages, the wiki, the weather and your own pages marked for it (Section 10.1), each with its page number. The wiki has one line, its first page: Previous and Next lead on from there. An index longer than twelve lines runs on to rotating subpages (1/2, 2/2), so nothing is left off. Its green and yellow keys lead to the wiki and the weather (Section 3).
- **How to watch:** Edit `config/teletext/P300.tti` for your repeater: draw it in edit.tf (Section 10.1) and save it over the starter page.

# 5. The Logbook (Page 200)

Page 200 shows the latest stations in the repeater's QRZ logbook, as fresh as QRZ's own logbook page. Every few minutes Lynx-Tx asks QRZ only for the contacts logged since it last looked, and changes the page only when there is something new.

Open the **LynxFax logbook (page 200 from QRZ)** card:

| Setting | What it does |
|---|---|
| Keep page 200 up to date | Turns the logbook on. |
| Logbook callsign | The repeater's callsign, such as **GB3JT**. |
| Every (min) | How often Lynx-Tx asks QRZ. **5** is the default. |
| QRZ logbook API key | Under **Logbook, Settings** on QRZ.com: the repeater's logbook, not your own. |

The key is kept on the ROCK in `config/qrz_logbook_key`, readable by the Lynx-Tx user only. It is hidden on the page unless you press the eye, and sent nowhere but QRZ. **Forget key** removes it.

# 6. Pages from the Repeater's Website

If the repeater's website runs on WordPress, Lynx-Tx can carry its pages. It reads them through WordPress's own API, so a new theme on the site does not break them, keeps the English, and fits them to teletext's 40 columns.

Open the **LynxFax website (pages from the repeater's website)** card:

| Setting | What it does |
|---|---|
| Keep the website pages up to date | Turns the website pages on. |
| Website | The site's address, such as **https://gb3jt.co.uk**. |
| Every (min) | How often Lynx-Tx asks the site what has changed. **10** is the default. |
| Pages | One a line: the page's address, numbered from 400 in turn, or a page number, the address and a title: **500 https://gb3jt.co.uk/technical/ Technical**. |
| Write the index | Lynx-Tx writes page 100 (Section 4). |

**List the website's pages** shows the site's public pages: click one to add it. Each look asks WordPress only when each page last changed, and fetches a page only when that has moved.

## 6.1 Deciding What Goes on Air

A website page is usually written for a browser, not a television. Two ways to control what LynxFax makes of it:

- **The whole page:** A page without a LynxFax block is converted whole. A long one runs on to the next page numbers (500, 501, 502...), each section starting a new page.
- **A LynxFax block:** Add a hidden block to the page, `<div class="lynxfax" style="display:none">`, holding `<h2>` (a new screen, its text on the banner), `<h3>`, `<p>` and `<ul>`. Visitors never see it, and LynxFax uses only that: one teletext page, its screens as rotating subpages.

> Pages that need a log-in are never sent.

# 7. Pages from the Repeater's Wiki

The **LynxFax wiki** card puts sections of the repeater's own wiki page on air: on the BATC wiki, or any wiki that runs MediaWiki. Each section you choose becomes one teletext page, its sub-sections starting new screens, long ones as rotating subpages (up to 9). Edit the wiki, and the teletext follows.

Open the **LynxFax wiki (sections of your repeater's wiki page)** card:

| Setting | What it does |
|---|---|
| Keep the wiki pages up to date | Turns the wiki pages on. |
| Wiki page | The page's address, as it appears in your browser, such as **https://wiki.batc.org.uk/My_Repeater**. |
| Every (min) | How often Lynx-Tx asks the wiki whether the page has been edited. **60** is the default. |
| Sections | One a line: a page number and the section's heading as it is on the wiki: **611 Watch it now**. Add " = " and a shorter title for the banner: **618 Lynx for Apple TV, iPhone and iPad = Lynx Apple TV**. |

**List the page's sections** shows the page's headings, indented under their parents: click one to add it with the next free page number. Then switch the card on, **Save**, and press **Look now**. The line under the buttons reports what was made, for example:

```
11 pages (P610 P611 P612 ...), 11 sent, page fetched
```

## 7.1 How the Wiki Page Is Read

- **Through the wiki's own API,** not the page as a browser sees it: no menus or sidebars, and a new look for the wiki does not break it. Lynx-Tx finds the API from the page's address by itself.
- **Only when it has changed:** Each look asks only for the page's revision number. The page is fetched and the teletext rebuilt only after an edit, so it costs the wiki almost nothing.
- **Tables become lists,** each row a line with its first column in bold. A column that is only a link (GitHub, Download page) is left out.
- **Diagrams are left out:** Teletext cannot draw a diagram in a `<pre>` block, so it is dropped, with the line introducing it.
- **A sub-section on a page of its own** is left out of its parent's page. Give a long section's sub-section its own number and both stay short.
- **Headings must match:** If you rename a section on the wiki, change its line on the card too. Otherwise that page is left out, and the status line names the section it could not find. Case and punctuation do not matter.

## 7.2 An Example: The Lynx Family on GB3JT

GB3JT carries the Lynx page on the BATC wiki, `https://wiki.batc.org.uk/Lynx_RPi5_Dual_RX`, with these sections:

```
610 The family at a glance = Lynx family
611 How it all fits together = How it fits
612 Lynx DATV Receiver = Lynx Receiver
613 Lynx-Tx
614 Roadmap: a complete DATV repeater = Lynx-Tx roadmap
615 Lynx-Edge
616 Lynx Deck
617 Lynx for Enigma2
618 Lynx for Apple TV, iPhone and iPad = Lynx Apple TV
619 Knobler
620 Watch it now
```

Eleven pages of two to seven screens each. The roadmap has its own page, so the Lynx-Tx page stays inside its nine screens.

# 8. MIC: The Monitoring & Information Centre

Named after the BBC's own, MIC puts every SNMP status point of the repeater's Lynx units on one teletext page: the transmitter itself first, then any Lynx Deck and Lynx-Edge, and later Lynx-Rx and the combiner. Each unit has a subpage of its own, or two when it has more than sixteen lines, rotating every 15 seconds.

It reads each unit over SNMP, the same way Home Assistant does, and takes the names, the state words and the units from the Lynx MIB: **On air**, **Locked**, **39.7 W**, **4d 23h** rather than raw numbers. States that need a look are in red (fault, lockout, not answering), those to keep an eye on in yellow (holdover, retrying), and healthy ones in green. A Lynx-Edge's outputs are listed one a line, with their state and rate. A unit that does not answer gets a subpage saying so, in red.

Open the **LynxFax MIC (Monitoring & Information Centre)** card:

| Setting | What it does |
|---|---|
| Keep the MIC page up to date | Turns MIC on. |
| Page | **642** by default. Move it and the old page leaves the air by itself. |
| Every (min) | How often the units are read. **1** is the default. |
| Other units | One a line: the unit's address, then its SNMP community if it is not **lynx**. Lynx-Tx and Lynx Deck use **lynx**; Lynx-Edge's own agent uses **public** unless you have changed it: **192.168.40.103 public**. An APC UPS with a network card is just its address, **192.168.60.11**: an address that is not a Lynx unit is tried as an APC UPS (SNMP v1, community **public** unless you add another). The UPS card answers only the addresses in its own list (Configuration, Network, SNMPv1, Access Control): give the ROCK a read-only row of its own, such as **public3** for 192.168.40.100, and put that community after the address. It gets a subpage of its own: Status, charge, runtime, battery, mains in and out, load, last transfer and self-test, with the bad news in red. |

Each unit needs its SNMP agent on (Lynx-Edge: **Config, Monitoring (SNMP), On**), and the ROCK must be able to reach it on UDP port 161: across a firewall or the SD-WAN, allow the ROCK's address. The index lists the page as **MIC: Monitoring**.

> MIC is on an ordinary page number, so viewers can find it too. That is no bad thing: a viewer seeing the transmitter's own figures change is proof the whole chain is working. Keep the site's name off any unit's name, as on every other page.

# 9. The Weather and Power Cuts

Met Office forecasts for the towns around the repeater, an area page and a page for each town, are covered by their own guide: the **Weather Guide**. While the weather is on, it takes the yellow key on the pages where yellow is spare.

A live power cuts page for the repeater's area, from the open data of the electricity network operator that serves it (page 820 by default), has its own guide too: the **Power Cuts Guide**. It covers the six operators (UK Power Networks, National Grid, SSEN, Northern Powergrid, SP Energy Networks and Electricity North West), their free keys, choosing the area by postcode, and reading the page.

# 10. Your Own Pages

## 10.1 Drawing a Page

Pages are **TTI files** in `config/teletext/` on the ROCK, one file a page (`P300.tti` is page 300). Draw them in **edit.tf** ([https://edit.tf](https://edit.tf)), a teletext editor in the browser, and export them as TTI. A changed file is on air within a couple of seconds.

Other machines can send pages too:

```
curl -X POST --data-binary @P450.tti http://ROCK:8080/api/teletext/page/P450
```

To take a page off air, empty it of rows, or give it a page number you never use.

**On the index:** A page of your own goes on the index when its description (the `DE` line at the top of the TTI file) starts **Index:**, followed by the title to show. `DE,Index: Club nights` lists it as "Club nights" with its page number. The clock cracker and the Christmas card do this already. Sent through the API, it is on the index within a minute; dropped into the folder by hand, at the website card's next look (or press **Look now**).

## 10.2 A Seasonal Card

`tools/ttx_christmas.py` draws a Christmas card in teletext mosaics: a tree with a flashing star, candles and falling snow, from the repeater's callsign:

```
cd ~/lynx-tx
python3 tools/ttx_christmas.py --station GB3JT
curl -X POST --data-binary @config/seasonal/P150.tti http://127.0.0.1:8080/api/teletext/page/P150
```

Then set **First page** on the teletext card to **150**, so a set opens on the card when the viewer presses TEXT. Back to **100** in January.

> The card is written under `config/`, which updates leave alone. Before December 2026 it was written into a file the repository tracks, and a changed copy stopped the installer updating: if that happens, see the Installation Guide, Section 11.14.

## 10.3 The Clock Cracker

`tools/ttx_clock_cracker.py` makes Ceefax's engineering test page, as on the BBC video disc: rows of divide signs and solid blocks, the longest runs of ones that teletext can send. On an analogue signal they starved a weak decoder of clock edges and the page broke up. LynxFax travels as data under DVB-S2's error correction, so here it is a tribute, and a quick check that a receiver's font lines up in a clean grid. It goes on **123**, the old speaking clock (TIM on the dial):

```
cd ~/lynx-tx
python3 tools/ttx_clock_cracker.py
curl -X POST --data-binary @config/seasonal/P123.tti http://127.0.0.1:8080/api/teletext/page/P123
```

# 11. What Goes on Air

- **Public pages only:** Never a page that needs a log-in, from the website or anywhere else.
- **The site's name:** Some site owners ask that their site is never named on air, so that nobody turns up and bothers them. Respect that in every page you make, the weather towns included.
- **Your licence:** LynxFax is part of the repeater's transmission, and the same rules apply to it as to the pictures.

# 12. If Something Goes Wrong

| What you see | What to do |
|---|---|
| No teletext at all on a receiver | Check **Send teletext** is on, the receiver's teletext or TEXT key, and that the mode is DVB-S2, not ATSC 3.0. |
| A page missing from the index | The index is written by the website card: tick **Write the index** and press **Look now**. A page of your own needs `DE,Index: <title>` (Section 10.1). |
| "left out: 612 (no section 'Lynx DATV Receiver')" | The heading on the wiki has changed. Change the card's line to match. |
| "wiki not reached: the wiki's API was not found" | The wiki keeps its API somewhere unusual. Check the page's address, or ask its administrator where api.php is. |
| "last N screens: too long for one page" | The section runs past nine screens. Give one of its sub-sections a page of its own (Section 7.1). |
| A website page needs a log-in | It is never sent. Make it public, or leave it out. |
| Page 200 does not change | Check the QRZ key and callsign on the logbook card; it changes only when a new contact is logged. |
| "page NNN is a website page" (or wiki, or weather) | Two cards want the same number. Give one of them another block. |
| A MIC subpage says "Not answering" | The unit's SNMP agent is off, the community is wrong, or a firewall stops UDP 161 from the ROCK. |

The Lynx-Tx log shows each card's looks, with any problems: `journalctl -u lynx-tx -f`.

# 13. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | 11 December 2026 | First edition: teletext on, page numbers and the coloured keys, the index and How to watch, the logbook, website pages, wiki pages, MIC (the Monitoring & Information Centre), your own pages and the Christmas card |
| 1.1 | 11 December 2026 | The clock cracker on P123 (Section 10.3); your own pages on the index with `DE,Index:` (Section 10.1) |
| 1.2 | 15 December 2026 | The LynxFax cards on a page of their own, reached from the buttons at the top (Section 2); power cuts on page 820 from six network operators (Section 9 and the Power Cuts Guide) |
