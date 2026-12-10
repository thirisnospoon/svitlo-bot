# Svitlo

[![CI](https://github.com/thirisnospoon/svitlo-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/thirisnospoon/svitlo-bot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-26A5E4?logo=telegram&logoColor=white)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20NC%201.0-orange)](LICENSE.md)

Telegram bot that shows power outage schedules in Ukraine. You give it your street address, it
finds your outage queue and keeps a schedule card for today and tomorrow up to date in the chat,
with a reminder before the power goes off. Works for Kyiv, Kyiv region, Dnipro and Odesa.

Live instance: [@kyiv_electro_bot](https://t.me/kyiv_electro_bot) (interface in Ukrainian).

<p align="center">
  <img src="docs/schedule-card.png" alt="Schedule card" width="340">
</p>

## Background

During scheduled blackouts the same information is spread across the YASNO app, the DTEK website
and a dozen Telegram channels reposting screenshots. Schedules change several times a day, the
sources don't always agree, and it's not obvious which queue a building belongs to. I wanted one
message in Telegram that just tells me when the lights go out at home.

## Features

- Address search that tolerates typos and Russian spelling (`лобановского 33` finds
  `просп. Лобановського Валерія, 33`), with an OpenStreetMap preview to confirm the building.
- Schedule card rendered as an image: a bar for each half of the day, the outage windows and a
  "now" marker. The open card refreshes every minute, silently.
- YASNO and DTEK data merged into one timeline. The most recently published schedule wins, a
  source that hasn't updated yet is ignored, and slots where fresh sources disagree are shown as
  "possible".
- Reminders before outages and when power returns, alerts when tomorrow's schedule appears or
  changes, emergency outages, a morning digest, quiet hours at night.
- No clutter in the chat. An alert replaces the schedule card at the bottom of the chat with a
  short caption and a countdown, older bot messages are deleted, and repeated alerts are merged.
- A pinned status line ("power on until 18:00") that is only edited when the state changes.
- Up to five saved addresses per user.

## Coverage

| Region | Schedule sources | Lookup by address |
|---|---|---|
| Kyiv | YASNO, DTEK | yes |
| Kyiv region | DTEK | no, queue is chosen manually |
| Dnipro region (DTEK) | YASNO, DTEK | yes, with settlement |
| Dnipro region (CEK) | YASNO | yes |
| Odesa region | DTEK | no, queue is chosen manually |

DTEK schedules come from the community-maintained
[Outage Data UA](https://github.com/uapowerguardkit/outage-data-ua) dataset, YASNO schedules and
the street directory from YASNO's public API.

## How it works

```mermaid
flowchart LR
    Y[YASNO API] --> E
    O[Outage Data UA] --> E
    E[Engine: poll and merge] --> S[(SQLite)]
    E --> J[Scheduler]
    A[Street index and search] --> H[Handlers]
    H --> U[Chat panel]
    J --> U
    C[Card renderer] --> U
    U --> T((Telegram))
```

`engine.py` and `merge.py` poll the sources and reconcile them into a half-hour timeline per
queue, deciding by publication time which one to trust.

`addrdb.py` and `search.py` hold a local copy of the YASNO street directory. The API returns at
most 20 results per query, so the directory is crawled by prefix and refreshed weekly. Duplicate
records of the same street are grouped, and street IDs are checked against YASNO again when a user
picks a street, because YASNO occasionally renumbers the whole directory.

`chart.py` draws the card with Pillow. `ui.py` keeps one message per chat that is edited in place
and moved to the bottom when an alert fires; it also re-posts the card before Telegram's 48-hour
limit on deleting bot messages runs out. `jobs.py` runs reminders, digests, the pinned status and
the per-minute refresh from a single tick.

## Running it

With Docker:

```bash
git clone https://github.com/thirisnospoon/svitlo-bot.git
cd svitlo-bot
cp .env.example .env        # set BOT_TOKEN
docker compose up -d --build
docker compose logs -f
```

Everything the bot stores goes to `./data`: the SQLite database, the street index and cached map
tiles. The compose file limits the container to 512 MB of memory and rotates logs.

Without Docker:

```bash
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
python -m bot
```

On first start the Kyiv street index is built in the background, which takes a few minutes. To
build it up front run `python -m bot.harvest kyiv`.

Telegram delivers updates to only one poller per token, so don't run a local copy with the token
of a deployed bot.

There is also a small CLI that prints what the bot would show, without Telegram:

```bash
python -m bot.demo                          # source status and queue 1.1 in Kyiv
python -m bot.demo kyiv-region 3.2          # a specific queue
python -m bot.demo --address "Хрещатик 22"  # resolve an address and print the schedule
```

## Configuration

| Variable | Default | |
|---|---|---|
| `BOT_TOKEN` | | Token from [@BotFather](https://t.me/BotFather), required |
| `ADMIN_IDS` | | Comma-separated Telegram user IDs that can use `/stats` |
| `DB_PATH` | `data/svitlo.sqlite3` | Database location |
| `REFRESH_SECONDS` | `120` | Source polling interval, at least 60 |
| `TICK_SECONDS` | `20` | Scheduler resolution |
| `LOG_LEVEL` | `INFO` | |

## Commands

`/start` main menu, `/today` and `/tomorrow` schedule for the primary address, `/addresses` saved
addresses, `/settings` reminders and quiet hours, `/help`, and `/stats` for admins.

## Development

```bash
pip install -r requirements-dev.txt
pytest -q
ruff check .
```

The flow tests run the real aiogram dispatcher against a fake Telegram session and fake data
sources, so onboarding, address search, reminders and message cleanup are all covered offline.

```
bot/
  __main__.py      entry point
  engine.py        source polling and caching
  merge.py         source reconciliation
  sources/         YASNO and Outage Data UA clients
  addrdb.py        street index and crawler
  search.py        street and house matching
  address_flow.py  address dialog
  handlers.py      commands and callbacks
  ui.py            chat panel and alerts
  jobs.py          scheduler
  chart.py         card renderer
  render.py        message texts
  geo.py           Nominatim geocoding
  staticmap.py     map previews
  store.py         SQLite storage
```

## Notes on data

Sources are polled at a modest interval and cached. Sites protected against automated access are
not scraped. Geocoding goes through [Nominatim](https://nominatim.org/) at no more than one
request per second with results cached; map tiles are from OpenStreetMap, © OpenStreetMap
contributors.

This project is not affiliated with YASNO, DTEK or any energy company. Schedules are shown as
published; follow official announcements.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md). You can use, modify and share the code for personal,
educational and other noncommercial purposes. Commercial use, including selling it or running it
as a paid service, requires a separate license. Open an
[issue](https://github.com/thirisnospoon/svitlo-bot/issues) if you're interested.
