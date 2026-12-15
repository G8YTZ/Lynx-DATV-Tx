title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: Power Cuts Guide: LynxFax Power Cuts from UK Power Networks
version: Version 1.0  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

LynxFax, Lynx-Tx's teletext service, can carry a live power cuts page for the repeater's area, from UK Power Networks (UKPN), the electricity network for London, the South East and the East of England:

- **Page 820 (you can choose another):** The power cuts now, one a line: the postcode district and its town, the customers off, when they went off, and when UKPN expect supply back. The total sits underneath.
- **A second subpage when there is planned work:** UKPN's planned power cuts for the next two days, with the day and the times.
- **Every page** says that not every cut is listed, gives **105**, the free national power cut number, and credits UKPN.
- **The coloured keys:** Green **Previous** and yellow **Next** step to the pages on air either side of the power cuts page; red is the logbook and cyan the index.

![Page 820 on GB3JT](img/powercuts_page.jpg){5.5}

UKPN refresh the data every 15 minutes, and Lynx-Tx looks every 15 minutes, so the page is never more than about half an hour behind. If the data cannot be fetched for an hour, the page says the information is not available, rather than showing old cuts as if they were current.

> The data is UKPN's open data, published under the **Creative Commons Attribution 4.0** licence (CC BY 4.0), which allows it to be broadcast as long as UKPN are credited. Every page carries the credit.

# 2. Where the Data Comes From

The page uses UKPN's **National Energy Outage API** dataset: near real-time data from their network control system, planned and unplanned cuts, in the national format set by the Energy Networks Association. Other network operators publish the same kind of data, so the page could follow them in future.

UKPN's open data portal is run on **Huwise** (formerly Opendatasoft), at [https://ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com). The address still carries the old name.

Two things to know about the data:

- **Not every cut is listed:** UKPN leave out faults affecting five customers or fewer that cannot be grouped with others, to protect the customers' privacy.
- **Places are by postcode:** UKPN give each cut as a list of postcode sectors (such as **CT19 5**), not an exact spot. Lynx-Tx shows the first postcode district and its town, with **+2** when the cut reaches two more districts.

# 3. Getting a UKPN Account and API Key

The key is free. It takes about five minutes.

- **Step 1:** Go to [https://ukpowernetworks.opendatasoft.com](https://ukpowernetworks.opendatasoft.com) and **Sign up** for an account. Confirm your email address when asked.
- **Step 2:** Sign in, open the menu under your name at the top right, and choose **Portal Settings** (or go straight to [https://ukpowernetworks.opendatasoft.com/account/api-keys/](https://ukpowernetworks.opendatasoft.com/account/api-keys/)).
- **Step 3:** Open the **API keys** tab and press **Generate a new API key**.
- **Step 4:** Give it a label that says where it is used, such as **LynxFax GB3OO**. The permission **Browse all datasets** is all it needs: it reads open data and can change nothing.
- **Step 5:** Copy the key with the clipboard button beside it.

> Make a key for each repeater, labelled with its callsign. If one ever leaks, you can revoke it without taking the other repeater's page off air. Never paste a key into an email, a chat or a forum post.

# 4. The Allowance

The portal's **Quotas** tab shows the allowance: **100,000 calls a day** for a signed-in account. Lynx-Tx makes one call each look: every 15 minutes is **96 calls a day**, about a thousandth of the allowance. Looking more often gains nothing, as UKPN only refresh the data every 15 minutes.

The town names come from **postcodes.io**, which needs no key. Lynx-Tx remembers each district's town, so it asks once per district, not once per look.

# 5. Setting Up the Power Cuts Card

Press **Update** on the Lynx-Tx page first. Then press **LynxFax** in the row of buttons at the top of the page, and open the **LynxFax power cuts (UK Power Networks)** card, the last on the page.

| Setting | What it does |
|---|---|
| Keep the power cuts page up to date | Turns the page on. Off takes it off air and off the index. |
| Page | The page number. Default **820**. It must not be one another card already uses: the card refuses a clash. |
| Area | The name on the page, such as **Kent** or **East Kent**. |
| Postcodes | The area, as postcode areas and districts (section 6). This is what decides which cuts are shown. |
| Centre (optional) | A latitude and longitude, or a locator. **Leave it empty** when the postcodes are filled in (section 6). |
| Radius km | Only used with a centre. |
| Every (min) | How often Lynx-Tx looks. **15** matches UKPN's own refresh. |
| UKPN open data API key | Paste the key (section 3). It is kept on the ROCK in config/ukpn_key, readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but UKPN. |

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

UKPN's data covers far more than one repeater's area (all of London, the South East and the East of England), so the postcodes are what keep the page local. These are the lists used on the Kent repeaters:

| Area | Postcodes |
|---|---|
| Kent (GB3OO, GB3JT) | **CT ME TN1-TN4 TN8-TN18 TN23-TN30 DA1-DA4 DA9-DA13 BR** |
| East Kent | **CT TN23-TN29** |
| Mid Kent (about 30 km round Detling) | **ME TN1-TN2 TN4 TN9-TN15 TN17-TN18 TN23-TN24 TN26-TN27 TN30** |

Postcodes do not follow county boundaries exactly. In the Kent list, TN3 and TN18 reach a little into East Sussex and TN16 takes in Biggin Hill; DA5 to DA8 and DA14 to DA18 are left out as they are in London (Bexley). **BR** is the London Borough of Bromley, historically Kent: leave it out if you would rather not have it.

> **The centre is not needed.** It only catches a cut that UKPN have not yet given a postcode (shown as "To Be Confirmed" in their data), and only when they give that cut a map point, which they rarely do. A circle round the area would also pull in places the postcodes deliberately leave out. With the postcodes filled in, leave the centre empty: a new cut appears as soon as UKPN add its postcodes, usually within a look or two.

# 7. Reading the Page

| Column | What it shows |
|---|---|
| Area | The first postcode district and its town (**CT19 Folkestone**), with **+1**, **+2** when the cut reaches more districts. A planned cut already under way shows in cyan. |
| Cust | The customers UKPN have confirmed off now. |
| Off | When the cut began: the time today, or the day (**Mon**) if it began before today. |
| Back | When UKPN expect supply to be back. **?** means they have not given an estimate yet, or the estimate has passed. |

UKPN mark a cut finished by its status, not by a restoration time: they give a restoration time when the first customers are back, while others may still be off. So a cut stays on the page until UKPN say it is complete, and leaves the page when nobody is still off.

**Planned work** (the second subpage) lists UKPN's planned cuts starting in the next two days, with the day, the start and end times, and the customers affected.

The repeater site is never named on air. If UKPN's postcodes point to a place the site owners have asked not to be named, the page shows the postcode district and the nearest town instead.

# 8. The Index and the Keys

The power cuts page puts itself on the index (page 100) as **Power cuts:** followed by the area, whenever the website card writes the index. Turn it off and it leaves the index straight away.

Green **Previous** and yellow **Next** follow the pages actually on air, going round at the ends: on GB3JT, back to the last weather page and on to the index.

# 9. If Something Goes Wrong

| What you see | What to do |
|---|---|
| "UKPN refused the call (HTTP 401)" or 403 | The key is wrong, or has been revoked. Make a new one (section 3) and paste it in. |
| "UKPN: too many calls (HTTP 429)" | Something else is using the same key. Give each repeater its own key. |
| "UKPN: no such dataset (HTTP 404)" | UKPN have renamed the dataset. Tell G8YTZ. |
| "'XX1': postcode areas and districts..." | A postcode in the list is not written as an area (CT), a district (ME13) or a run (TN23-TN30). |
| "UKPN's records have no fault id..." | UKPN have changed their data format. Tell G8YTZ. |
| The page says "Power cut information is not available" | No data has come for an hour: the internet at the site, or UKPN's portal. The page returns by itself when the data does. |
| **?** in the Back column | UKPN have not given an estimate. It is their data, not a fault. |
| The page is missing on a receiver | Check that LynxFax teletext is on, and that the page number does not clash with another card's. A receiver that tuned in while the transmitter was restarting may need retuning. |

The Lynx-Tx log shows any problem with a look, on lines beginning **[powercuts]**: `journalctl -u lynx-tx -f`.

# 10. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | 15 December 2026 | First edition |
