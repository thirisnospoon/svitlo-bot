"""Populate the local street index: python -m bot.harvest [region]"""
from __future__ import annotations

import asyncio
import logging
import sys

from .addrdb import AddressIndex
from .config import load_config
from .regions import REGIONS
from .sources import YasnoAddresses
from .sources.http import make_session
from .store import Store


async def main() -> None:
    region = REGIONS[sys.argv[1] if len(sys.argv) > 1 else "kyiv"]
    cfg = load_config(require_token=False)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    store = Store(cfg.db_path)
    await store.open()
    index = AddressIndex(store)
    await index.open()
    async with make_session() as session:
        await index.harvest(YasnoAddresses(session), region)
    key = (region.id, 0)
    multi = [c for c in index.clusters[key].values() if len(c.members) > 1]
    print(f"Streets: {index.size(key)}, after merging: {len(index.clusters[key])}, merged clusters: {len(multi)}")
    for c in sorted(multi, key=lambda c: -len(c.members))[:25]:
        print(f"  {c.name}  <=  {[m.name for m in c.members]}")
    await store.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    asyncio.run(main())
