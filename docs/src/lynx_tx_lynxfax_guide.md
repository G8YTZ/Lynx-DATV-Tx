title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: LynxFax Guide: Teletext on Your Repeater
version: Version 2.2  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

**LynxFax** is Lynx-Tx's teletext service: real EBU teletext, our own Ceefax, carried in the DVB stream to the standard (EN 300 472). Viewers press TEXT, or the red button, and get pages of news about the repeater: who has been on, how to watch, the weather, power cuts, road closures, and anything else you care to publish.

It is received by:

- **Lynx for Enigma2** (a Zgemma or similar), with Lynx's own LynxFax viewer, on air and over SRT.
- **Lynx for Apple TV, iPhone and iPad**, on the arrow keys and centre button.
- **VLC**, from its teletext track.
- **TVs and set-top boxes with a DVB tuner** and a TEXT key, where they can receive the repeater.

Because SRT viewing through Lynx-Edge carries the transmission bit for bit, the teletext reaches internet viewers as well as those on air.

Most pages make themselves. Lynx-Tx builds them from places you already keep up to date, or from public data, and refreshes them when those change:

| Pages | Made from | Card on the LynxFax page | Section |
|---|---|---|---|
| 100 | The index, listing every page on air | LynxFax website (Write the index) | 4 |
| 200 | The repeater's QRZ logbook | LynxFax logbook | 5 |
| 300 | How to watch: a starter page, yours to edit | (a file) | 4 |
| 400 onwards | Pages of the repeater's website (WordPress) | LynxFax website | 6 |
| Your choice (610 onwards suggested) | Sections of the repeater's wiki page (MediaWiki) | LynxFax wiki | 7 |
| 642 | MIC: every unit's SNMP status points | LynxFax MIC | 8 |
| 800 onwards | Met Office weather | LynxFax weather | 9 |
| 820 | Power cuts from your electricity network operator | LynxFax power cuts | 10 |
| 830 | Road closures from National Highways | LynxFax road closures | 11 |
| 150 | A seasonal card, such as Christmas | (a tool) | 13 |

> This guide replaces the separate Weather Guide and Power Cuts Guide: everything LynxFax does is now in one place.

# 2. Turning Teletext On

All the LynxFax cards are on a page of their own: press **LynxFax** in the row of buttons at the top of any Lynx-Tx page (**Transmitter** takes you back). Open the **LynxFax teletext (press the red button)** card, the first on the page.

| Setting | What it does |
|---|---|
| Send teletext | Puts LynxFax in programme 1. |
| Rate (kb/s) | Taken off the picture while teletext is on. **50** is plenty: it sends a page about every quarter of a second. |
| PID | The stream's teletext PID. Leave it at its default unless it clashes with something of your own. |
| First page | The page a receiver opens on when the viewer presses TEXT. **100**, the index, except for a seasonal card (Section 13.2). |

Press **Save**. Changing these settings restarts the transmission for a moment.

> Teletext needs **sound priority** on (Encoder tweaks), as it is by default. It is not sent in ATSC 3.0.

The card lists the pages on air. Each page's header row shows **LynxFax**, the page number, the date and a running clock, as Ceefax did.

# 3. Page Numbers and the Coloured Keys

Pages run from 100 to 899. Each page made by Lynx-Tx has the four coloured keys along the bottom row, each label centred in its quarter of the row:

| Key | On the index | On the website and wiki pages | On the logbook and how to watch | On power cuts and road closures |
|---|---|---|---|---|
| Red | **Logbook** (200) | **Logbook** (200) | **Logbook** (200) | **Logbook** (200) |
| Green | The wiki's first page (**Lynx**), else **Watch** (300) | **Previous**: the page before | **Watch** (300) | **Previous**: the page on air before |
| Yellow | **Weather**, else **Next** | **Next**: the page after | **Weather** while the weather is on | **Next**: the page on air after |
| Cyan | **Index** (100) | **Index** (100) | **Index** (100) | **Index** (100) |

On the index, green and yellow are shortcuts to the main sections, as Ceefax's index was: the wiki and the weather, when they are on. A label has nine characters, so a longer title gives its first word (the wiki's "Lynx family" shows as **Lynx**). Wherever yellow is **Next**, green is **Previous**: they step back and forth through the pages, like turning the pages of a magazine. On the website and wiki pages, the first and last go back to the index; on power cuts and road closures they go round to the pages actually on air either side. Inside the weather pages they step through the towns instead (Section 9).

Choose page numbers with room between the groups, so each card has its own block: 400s for the website, 600s for the wiki, 800s for the weather, power cuts and road closures. The cards refuse a number another card already uses, and 100, 200 and 300 are LynxFax's own.

# 4. The Index and How to Watch (100 and 300)

The first time teletext is turned on, Lynx-Tx copies its **starter pages** into `config/teletext/` on the ROCK: an index (100) and a How to watch page (300). From then on they are yours: an update never overwrites a page there. Deleting a starter page from `config/teletext/` brings the original back at the next TX On.

- **The index:** Tick **Write the index (page 100) from these** on the LynxFax website card, and Lynx-Tx keeps page 100 up to date: the logbook, how to watch, the website pages, the wiki, the weather, power cuts, road closures and your own pages marked for it (Section 13.1), each with its page number. The wiki has one line, its first page: Previous and Next lead on from there. An index longer than twelve lines runs on to rotating subpages (1/2, 2/2), so nothing is left off. Its green and yellow keys lead to the wiki and the weather (Section 3).
- **How to watch:** Edit `config/teletext/P300.tti` for your repeater: draw it in edit.tf (Section 13.1) and save it over the starter page.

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

## 5.1 TropoSpot: New Contacts on the Map

[TropoSpot](https://tropospot.m0cke.co.uk) is M0CKE's live map of VHF, UHF, microwave and ATV activity. Lynx-Tx can put each new contact from the repeater's QRZ logbook on that map for you, as the station heard by the repeater, such as **G4GHD heard by GB3OO, 437.000 MHz, DATV**. It is not a teletext page; it sits here because it reads the same logbook as page 200.

You need a repeater API key, which M0CKE gives to each repeater. Then open the **TropoSpot (new contacts on the map)** card, just below the logbook card:

| Setting | What it does |
|---|---|
| Send new contacts to TropoSpot | Turns it on. |
| Repeater callsign | The repeater the key was given to, such as **GB3OO**. It must be the same station as the QRZ logbook. |
| Input (MHz) | The repeater's input frequency, such as **437**, never its output. For more than one input, put commas between them: **437, 146.5**. The input in the contact's band is the one reported. |
| Every (min) | How often Lynx-Tx looks for new contacts and sends them. **15** is the default; anything from 2 to 60. |
| TropoSpot API key | The repeater's key from M0CKE. |

Press **Save**. The other buttons:

- **Send now** looks straight away rather than waiting for the next turn.
- **Preview** shows what the next look would send, and sends nothing. It works with the card switched off and without a key, so you can check a repeater before its key arrives. With nothing new, it shows the newest contact as an example.
- **Send last again** sends the last contact once more, to check that TropoSpot recognises a duplicate.
- **Forget key** removes the key from the ROCK.

The line under the buttons shows the last look and what it sent.

- **Each contact goes once,** with the time in the log, and only contacts from the last 24 hours, which is as long as TropoSpot takes them.
- **A contact is held back** if the log has no locator for it, or has it on a band where no input is set. The line under the buttons says which and why. Put the QRZ log right within the 24 hours and it goes; Lynx-Tx notices a changed entry within about an hour.
- **The repeater's own entries and test calls** (such as SERVICE01 or MYCALL) are left out.
- **It uses the QRZ logbook key** from the logbook card above. If the logbook card is off, Lynx-Tx still reads the logbook for TropoSpot but leaves page 200 alone, so a page 200 that comes from somewhere else is not touched.
- **It never gets in the transmitter's way.** It runs beside the Tx as a separate job with a time limit. With no internet, or TropoSpot down, that look just fails, and the next one sends what was missed.
- **The key** is kept on the ROCK in `config/tropospot_key`, readable by the Lynx-Tx user only. It is hidden on the page unless you press the eye, and sent nowhere but TropoSpot.
- **No key yet?** Open **No API key: use the account's password** on the card and enter the password of the repeater's TropoSpot account. The map then shows only the band. Once a key is set, the password is not used, and you can press **Forget password**.

> If you set TropoSpot up earlier with a cron line running `tools/tropospot.py`, turn the card on and then remove the cron line, so the contacts are not sent twice.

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

# 9. The Weather (800 Onwards)

LynxFax can carry a full weather service from the Met Office, in the style of Ceefax:

- **The area page (800):** Today and tomorrow, alternating every 15 seconds, one town a line: the weather, the high, the low and the chance of rain, coloured as Ceefax did (yellow for sun, green for rain, cyan for snow, magenta for thunder). Below them, each town's page number.
- **A page for each town (801, 802...):** The next 24 hours in three-hour steps (weather, temperature, chance of rain, wind in mph with gusts when they are strong), then the next five days.
- **The yellow key:** Every LynxFax page whose yellow key is spare (the logbook, how to watch) gets **Weather** on yellow. On the index, yellow is **Weather** too, as a shortcut. Inside the weather pages, yellow steps on to the next town (**Next town**), green back to the one before (**Prev town**, the first town's going back to the area page), and cyan goes back to the area page.

![The area page, 800, on GB3JT](img/weather_area_page.jpg){5.5}

![A town's next 24 hours](img/weather_town_page.jpg){5.5}

The forecasts come from the Met Office's **Weather DataHub**. Each repeater keeper needs their own free account and API key.

> The Met Office's licence allows its forecasts to be published and transmitted. Every page carries the credit "Contains Met Office data, (C) Crown copyright", as the licence asks.

## 9.1 Getting a Met Office Account and API Key

The key is free. It takes about five minutes.

- **Step 1:** Go to [https://datahub.metoffice.gov.uk](https://datahub.metoffice.gov.uk) and **Register** for an account. Confirm your email address when asked.
- **Step 2:** Sign in and choose the **Site-specific** forecast product (the **Global Spot** forecasts for a point on the map).
- **Step 3:** Choose the **free** plan and **Subscribe**. No payment details are needed for the free plan.
- **Step 4:** Your API key is shown once you have subscribed. If you need it again later, it is under **Manage**, **API details** for that subscription (where it can also be renewed).
- **Step 5:** Copy the whole key. It is long: several hundred characters, sometimes over a thousand. Copy all of it.

> Use a key for Lynx-Tx alone. If you also use the Met Office in Home Assistant, give Home Assistant its own account and key: it updates every 15 minutes and uses most of a free key's allowance on its own. Sharing one key, both run out late in the day.

## 9.2 The Free Allowance

The free Site-specific plan allows **360 calls a day**, counted per key. Every town costs **two calls** each time Lynx-Tx looks: one for the daily forecast and one for the three-hourly forecast. The area page (800) is made from those same answers and costs nothing extra. So the calls a day are **towns × 2 × looks a day**:

| Every | Looks a day | 4 towns | 8 towns | 10 towns |
|---|---|---|---|---|
| 1 hour (60 min) | 24 | 192 | 384 (over) | 480 (over) |
| 2 hours (120 min) | 12 | 96 | 192 | 240 |
| 4 hours (240 min) | 6 | 48 | 96 | 120 |
| 6 hours (360 min) | 4 | 32 | 64 | 80 |

**We recommend every 4 hours (240 minutes).** The Met Office's forecasts change slowly after the first few hours, so more often gains little, and four-hourly leaves plenty of the allowance spare: eight towns use 96 calls a day of the 360.

Lynx-Tx counts its own calls and stops for the day at 330, so it never runs the key out by itself. It cannot see calls made by anything else with the same key, which is why the key should be Lynx-Tx's own.

## 9.3 Setting Up the Weather Card

Open the **LynxFax weather (Met Office forecasts)** card.

| Setting | What it does |
|---|---|
| Keep the weather pages up to date | Turns the weather on. Off takes the weather pages off air and gives the yellow keys back. |
| First page | The area page; the towns follow it (801, 802...). Default 800. It must not be a page another card already uses. |
| Area | The name on the area page, such as **Mid Kent** or **East Kent**. |
| Locator | The repeater's locator, such as **JO01HH**. Used to pick the right town when several share a name, and for a single local page when no towns are given. |
| Every (min) | How often Lynx-Tx looks. **240** is recommended (Section 9.2). |
| Towns | One a line, in the order you want them. A name alone is enough: Lynx-Tx finds it (Section 9.4). Or give a name, latitude and longitude: **Dover 51.126 1.313**. |
| Met Office DataHub API key | Paste the whole key. It is kept on the ROCK in config/metoffice_key, readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but the Met Office. |

![The weather card](img/weather_card.jpg){6.0}

Press **Save**. It shows **Saving...** while Lynx-Tx looks up the towns, then **Saved** in green. The first look follows straight away, and the line under the buttons reports it, for example:

```
8 towns, pages 800 to 808, 9 sent, 16 Met Office calls today
```

**Look now** fetches the forecasts at once (it costs the same calls as a normal look). **Forget key** removes the key from the ROCK and turns the weather off. The **East Kent** and **Mid Kent** links above the towns fill in the area and towns used by GB3OO and GB3JT, as examples.

## 9.4 Choosing the Towns

- **Names are enough.** When you save, Lynx-Tx looks each name up in the Ordnance Survey's open list of places (through postcodes.io) and writes the latitude and longitude into the card, so you can see what it found.
- **Several places with one name:** Lynx-Tx takes the one nearest your locator. Leeds near Maidstone is found for a Kent repeater, never Leeds in Yorkshire. Check the coordinates after saving.
- **Outside the UK,** or for a place the lookup does not know, give the latitude and longitude yourself.
- **No towns at all:** With just a locator, Lynx-Tx gives a single local forecast for the middle of that square.
- **Short names read best.** The area page has room for 10 letters of each name, a town page's heading for 16. **Tunbridge Wells** fits a town page; **Royal Tunbridge Wells** does not.
- **How many:** Eight fit the area page with every town's page number listed under them; ten at most. Each one costs two calls a look (Section 9.2).

> Lynx-Tx refuses a town called Paddlesworth for GB3OO's sake: choose your towns with the same care (Section 14).

# 10. Power Cuts (Page 820)

LynxFax can carry a live power cuts page for the repeater's area, from the open data of the electricity network operator that serves it:

- **Page 820 (you can choose another):** The power cuts now, one a line: the postcode district and its town, the customers off, when they went off, and when the operator expects supply back. The total sits underneath.
- **A second subpage when there is planned work:** The operator's planned power cuts for the next two days, with the day and the times.
- **Every page** says that not every cut is listed, gives **105**, the free national power cut number, and credits the operator.

![Page 820 on GB3JT](img/powercuts_page.jpg){5.5}

The operators refresh their data every few minutes, and Lynx-Tx looks every 15 minutes, so the page is never more than about half an hour behind. If the data cannot be fetched for an hour, the page says the information is not available, rather than showing old cuts as if they were current.

> The data is each operator's open data, published to be reused: UKPN, SSEN and SPEN under the **Creative Commons Attribution 4.0** licence (CC BY 4.0), which allows it to be broadcast as long as the operator is credited, and National Grid and Northern Powergrid under their own open data licences. Every page carries the credit.

## 10.1 The Network Operators

Six operators are covered, between them all of Great Britain. Choose the one that serves your repeater's area on the card:

| Operator | Area | Where the data is | Key |
|---|---|---|---|
| UK Power Networks (UKPN) | London, the South East, the East of England | National Energy Outage dataset, on Huwise | Free, needed |
| National Grid Electricity Distribution | The Midlands, the South West, South Wales | Live Power Cuts, on their Connected Data portal | Free token |
| SSEN Distribution | North Scotland; central southern England (Oxford to the south coast) | PowerTrack | None: open to all |
| Northern Powergrid | The North East, Yorkshire | Live power cuts, on Huwise | Free, optional |
| SP Energy Networks (SPEN) | Central and southern Scotland, Merseyside, North Wales | Distribution Network Live Outages, on Huwise | Free |
| Electricity North West (ENWL) | North West England | Live Incidents, on Huwise | Free, needed |

**Huwise** is the platform formerly called Opendatasoft. UKPN, Northern Powergrid, SPEN and ENWL all run their open data portals on it, so getting a key is the same on all four (Section 10.2). Their addresses still carry the old name, such as ukpowernetworks.opendatasoft.com.

Things to know about the data, whichever the operator:

- **Not every cut is listed:** Operators leave out faults affecting five customers or fewer that cannot be grouped with others, to protect the customers' privacy.
- **Places are by postcode:** Each cut comes as a list of postcodes or postcode sectors (such as **CT19 5**), not an exact spot. Lynx-Tx shows the first postcode district and its town, with **+2** when the cut reaches two more districts.
- **SPEN give no customer count,** so their cuts show **?** in the Cust column.
- **ENWL give no postcodes,** only a map point for each incident. For ENWL, set the area by **Centre** and **Radius km** instead (Section 10.5); the town shown is the one nearest the point.
- **Northern Powergrid** keep a planned job listed for a while after it is done. Lynx-Tx goes by their own message ("The scheduled work has now been completed") to take it off the page.

## 10.2 Getting an Account and API Key

Keys are free and take about five minutes. SSEN need none.

**UKPN, Northern Powergrid, SPEN and ENWL (Huwise):** The same steps on each operator's portal: [ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com), [northernpowergrid.opendatasoft.com](https://northernpowergrid.opendatasoft.com), [spenergynetworks.opendatasoft.com](https://spenergynetworks.opendatasoft.com) or [electricitynorthwest.opendatasoft.com](https://electricitynorthwest.opendatasoft.com). The UKPN portal is shown.

- **Step 1:** Go to [https://ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com) and **Sign up** for an account. Confirm your email address when asked.
- **Step 2:** Sign in, open the menu under your name at the top right, and choose **Portal Settings** (or go straight to [https://ukpowernetworks.opendatasoft.com/account/api-keys/](https://ukpowernetworks.opendatasoft.com/account/api-keys/)).
- **Step 3:** Open the **API keys** tab and press **Generate a new API key**.
- **Step 4:** Give it a label that says where it is used, such as **LynxFax GB3OO**. The permission **Browse all datasets** is all it needs: it reads open data and can change nothing.
- **Step 5:** Copy the key with the clipboard button beside it.

**National Grid Electricity Distribution:**

- **Step 1:** Register at [https://connecteddata.nationalgrid.co.uk](https://connecteddata.nationalgrid.co.uk) and sign in.
- **Step 2:** Open your user profile and its **API Tokens** tab, and create a token labelled for the repeater.
- **Step 3:** Copy the token straight away: it is shown only once.

> Make a key for each repeater, labelled with its callsign. If one ever leaks, you can revoke it without taking the other repeater's page off air. Never paste a key into an email, a chat or a forum post.

## 10.3 The Allowance

Lynx-Tx makes one call each look: every 15 minutes is **96 calls a day** (National Grid's table can take a call or two more on a very bad day). That is far inside every operator's allowance: UKPN's portal, for example, shows **100,000 calls a day** under **Quotas** for a signed-in account. Looking more often gains little, as the operators refresh their data every few minutes.

The town names come from **postcodes.io**, which needs no key. Lynx-Tx remembers each district's town, so it asks once per district, not once per look.

## 10.4 Setting Up the Power Cuts Card

Open the **LynxFax power cuts** card.

| Setting | What it does |
|---|---|
| Keep the power cuts page up to date | Turns the page on. Off takes it off air and off the index. |
| Network operator | The operator that serves your area (Section 10.1). Each operator's key is kept separately, so changing operator loses nothing. |
| Page | The page number. Default **820**. It must not be one another card already uses: the card refuses a clash. |
| Area | The name on the page, such as **Kent** or **East Kent**. |
| Postcodes | The area, as postcode areas and districts (Section 10.5). This is what decides which cuts are shown. |
| Centre (optional) | A latitude and longitude, or a locator. **Leave it empty** when the postcodes are filled in (Section 10.5). |
| Radius km | Only used with a centre. |
| Every (min) | How often Lynx-Tx looks. **15** is right for every operator. |
| API key or token | Paste the key for the chosen operator (Section 10.2); the label says which. SSEN need none. Each is kept on the ROCK in a file of its own under config/ (ukpn_key, nged_key, npg_key, spen_key, enwl_key), readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but that operator. |

Press **Save**. The first look follows straight away, and the line under the buttons reports it, for example:

```
Page 820: 2 cuts now (15 customers), 0 planned, of 55 UKPN records
```

**Look now** looks at once. **Forget key** removes the key from the ROCK. The **East Kent** and **Mid Kent** links fill in example areas.

## 10.5 Choosing the Postcodes

Write the area as postcode areas and districts, separated by spaces:

- **A postcode area,** such as **CT**, takes every district in it (CT1 to CT21, and CT50).
- **A run of districts,** such as **TN23-TN30**, takes those districts and the ones between.
- **One district,** such as **ME13**.

Every operator's data covers far more than one repeater's area, so the postcodes are what keep the page local. These are the lists used on the Kent repeaters, with some examples elsewhere:

| Area | Postcodes |
|---|---|
| Kent (GB3OO, GB3JT) | **CT ME TN1-TN4 TN8-TN18 TN23-TN30 DA1-DA4 DA9-DA13 BR** |
| East Kent | **CT TN23-TN29** |
| Mid Kent (about 30 km round Detling) | **ME TN1-TN2 TN4 TN9-TN15 TN17-TN18 TN23-TN24 TN26-TN27 TN30** |
| Birmingham (National Grid) | **B** |
| Leeds and Bradford (Northern Powergrid) | **LS BD** |
| Edinburgh (SPEN) | **EH** |
| The Western Isles (SSEN) | **HS** |

**Electricity North West** give no postcodes, so the postcodes box does nothing for them. Leave it empty and give a **Centre** (a latitude and longitude, or the repeater's locator) and a **Radius km** instead: for example **53.480 -2.240** and **25** for Greater Manchester.

Postcodes do not follow county boundaries exactly. In the Kent list, TN3 and TN18 reach a little into East Sussex and TN16 takes in Biggin Hill; DA5 to DA8 and DA14 to DA18 are left out as they are in London (Bexley). **BR** is the London Borough of Bromley, historically Kent: leave it out if you would rather not have it.

> **For every operator except ENWL, the centre is not needed.** It only catches a cut that the operator has not yet given a postcode (UKPN show these as "To Be Confirmed"), and only when they give that cut a map point, which they rarely do. A circle round the area would also pull in places the postcodes deliberately leave out. With the postcodes filled in, leave the centre empty: a new cut appears as soon as the operator adds its postcodes, usually within a look or two.

## 10.6 Reading the Page

| Column | What it shows |
|---|---|
| Area | The first postcode district and its town (**CT19 Folkestone**), with **+1**, **+2** when the cut reaches more districts. A planned cut already under way shows in cyan. |
| Cust | The customers the operator has confirmed off now. **?** where the operator does not say (SPEN). |
| Off | When the cut began: the time today, or the day (**Mon**) if it began before today. |
| Back | When the operator expects supply to be back. **?** means they have not given an estimate yet, or the estimate has passed. |

A cut is over when the operator says so, not when a restoration time appears: UKPN, for example, give a restoration time when the first customers are back, while others may still be off. So a cut stays on the page until the operator marks it complete, and leaves the page when nobody is still off.

**Planned work** (the second subpage) lists the operator's planned cuts starting in the next two days, with the day, the start and end times, and the customers affected.

# 11. Road Closures (Page 830)

LynxFax can carry the closures on National Highways' roads around the repeater: England's motorways and major A roads, the M25 and the Dartford Crossing, and both Severn bridges. It is what a driver wants to know before setting off, which a sat nav does not tell you until you are in the queue.

- **Closures set on the signs now, at the top:** An accident, a breakdown or debris, wherever National Highways have set the motorway signs and signals: **Now, unplanned**.
- **Then the planned closures,** on now and in the next 24 hours: full closures of carriageways, slip and link roads and tunnels first (**CLOSED**, in red), then lane closures. Work on the hard shoulder alone is left out, as is work National Highways have suspended.
- **Each entry has two rows:** the road (yellow), the direction, CLOSED or Lanes, and when (green: **Now until 0530**, **Tonight 2200-0530**, **Thu 2000-0600**); then what, in National Highways' own words (**J5 entry slip road closure**). Long lists run on to rotating subpages.
- **The bottom rows** say "Plans change: check before you travel" and carry National Highways' credit.

![Page 830 on GB3JT: the evening's closures across the South East](img/roads_page.jpg){5.5}

A closure set on the signs reads, at the top: **M25  ACW  Lanes  Now, unplanned**, then **Lanes closed on the signs: within J28**.

**England only.** Local roads are not included, nor are Scotland (Traffic Scotland), Wales beyond the Severn bridges (Traffic Wales), or crossings with their own operators (the Humber Bridge, the Mersey Gateway, the Tamar Bridge). Those publish their own feeds, which LynxFax does not read yet.

> The data is National Highways' **Transport Data Feeds**, under a licence based on the Open Government Licence: free, and allowed to be broadcast, provided every page carries "Powered by National Highways' Transport Data Feeds". LynxFax uses their published API only, never their website.

## 11.1 Getting a Key

The key is free and takes a few minutes.

- **Step 1:** Go to [https://developer.data.nationalhighways.co.uk](https://developer.data.nationalhighways.co.uk) and register. Confirm your email address when asked.
- **Step 2:** Subscribe to **Road and Lane Closures v2.0**.
- **Step 3:** Copy your subscription key (the primary one; the secondary is a spare you can swap to if the primary ever needs renewing).

> The key belongs to whoever registers it, so each repeater keeper registers for their own. Lynx-Tx never ships one.

## 11.2 How Much It Downloads

National Highways' feed cannot be asked for one area or one road: the planned list is always the whole of England, about **18 MB**, and it is not compressed. Their "changed since" filter is no help either, as every entry is marked changed each time their list is rebuilt. So Lynx-Tx splits the work:

| What | How often | Each time | A month |
|---|---|---|---|
| The planned closures (the whole of England) | Every 4 hours | About 18 MB | About 3.3 GB |
| The closures set on the signs now | Every 15 minutes | A few kB | About 140 MB |
| The page itself, rebuilt from the area kept | Every 15 minutes | Nothing | Nothing |

After each planned download, Lynx-Tx keeps only the entries in your area and rebuilds the page from them every quarter of an hour, so **Now** and **Tonight** stay right between downloads. Planned works are booked days ahead, so four hours is plenty; a closure added or cancelled at short notice can take up to four hours to show. The download is read at the lowest priority, so the encoder always comes first, and paced so it never arrives as a burst (Section 12).

If a download fails, it is tried again after half an hour, not at every look. The last good page stands for ten hours, then says the information is not available. A failed check of the signs keeps the last list for half an hour at most, then drops it: signs change too fast for an older list to be trusted.

## 11.3 Setting Up the Road Closures Card

Open the **LynxFax road closures (National Highways, England)** card.

| Setting | What it does |
|---|---|
| Keep the road closures page up to date | Turns the page on. Off takes it off air and off the index. |
| Page | Default **830**. The card refuses a number another card already uses. |
| Area | The name on the page, such as **Kent**. |
| Centre | A latitude and longitude, or a locator: the middle of the area. |
| Radius km | How far from the centre. A closure is shown if any part of it is inside. |
| Only these roads | Optional: road numbers, such as **M20 M2 M25 A282 A2 A20 A299 A249**. Blank: every National Highways road within the radius. With no centre, the roads alone decide. |
| Page every (min) | How often the page is rebuilt and the signs checked. **15**. |
| Download every (min) | How often the planned list is downloaded. **240** (4 hours). |
| All downloads kB/s | The pace of every LynxFax download, not only this one (Section 12). **250**. |
| Full closures only | Leaves out lane closures. |
| National Highways subscription key | Paste the key (Section 11.1). It is kept on the ROCK in config/nh_key, readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but National Highways. |

Press **Save**, then **Look now**. The first look takes about a minute and a quarter, at the paced rate, and the line under the buttons reports it, for example:

```
Page 830: 1 unplanned now, 5 closures and 17 lane closures in the area, of 829 National Highways records
```

Between downloads it says "from the feed kept N min ago". These areas suit the Kent repeaters:

| Repeater | Area | Centre | Radius km |
|---|---|---|---|
| GB3OO | East Kent | **51.180 1.150** | **60** |
| GB3JT | Mid Kent | **51.290 0.600** | **50** |

# 12. Downloads and the Repeater's Line

Every LynxFax download from the internet is paced: the logbook, website, wiki, weather, power cuts and road closures alike. Each comes in at no more than the rate set by **All downloads kB/s** on the road closures card: **250 kB/s** (2 Mb/s) by default, from 50 to 10,000. A refresh never arrives as a burst that could upset the streams coming in to the repeater.

Most pages are a few kilobytes to a few hundred, and finish in a second or two at any rate. The road closures' planned list is the only large one: about 75 seconds at 250 kB/s, every four hours. On a slow line, set the rate lower: at 100 kB/s (0.8 Mb/s) the planned list takes about three minutes.

Pages posted to Lynx-Tx on the ROCK itself are not paced, as they never touch the line. In all, LynxFax uses about 3.5 GB a month with every card on, almost all of it the road closures.

# 13. Your Own Pages

## 13.1 Drawing a Page

Pages are **TTI files** in `config/teletext/` on the ROCK, one file a page (`P300.tti` is page 300). Draw them in **edit.tf** ([https://edit.tf](https://edit.tf)), a teletext editor in the browser, and export them as TTI. A changed file is on air within a couple of seconds.

Other machines can send pages too:

```
curl -X POST --data-binary @P450.tti http://ROCK:8080/api/teletext/page/P450
```

To take a page off air, empty it of rows, or give it a page number you never use.

**On the index:** A page of your own goes on the index when its description (the `DE` line at the top of the TTI file) starts **Index:**, followed by the title to show. `DE,Index: Club nights` lists it as "Club nights" with its page number. The clock cracker and the Christmas card do this already. Sent through the API, it is on the index within a minute; dropped into the folder by hand, at the website card's next look (or press **Look now**).

## 13.2 A Seasonal Card

`tools/ttx_christmas.py` draws a Christmas card in teletext mosaics: a tree with a flashing star, candles and falling snow, from the repeater's callsign:

```
cd ~/lynx-tx
python3 tools/ttx_christmas.py --station GB3JT
curl -X POST --data-binary @config/seasonal/P150.tti http://127.0.0.1:8080/api/teletext/page/P150
```

Then set **First page** on the teletext card to **150**, so a set opens on the card when the viewer presses TEXT. Back to **100** in January.

> The card is written under `config/`, which updates leave alone. Before December 2026 it was written into a file the repository tracks, and a changed copy stopped the installer updating: if that happens, see the Installation Guide, Section 11.14.

## 13.3 The Clock Cracker

`tools/ttx_clock_cracker.py` makes Ceefax's engineering test page, as on the BBC video disc: rows of divide signs and solid blocks, the longest runs of ones that teletext can send. On an analogue signal they starved a weak decoder of clock edges and the page broke up. LynxFax travels as data under DVB-S2's error correction, so here it is a tribute, and a quick check that a receiver's font lines up in a clean grid. It goes on **123**, the old speaking clock (TIM on the dial):

```
cd ~/lynx-tx
python3 tools/ttx_clock_cracker.py
curl -X POST --data-binary @config/seasonal/P123.tti http://127.0.0.1:8080/api/teletext/page/P123
```

# 14. What Goes on Air

- **Public pages only:** Never a page that needs a log-in, from the website or anywhere else.
- **The site's name:** Some site owners ask that their site is never named on air, so that nobody turns up and bothers them. Respect that in every page you make, the weather towns included. Lynx-Tx refuses Paddlesworth as a weather town, and the power cuts and road closures pages keep it off air if their data ever names it.
- **Credits:** The weather, power cuts and road closures pages carry their sources' credits, as their licences ask. Leave them on.
- **Your licence:** LynxFax is part of the repeater's transmission, and the same rules apply to it as to the pictures.

# 15. If Something Goes Wrong

The Lynx-Tx log shows each card's looks, with any problems: `journalctl -u lynx-tx -f`. The weather, power cuts and road closures lines begin **[weather]**, **[powercuts]** and **[roads]**.

## 15.1 Teletext and the Index

| What you see | What to do |
|---|---|
| No teletext at all on a receiver | Check **Send teletext** is on, the receiver's teletext or TEXT key, and that the mode is DVB-S2, not ATSC 3.0. |
| A page missing from the index | The index is written by the website card: tick **Write the index** and press **Look now**. A page of your own needs `DE,Index: <title>` (Section 13.1). |
| "page NNN is a website page" (or wiki, weather, power cuts...) | Two cards want the same number. Give one of them another block. |
| A page missing on a receiver | Check that its number does not clash with another card's. A receiver that tuned in while the transmitter was restarting may need retuning. |

## 15.2 The Logbook, TropoSpot, Website, Wiki and MIC

| What you see | What to do |
|---|---|
| Page 200 does not change | Check the QRZ key and callsign on the logbook card; it changes only when a new contact is logged. |
| TropoSpot: "this logbook is GB3JT's, not GB3OO's" | The QRZ key belongs to another repeater's logbook. The account callsign and the QRZ logbook must be the same station. |
| TropoSpot: "TropoSpot not reached" | No internet at the site, or TropoSpot is down. Nothing to do: the next look sends what was missed. |
| TropoSpot: "refused the API key" | Check the key, and that the callsign is the repeater it was given to. |
| TropoSpot: a contact "held back" | The QRZ log has no locator for it, or has it on a band where the card has no input. Correct the log, or the card's **Input (MHz)**. |
| TropoSpot: the password is refused | Check the password, and that the account has been approved on TropoSpot. |
| TropoSpot card missing from the page | Restart Lynx-Tx once after updating. |
| A website page needs a log-in | It is never sent. Make it public, or leave it out. |
| "left out: 612 (no section 'Lynx DATV Receiver')" | The heading on the wiki has changed. Change the card's line to match. |
| "wiki not reached: the wiki's API was not found" | The wiki keeps its API somewhere unusual. Check the page's address, or ask its administrator where api.php is. |
| "last N screens: too long for one page" | The section runs past nine screens. Give one of its sub-sections a page of its own (Section 7.1). |
| A MIC subpage says "Not answering" | The unit's SNMP agent is off, the community is wrong, or a firewall stops UDP 161 from the ROCK. |

## 15.3 The Weather

| What you see | What to do |
|---|---|
| "that does not look like a Met Office DataHub key" | The key was not pasted whole. Copy it again from the DataHub (Section 9.1, Step 4). |
| "the Met Office refused the key (HTTP 401)" or 403 | The key is not subscribed to the Site-specific plan, or has been renewed since. Check the subscription on the DataHub. |
| "the Met Office says the day's calls are used up (HTTP 429)" | Something else is using the same key. Give Lynx-Tx a key of its own, or look less often. The allowance starts again the next day. |
| "N Met Office calls today already; waiting for tomorrow" | Lynx-Tx has reached its own limit of 330. Look less often or use fewer towns. |
| "no such place found" | Check the spelling, or give the latitude and longitude. |
| A town page says "No forecast" | That town's forecast could not be fetched on the last look; the next look usually brings it. |

## 15.4 Power Cuts

| What you see | What to do |
|---|---|
| "... refused the call (HTTP 401)" or 403 | The key is wrong, missing or revoked, for the operator named. Make a new one (Section 10.2) and paste it in. |
| "...: too many calls (HTTP 429)" | Something else is using the same key. Give each repeater its own key. |
| "...: no such dataset (HTTP 404)", "has the PowerTrack API moved?" | The operator has renamed or moved its data. Tell G8YTZ. |
| "'XX1': postcode areas and districts..." | A postcode in the list is not written as an area (CT), a district (ME13) or a run (TN23-TN30). |
| "...records have no fault id..." | The operator has changed its data format. Tell G8YTZ. |
| The page says "Power cut information is not available" | No data has come for an hour: the internet at the site, or the operator's portal. The page returns by itself when the data does. |
| **?** in the Back column | The operator has not given an estimate. It is their data, not a fault. |

## 15.5 Road Closures

| What you see | What to do |
|---|---|
| "National Highways refused the key (HTTP 401)" or 403 | Check the key, and that it is subscribed to Road and Lane Closures v2.0. |
| "National Highways: too many calls (HTTP 429)" | Something else is using the same key, or the page is set to rebuild very often. Give Lynx-Tx a key of its own. |
| "National Highways' certificate is not trusted here" | The ROCK's list of certificate authorities is too old for National Highways' newer one (Sectigo R46): `sudo apt update && sudo apt install --only-upgrade ca-certificates`. |
| "unplanned: ..." in red | The check of the signs failed this time; the planned closures are still shown. It usually clears at the next look. |
| The page says "Road information is not available" | No planned list has come for ten hours: the internet at the site, or National Highways' service. |
| A closure you know about is missing | It may be on a local road (not National Highways'), outside the radius, or added since the last download, up to four hours ago. |

# 16. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | 11 December 2026 | First edition: teletext on, page numbers and the coloured keys, the index and How to watch, the logbook, website pages, wiki pages, MIC (the Monitoring & Information Centre), your own pages and the Christmas card |
| 1.1 | 11 December 2026 | The clock cracker on P123; your own pages on the index with `DE,Index:` |
| 1.2 | 15 December 2026 | The LynxFax cards on a page of their own, reached from the buttons at the top; power cuts on page 820 from six network operators |
| 2.0 | 16 December 2026 | One guide for all of LynxFax: the Weather Guide (now Section 9) and the Power Cuts Guide (Section 10) brought in. Road closures from National Highways on page 830, with the closures set on the signs every quarter of an hour (Section 11). Every LynxFax download paced (Section 12) |
| 2.1 | 21 December 2026 | TropoSpot: the repeater's new QRZ logbook contacts on M0CKE's live map, with how often to send (Section 5.1) |
| 2.2 | 23 December 2026 | TropoSpot's repeater API: a key instead of the password, the repeater's input frequency, Preview and Send last again (Section 5.1) |
