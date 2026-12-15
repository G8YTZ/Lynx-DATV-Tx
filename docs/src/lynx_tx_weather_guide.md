title: Lynx
subtitle: DATV Transmitter (Lynx-Tx)
tagline: Weather Guide: LynxFax Weather from the Met Office
version: Version 1.2  ·  G8YTZ / EI3IOB  ·  December 2026

# 1. Overview

LynxFax, Lynx-Tx's teletext service, can carry a full weather service from the Met Office, in the style of Ceefax:

- **The area page (800):** Today and tomorrow, alternating every 15 seconds, one town a line: the weather, the high, the low and the chance of rain, coloured as Ceefax did (yellow for sun, green for rain, cyan for snow, magenta for thunder). Below them, each town's page number.
- **A page for each town (801, 802...):** The next 24 hours in three-hour steps (weather, temperature, chance of rain, wind in mph with gusts when they are strong), then the next five days.
- **The yellow key:** Every LynxFax page whose yellow key is spare (the logbook, how to watch) gets **Weather** on yellow. On the index, yellow is **Weather** too, as a shortcut. Inside the weather pages, yellow steps on to the next town (**Next town**), green back to the one before (**Prev town**, the first town's going back to the area page), and cyan goes back to the area page.

![The area page, 800, on GB3JT](img/weather_area_page.jpg){5.5}

![A town's next 24 hours](img/weather_town_page.jpg){5.5}

The forecasts come from the Met Office's **Weather DataHub**. Each repeater keeper needs their own free account and API key: this guide shows how to get one, and how to keep inside its free allowance.

> The Met Office's licence allows its forecasts to be published and transmitted. Every page carries the credit "Contains Met Office data, (C) Crown copyright", as the licence asks.

# 2. Getting a Met Office Account and API Key

The key is free. It takes about five minutes.

- **Step 1:** Go to [https://datahub.metoffice.gov.uk](https://datahub.metoffice.gov.uk) and **Register** for an account. Confirm your email address when asked.
- **Step 2:** Sign in and choose the **Site-specific** forecast product (the **Global Spot** forecasts for a point on the map).
- **Step 3:** Choose the **free** plan and **Subscribe**. No payment details are needed for the free plan.
- **Step 4:** Your API key is shown once you have subscribed. If you need it again later, it is under **Manage**, **API details** for that subscription (where it can also be renewed).
- **Step 5:** Copy the whole key. It is long: several hundred characters, sometimes over a thousand. Copy all of it.

> Use a key for Lynx-Tx alone. If you also use the Met Office in Home Assistant, give Home Assistant its own account and key: it updates every 15 minutes and uses most of a free key's allowance on its own. Sharing one key, both run out late in the day.

# 3. The Free Allowance

The free Site-specific plan allows **360 calls a day**, counted per key.

Every town costs **two calls** each time Lynx-Tx looks: one for the daily forecast and one for the three-hourly forecast. The area page (800) is made from those same answers and costs nothing extra. So each town page is its own update, and the calls a day are:

**towns × 2 × looks a day**

| Every | Looks a day | 4 towns | 8 towns | 10 towns |
|---|---|---|---|---|
| 1 hour (60 min) | 24 | 192 | 384 (over) | 480 (over) |
| 2 hours (120 min) | 12 | 96 | 192 | 240 |
| 4 hours (240 min) | 6 | 48 | 96 | 120 |
| 6 hours (360 min) | 4 | 32 | 64 | 80 |

**We recommend every 4 hours (240 minutes).** The Met Office's forecasts change slowly after the first few hours, so more often gains little, and four-hourly leaves plenty of the allowance spare: eight towns use 96 calls a day of the 360.

Lynx-Tx counts its own calls and stops for the day at 330, so it never runs the key out by itself. It cannot see calls made by anything else with the same key, which is why the key should be Lynx-Tx's own.

# 4. Setting Up the Weather Card

Press **Update** on the Lynx-Tx page first. Then press **LynxFax** in the row of buttons at the top of the page, and open the **LynxFax weather (Met Office forecasts)** card.

| Setting | What it does |
|---|---|
| Keep the weather pages up to date | Turns the weather on. Off takes the weather pages off air and gives the yellow keys back. |
| First page | The area page; the towns follow it (801, 802...). Default 800. It must not be a page your website card already uses. |
| Area | The name on the area page, such as **Mid Kent** or **East Kent**. |
| Locator | The repeater's locator, such as **JO01HH**. Used to pick the right town when several share a name, and for a single local page when no towns are given. |
| Every (min) | How often Lynx-Tx looks. **240** is recommended (section 3). |
| Towns | One a line, in the order you want them. A name alone is enough: Lynx-Tx finds it (section 5). Or give a name, latitude and longitude: **Dover 51.126 1.313**. |
| Met Office DataHub API key | Paste the whole key. It is kept on the ROCK in config/metoffice_key, readable by the Lynx-Tx user only, hidden behind dots unless you press the eye, and sent nowhere but the Met Office. |

![The weather card](img/weather_card.jpg){6.0}

Press **Save**. It shows **Saving...** while Lynx-Tx looks up the towns, then **Saved** in green. The first look follows straight away, and the line under the buttons reports it, for example:

```
8 towns, pages 800 to 808, 9 sent, 16 Met Office calls today
```

**Look now** fetches the forecasts at once (it costs the same calls as a normal look). **Forget key** removes the key from the ROCK and turns the weather off.

The **East Kent** and **Mid Kent** links above the towns fill in the area and towns used by GB3OO and GB3JT, as examples.

# 5. Choosing the Towns

- **Names are enough.** When you save, Lynx-Tx looks each name up in the Ordnance Survey's open list of places (through postcodes.io) and writes the latitude and longitude into the card, so you can see what it found.
- **Several places with one name:** Lynx-Tx takes the one nearest your locator. Leeds near Maidstone is found for a Kent repeater, never Leeds in Yorkshire. Check the coordinates after saving.
- **Outside the UK,** or for a place the lookup does not know, give the latitude and longitude yourself.
- **No towns at all:** With just a locator, Lynx-Tx gives a single local forecast for the middle of that square.
- **Short names read best.** The area page has room for 10 letters of each name, a town page's heading for 16. **Tunbridge Wells** fits a town page; **Royal Tunbridge Wells** does not.
- **How many:** Eight fit the area page with every town's page number listed under them; ten at most. Each one costs two calls a look (section 3).

> Never name the repeater's own site on air if the site owners have asked you not to. Lynx-Tx refuses a town called Paddlesworth for GB3OO's sake; choose your towns with the same care.

# 6. The Index Page

With the **LynxFax website** card writing the index (page 100), the index lists the weather automatically, as **Weather:** followed by the area. Turn the weather off and it leaves the index at the website card's next look.

# 7. If Something Goes Wrong

| What you see | What to do |
|---|---|
| "that does not look like a Met Office DataHub key" | The key was not pasted whole. Copy it again from the DataHub (section 2, Step 4). |
| "the Met Office refused the key (HTTP 401)" or 403 | The key is not subscribed to the Site-specific plan, or has been renewed since. Check the subscription on the DataHub. |
| "the Met Office says the day's calls are used up (HTTP 429)" | Something else is using the same key. Give Lynx-Tx a key of its own, or look less often. The allowance starts again the next day. |
| "N Met Office calls today already; waiting for tomorrow" | Lynx-Tx has reached its own limit of 330. Look less often or use fewer towns. |
| "no such place found" | Check the spelling, or give the latitude and longitude. |
| A town page says "No forecast" | That town's forecast could not be fetched on the last look; the next look usually brings it. |
| Weather pages missing on a receiver | Check that **LynxFax** teletext is on in the Teletext card, and that the weather's pages do not clash with a website page. |

The Lynx-Tx log shows any problem with a look, on lines beginning **[weather]**.

# 8. Document Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | December 2026 | First edition |
| 1.1 | 11 December 2026 | Green steps back through the towns (Prev town); the coloured-key labels centred; Weather on the index's yellow as a shortcut; the LynxFax Guide covers the other pages |
| 1.2 | 15 December 2026 | The weather card is on the LynxFax page, reached from the buttons at the top |
