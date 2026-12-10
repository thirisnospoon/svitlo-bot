from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Coroutine

from .addrdb import AddressIndex
from .config import Config
from .engine import Engine
from .geo import Geo
from .sources import YasnoAddresses
from .staticmap import MapRenderer
from .store import Store
from .tg import Tg
from .ui import UI

log = logging.getLogger(__name__)


@dataclass
class Svc:
    store: Store
    engine: Engine
    tg: Tg
    ui: UI
    addr_api: YasnoAddresses
    index: AddressIndex
    geo: Geo
    maps: MapRenderer
    config: Config
    _tasks: set[asyncio.Task] = field(default_factory=set)

    def background(self, coro: Coroutine) -> asyncio.Task:
        async def guarded():
            try:
                await coro
            except Exception:  # noqa: BLE001
                log.exception("Background task failed")

        t = asyncio.create_task(guarded())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t
