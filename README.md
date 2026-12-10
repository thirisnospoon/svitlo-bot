<div align="center">

<img src="docs/schedule-card.png" alt="Svitlo schedule card" width="360" align="right">

# Svitlo ⚡

**Power outage schedules for Ukraine, right in Telegram.**

Find your outage queue by street address, see today's and tomorrow's schedule as a clean card,
and get a heads-up before the lights go out — for Kyiv, Kyiv region, Dnipro and Odesa.

[![CI](https://github.com/thirisnospoon/svitlo-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/thirisnospoon/svitlo-bot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-26A5E4?logo=telegram&logoColor=white)
![Docker](https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20NC%201.0-orange)](LICENSE.md)

[**Try it → @kyiv_electro_bot**](https://t.me/kyiv_electro_bot)

</div>

<br clear="right">

---

## Why

During scheduled blackouts people juggle several sources: the YASNO app, the DTEK website, Telegram
channels that repost screenshots, and group chats arguing about which one is right. Schedules change
several times a day, and the queue number for a given building is not obvious.

Svitlo puts all of that into one chat message that keeps itself up to date.

## Features

- **Address lookup.** Type a street and house number the way you would say it — `хрещатик 22`,
  `лобановского 33`, typos and Russian spelling included. The bot finds the building, shows it on an
  OpenStreetMap preview and resolves the outage queue automatically.
- **Live schedule card.** Today and tomorrow are rendered as a minimal, phone-friendly image: a
  12-hour bar per half of the day, a list of outage windows, and a "now" marker. The open card
  refreshes itself every minute without notifications.
- **Smart source merging.** YASNO and DTEK data are combined: the freshest schedule wins, a source
  that lags behind is ignored, and half-hours where fresh sources disagree are marked as *possible*.
- **Reminders that don't spam.** A notification *is* the schedule card, moved to the bottom of the
  chat with a short caption and a live countdown ("power off in 25 min"). Older messages are
  deleted, repeated alerts are merged, and the chat always ends with one up-to-date card.
- **Pinned status.** A pinned line such as `🟢 Power on until 18:00` that is edited in place only
  when the state actually changes.
- **Up to five addresses.** Home, work, parents — each with its own queue, label and alerts.
- **Quiet hours, morning digest, change alerts** for tomorrow's schedule and emergency outages.
- **Zero-maintenance hosting.** One small container, SQLite storage, bounded memory and log size.

## Coverage

| Region | Schedule sources | Address → queue lookup |
|---|---|---|
| Kyiv | YASNO, DTEK | ✅ |
| Kyiv region | DTEK | Manual queue selection |
| Dnipro region (DTEK) | YASNO, DTEK | ✅ (with settlement) |
| Dnipro region (CEK) | YASNO | ✅ |
| Odesa region | DTEK | Manual queue selection |

DTEK data comes from the community-maintained
[Outage Data UA](https://github.com/uapowerguardkit/outage-data-ua) dataset.
YASNO data comes from YASNO's public schedule API.

## How it works

```mermaid
flowchart LR
    Y[YASNO API] --> E
    O[Outage Data UA] --> E
    E[Engine<br/>poll + merge] --> S[(SQLite)]
    E --> J[Scheduler<br/>reminders, status]
    A[Address index<br/>+ fuzzy search] --> H
    H[Handlers<br/>aiogram FSM] --> U[UI layer<br/>one live card]
    J --> U
    U --> T((Telegram))
    C[Chart renderer<br/>Pillow] --> U
```

- **`bot/engine.py`, `bot/merge.py`** — poll every source on an interval and merge them into one
  half-hour timeline per queue. Conflicts and stale data are resolved by publication time.
- **`bot/addrdb.py`, `bot/search.py`** — a local street index built from the YASNO directory (the
  API caps results at 20, so it is crawled by prefix) with clustering of duplicate street records
  and typo-tolerant ranking. Street IDs are re-validated on selection, so upstream renumbering does
  not break lookups.
- **`bot/chart.py`** — renders the schedule card with Pillow at 2× supersampling.
- **`bot/ui.py`** — keeps a single "panel" message per chat: edits in place, re-posts it to the
  bottom when an alert fires, and cleans up older messages before Telegram's 48-hour delete window
  closes.
- **`bot/jobs.py`** — a one-tick scheduler for reminders, morning digests, pinned status and the
  minute-by-minute card refresh.

## Quick start

### Docker (recommended)

```bash
git clone https://github.com/thirisnospoon/svitlo-bot.git
cd svitlo-bot
cp .env.example .env        # put your BOT_TOKEN from @BotFather here
docker compose up -d --build
docker compose logs -f
```

Data lives in `./data` (SQLite database, street index, map tile cache). The container is limited
to 512 MB RAM and half a CPU, and logs rotate at 3 × 10 MB.

### Local

```bash
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
python -m bot
```

On first start the bot builds the Kyiv street index in the background (a few minutes). You can
also build it ahead of time with `python -m bot.harvest kyiv`.

> [!IMPORTANT]
> Telegram delivers updates to one poller per token. Don't run a local copy with the same token
> as a deployed one.

### Try it without Telegram

```bash
python -m bot.demo                          # source status and queue 1.1 in Kyiv
python -m bot.demo kyiv-region 3.2          # a specific queue
python -m bot.demo --address "Хрещатик 22"  # resolve an address and print the schedule
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | — | Bot token from [@BotFather](https://t.me/BotFather). Required. |
| `ADMIN_IDS` | — | Comma-separated Telegram user IDs allowed to use `/stats`. |
| `DB_PATH` | `data/svitlo.sqlite3` | SQLite database location. |
| `REFRESH_SECONDS` | `120` | How often schedule sources are polled (minimum 60). |
| `TICK_SECONDS` | `20` | Scheduler resolution for reminders and status updates. |
| `LOG_LEVEL` | `INFO` | Standard Python logging level. |

## Bot commands

| Command | |
|---|---|
| `/start` | Main menu |
| `/today`, `/tomorrow` | Schedule card for the primary address |
| `/addresses` | Manage saved addresses |
| `/settings` | Reminder lead time, quiet hours, morning digest |
| `/help` | How it works |
| `/stats` | Usage statistics (admins only) |

The bot's interface is in Ukrainian.

## Development

```bash
pip install -r requirements-dev.txt
pytest -q
ruff check .
```

The test suite drives the real aiogram dispatcher against a fake Telegram session and fake data
sources, so full user flows — onboarding, address search, reminders, card refresh, cleanup — run
offline in a few seconds.

```
bot/
├── __main__.py       entry point, wiring
├── engine.py         polling and caching of schedule sources
├── merge.py          source reconciliation
├── sources/          YASNO and Outage Data UA clients
├── addrdb.py         local street index and crawler
├── search.py         fuzzy street / house matching
├── address_flow.py   address onboarding dialog
├── handlers.py       commands and callbacks
├── ui.py             single-panel chat model, alerts
├── jobs.py           scheduler
├── chart.py          schedule card renderer
├── render.py         message texts
├── geo.py            Nominatim geocoding with cache
├── staticmap.py      OSM static map previews
└── store.py          SQLite persistence
```

## Data sources and fair use

- Schedules are fetched on a modest interval and cached; nothing is scraped from sites that ask
  automated clients not to.
- Geocoding uses [OpenStreetMap Nominatim](https://nominatim.org/) within its usage policy
  (≤ 1 request per second, results cached). Map tiles © OpenStreetMap contributors.
- This project is not affiliated with YASNO, DTEK or any energy company. Schedules are shown as
  published; always follow official announcements.

## License

Svitlo is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE.md).

You are free to read, run, modify and share it for personal, educational, research and other
**noncommercial** purposes. Selling it, offering it as a paid service, or using it in a commercial
product is **not** permitted without a separate commercial license — reach out via
[GitHub issues](https://github.com/thirisnospoon/svitlo-bot/issues) if you are interested.

<div align="center">
<sub>Made in Kyiv, between blackouts. Слава Україні 🇺🇦</sub>
</div>
