title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: Power Cuts Guide: LynxFax Power Cuts from Your Network Operator
version: Version 1.2  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

LynxFax, Lynx-Tx's teletext service, can carry a live power cuts page for the repeater's area, from the open data of the electricity network operator that serves it. Six operators are covered (section 2), between them all of Great Britain:

- **Page 820 (you can choose another):** The power cuts now, one a line: the postcode district and its town, the customers off, when they went off, and when the operator expects supply back. The total sits underneath.
- **A second subpage when there is planned work:** The operator's planned power cuts for the next two days, with the day and the times.
- **Every page** says that not every cut is listed, gives **105**, the free national power cut number, and credits the operator.
- **The coloured keys:** Green **Previous** and yellow **Next** step to the pages on air either side of the power cuts page; red is the logbook and cyan the index.

![Page 820 on GB3JT](img/powercuts_page.jpg){5.5}

The operators refresh their data every few minutes, and Lynx-Tx looks every 15 minutes, so the page is never more than about half an hour behind. If the data cannot be fetched for an hour, the page says the information is not available, rather than showing old cuts as if they were current.

> The data is each operator's open data, published to be reused: UKPN, SSEN and SPEN under the **Creative Commons Attribution 4.0** licence (CC BY 4.0), which allows it to be broadcast as long as the operator is credited, and National Grid and Northern Powergrid under their own open data licences. Every page carries the credit.

# 2. The Network Operators

Choose the operator that serves your repeater's area on the card. Each publishes its live power cuts in its own way, and Lynx-Tx reads each as it is:

| Operator | Area | Where the data is | Key |
|---|---|---|---|
| UK Power Networks (UKPN) | London, the South East, the East of England | National Energy Outage dataset, on Huwise | Free, needed |
| National Grid Electricity Distribution | The Midlands, the South West, South Wales | Live Power Cuts, on their Connected Data portal | Free token |
| SSEN Distribution | North Scotland; central southern England (Oxford to the south coast) | PowerTrack | None: open to all |
| Northern Powergrid | The North East, Yorkshire | Live power cuts, on Huwise | Free, optional |
| SP Energy Networks (SPEN) | Central and southern Scotland, Merseyside, North Wales | Distribution Network Live Outages, on Huwise | Free |
| Electricity North West (ENWL) | North West England | Live Incidents, on Huwise | Free, needed |

**Huwise** is the platform formerly called Opendatasoft. UKPN, Northern Powergrid, SPEN and ENWL all run their open data portals on it, so getting a key is the same on all four (section 3). Their addresses still carry the old name, such as ukpowernetworks.opendatasoft.com.

Things to know about the data, whichever the operator:

- **Not every cut is listed:** Operators leave out faults affecting five customers or fewer that cannot be grouped with others, to protect the customers' privacy.
- **Places are by postcode:** Each cut comes as a list of postcodes or postcode sectors (such as **CT19 5**), not an exact spot. Lynx-Tx shows the first postcode district and its town, with **+2** when the cut reaches two more districts.
- **SPEN give no customer count,** so their cuts show **?** in the Cust column.
- **ENWL give no postcodes,** only a map point for each incident. For ENWL, set the area by **Centre** and **Radius km** instead (section 6); the town shown is the one nearest the point.
- **Northern Powergrid** keep a planned job listed for a while after it is done. Lynx-Tx goes by their own message ("The scheduled work has now been completed") to take it off the page.

# 3. Getting an Account and API Key

Keys are free and take about five minutes. SSEN need none: skip this section.

## 3.1 UKPN, Northern Powergrid, SPEN and ENWL (Huwise)

The same steps on each operator's portal: [ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com), [northernpowergrid.opendatasoft.com](https://northernpowergrid.opendatasoft.com), [spenergynetworks.opendatasoft.com](https://spenergynetworks.opendatasoft.com) or [electricitynorthwest.opendatasoft.com](https://electricitynorthwest.opendatasoft.com). The UKPN portal is shown.

- **Step 1:** Go to [https://ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com) and **Sign up** for an account. Confirm your email address when asked.
- **Step 2:** Sign in, open the menu under your name at the top right, and choose **Portal Settings** (or go straight to [https://ukpowernetworks.opendatasoft.com/account/api-keys/](https://ukpowernetworks.opendatasoft.com/account/api-keys/)).
- **Step 3:** Open the **API keys** tab and press **Generate a new API key**.
- **Step 4:** Give it a label that says where it is used, such as **LynxFax GB3OO**. The permission **Browse all datasets** is all it needs: it reads open data and can change nothing.
- **Step 5:** Copy the key with the clipboard button beside it.

## 3.2 National Grid Electricity Distribution

- **Step 1:** Register at [https://connecteddata.nationalgrid.co.uk](https://connecteddata.nationalgrid.co.uk) and sign in.
- **Step 2:** Open your user profile and its **API Tokens** tab, and create a token labelled for the repeater.
- **Step 3:** Copy the token straight away: it is shown only once.

> Make a key for each repeater, labelled with its callsign. If one ever leaks, you can revoke it without taking the other repeater's page off air. Never paste a key into an email, a chat or a forum post.

# 4. The Allowance

Lynx-Tx makes one call each look: every 15 minutes is **96 calls a day** (National Grid's table can take a call or two more on a very bad day). That is far inside every operator's allowance: UKPN's portal, for example, shows **100,000 calls a day** under **Quotas** for a signed-in account. Looking more often gains little, as the operators refresh their data every few minutes.

The town names come from **postcodes.io**, which needs no key. Lynx-Tx remembers each district's town, so it asks once per district, not once per look.

# 5. Setting Up the Power Cuts Card

Press **Update** on the Lynx-Tx page first. Then press **LynxFax** in the row of buttons at the top of the page, and open the **LynxFax power cuts** card, the last on the page.

| Setting | What it does |
|---|---|
| Keep the power cuts page up to date | Turns the page on. Off takes it off air and off the index. |
| Network operator | The operator that serves your area (section 2). Each operator's key is kept separately, so changing operator loses nothing. |
| Page | The page number. Default **820**. It must not be one another card already uses: the card refuses a clash. |
| Area | The name on the page, such as **Kent** or **East Kent**. |
| Postcodes | The area, as postcode areas and districts (section 6). This is what decides which cuts are shown. |
| Centre (optional) | A latitude and longitude, or a locator. **Leave it empty** when the postcodes are filled in (section 6). |
| Radius km | Only used with a centre. |
| Every (min) | How often Lynx-Tx looks. **15** is right for every operator. |
| API key or token | Paste the key for the chosen operator (section 3); the label says which. SSEN need none. Each is kept on the ROCK in a file of its own under config/ (ukpn_key, nged_key, npg_key, spen_key, enwl_key), readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but that operator. |

Press **Save**. The first look follows straight away, and the line under the buttons reports it, for example:

```
Page 820: 2 cuts now (15 customers), 0 planned, of 55 UKPN records
```

**Look now** looks at once. **Forget key** removes the key from the ROCK.

The **East Kent** and **Mid Kent** links fill in example areas.

# 6. Choosing the Postcodes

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

# 7. Reading the Page

| Column | What it shows |
|---|---|
| Area | The first postcode district and its town (**CT19 Folkestone**), with **+1**, **+2** when the cut reaches more districts. A planned cut already under way shows in cyan. |
| Cust | The customers the operator has confirmed off now. **?** where the operator does not say (SPEN). |
| Off | When the cut began: the time today, or the day (**Mon**) if it began before today. |
| Back | When the operator expects supply to be back. **?** means they have not given an estimate yet, or the estimate has passed. |

A cut is over when the operator says so, not when a restoration time appears: UKPN, for example, give a restoration time when the first customers are back, while others may still be off. So a cut stays on the page until the operator marks it complete, and leaves the page when nobody is still off.

**Planned work** (the second subpage) lists the operator's planned cuts starting in the next two days, with the day, the start and end times, and the customers affected.

The repeater site is never named on air. If the operator's postcodes point to a place the site owners have asked not to be named, the page shows the postcode district and the nearest town instead.

# 8. The Index and the Keys

The power cuts page puts itself on the index (page 100) as **Power cuts:** followed by the area, whenever the website card writes the index. Turn it off and it leaves the index straight away.

Green **Previous** and yellow **Next** follow the pages actually on air, going round at the ends: on GB3JT, back to the last weather page and on to the index.

# 9. If Something Goes Wrong

| What you see | What to do |
|---|---|
| "... refused the call (HTTP 401)" or 403 | The key is wrong, missing or revoked, for the operator named. Make a new one (section 3) and paste it in. |
| "...: too many calls (HTTP 429)" | Something else is using the same key. Give each repeater its own key. |
| "...: no such dataset (HTTP 404)", "has the PowerTrack API moved?" | The operator has renamed or moved its data. Tell G8YTZ. |
| "'XX1': postcode areas and districts..." | A postcode in the list is not written as an area (CT), a district (ME13) or a run (TN23-TN30). |
| "...records have no fault id..." | The operator has changed its data format. Tell G8YTZ. |
| The page says "Power cut information is not available" | No data has come for an hour: the internet at the site, or the operator's portal. The page returns by itself when the data does. |
| **?** in the Back column | The operator has not given an estimate. It is their data, not a fault. |
| The page is missing on a receiver | Check that LynxFax teletext is on, and that the page number does not clash with another card's. A receiver that tuned in while the transmitter was restarting may need retuning. |

The Lynx-Tx log shows any problem with a look, on lines beginning **[powercuts]**: `journalctl -u lynx-tx -f`.

# 10. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | 15 December 2026 | First edition |
| 1.1 | 15 December 2026 | Five network operators: UK Power Networks, National Grid Electricity Distribution, SSEN, Northern Powergrid and SP Energy Networks (sections 2 and 3) |
| 1.2 | 15 December 2026 | Electricity North West, the sixth: live incidents on Huwise, area by centre and radius as they give no postcodes (sections 2, 3 and 6) |
