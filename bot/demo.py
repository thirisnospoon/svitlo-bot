"""Local check without Telegram: fetches live data and prints what a user would see.

Examples:
    python -m bot.demo                         # source status and group 1.1 in Kyiv
    python -m bot.demo kyiv-region 3.2         # a specific group
    python -m bot.demo --address "Хрещатик 22" # look up the group by address (Kyiv) and show its schedule
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import datetime, timedelta
from html import unescape

from .config import TZ
from .engine import Engine
from .regions import REGIONS
from .render import day_view, pinned_text, sources_view
from .sources import YasnoAddresses
from .sources.http import make_session
from .store import Address, User


def plain(html: str) -> str:
    return unescape(re.sub(r"</?(b|i|s|code)>", "", html))


def fake_user() -> User:
    now = datetime.now(TZ).isoformat()
    return User(1, "Тест", None, now, now, 1, 30, 0, 1, 1, -1, 1, None, None, None)


def fake_address(region: str, grp: str, label: str = "Дім", street: str | None = None) -> Address:
    return Address(1, 1, label, region, grp, None, street, None, 0, 0, datetime.now(TZ).isoformat())


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("region", nargs="?", default="kyiv", choices=list(REGIONS))
    p.add_argument("group", nargs="?", default="1.1")
    p.add_argument("--address", help="street and house number, e.g. 'Хрещатик 22'")
    args = p.parse_args()

    async with make_session() as session:
        engine = Engine(session)
        await engine.refresh()
        now = datetime.now(TZ)
        print("=== Sources ===")
        for h in engine.health.values():
            print(f"  {h.source:6} {h.region:12} {'OK' if h.ok else 'ERROR: ' + str(h.last_error)}")

        region, group, street = args.region, args.group, None
        if args.address:
            from .search import house_digits, norm_house, smart_search

            api = YasnoAddresses(session)
            r = REGIONS[region]
            res = await smart_search(lambda q: api.streets(r, q), args.address)
            house = res.query.house
            print(f"\n=== Search '{args.address}': {res.decision} ===")
            for s, sc in res.ranked[:5]:
                print(f"   {s.id} {s.name} ({sc:.2f})")
            if not res.best or not house:
                return
            st = res.best
            houses = await api.houses(r, st.id, house_digits(house))
            h = next((x for x in houses if norm_house(x.name) == norm_house(house)), None)
            if h is None:
                print("   house not found; candidates:", [x.name for x in houses[:10]])
                return
            group = await api.group(r, st.id, h.id) or group
            street = f"{st.name}, {h.name}"
            print(f"   {street} -> group {group}")

        m = engine.get(region, group)
        a = fake_address(region, group, street=street)
        print("\n=== Pinned message ===")
        print(plain(pinned_text(fake_user(), [a], engine, now)))
        for off in (0, 1):
            print(f"\n=== Schedule ({'today' if off == 0 else 'tomorrow'}) ===")
            print(plain(day_view(a, m, now.date() + timedelta(days=off), now)))
        print("\n=== Sources for this group ===")
        print(plain(sources_view(a, m, engine, now)))


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    asyncio.run(main())
