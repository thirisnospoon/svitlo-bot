"""Geocoding via OpenStreetMap Nominatim: at most 1 request/s, results cached permanently.

Usage policy: https://operations.osmfoundation.org/policies/nominatim/
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiohttp

from .config import TZ
from .regions import Region
from .search import name_parts
from .store import Store

log = logging.getLogger(__name__)

NOMINATIM = "https://nominatim.openstreetmap.org/search"
GEO_UA = "SvitloTelegramBot/1.0 (power outage schedules; contact via Telegram bot)"

GEO_SCHEMA = """
CREATE TABLE IF NOT EXISTS geo (
    key        TEXT PRIMARY KEY,
    lat        REAL,
    lon        REAL,
    area       TEXT,
    raw        TEXT,
    updated_at TEXT NOT NULL
);
"""

TYPE_FULL = {
    "вул.": "вулиця", "просп.": "проспект", "пров.": "провулок", "бул.": "бульвар", "пл.": "площа",
    "наб.": "набережна", "узв.": "узвіз", "туп.": "тупик", "шосе": "шосе", "алея": "алея",
    "проїзд": "проїзд", "дорога": "дорога", "лінія": "лінія", "майдан": "майдан", "сел.": "селище",
    "мкрн": "мікрорайон", "кв-л": "квартал",
}

# Search bounds: Kyiv and its nearest suburbs.
VIEWBOX = {"kyiv": "30.15,50.65,30.95,50.20"}
REGION_PLACE = {
    "kyiv": "Київ",
    "kyiv-region": "Київська область",
    "dnipro": "Дніпропетровська область",
    "dnipro-cek": "Дніпропетровська область",
    "odesa": "Одеська область",
}


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    area: str | None = None

    @property
    def osm_url(self) -> str:
        return f"https://www.openstreetmap.org/?mlat={self.lat:.6f}&mlon={self.lon:.6f}#map=17/{self.lat:.6f}/{self.lon:.6f}"


def _area(addr: dict) -> str | None:
    if addr.get("city") == "Київ":
        return addr.get("city_district") or addr.get("suburb") or addr.get("borough")
    return addr.get("village") or addr.get("town") or addr.get("city") or addr.get("hamlet") or addr.get("suburb")


def street_queries(name: str, qual: str | None = None) -> list[str]:
    """'просп. Лобановського Валерія' -> ['проспект Лобановського Валерія', 'проспект Валерія Лобановського']."""
    typ, _ = name_parts(name)
    rest = name
    head = name.split(" ", 1)
    if typ and len(head) == 2:
        rest = head[1]
    if "(" in rest:
        rest = rest.split("(", 1)[0].strip()
    full = TYPE_FULL.get(typ or "", "")
    words = rest.split()
    out = [f"{full} {rest}".strip()]
    if len(words) == 2:
        out.append(f"{full} {words[1]} {words[0]}".strip())
    if qual:
        out = [f"{x}, {qual}" for x in out] + out
    return out


class Geo:
    MIN_INTERVAL = 1.1  # seconds between Nominatim requests

    def __init__(self, store: Store, session: aiohttp.ClientSession | None):
        self.store = store
        self.session = session
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def open(self) -> None:
        await self.store.c.executescript(GEO_SCHEMA)
        await self.store.c.commit()

    async def _cached(self, key: str) -> tuple[bool, Point | None]:
        async with self.store.c.execute("SELECT lat, lon, area, updated_at FROM geo WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        if not row:
            return False, None
        if row[0] is None:
            # Misses are cached for a week only.
            if datetime.now(TZ) - datetime.fromisoformat(row[3]) > timedelta(days=7):
                return False, None
            return True, None
        return True, Point(row[0], row[1], row[2])

    async def _save(self, key: str, p: Point | None, raw: dict | None) -> None:
        await self.store.c.execute(
            "INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?,?)",
            (key, p.lat if p else None, p.lon if p else None, p.area if p else None,
             json.dumps(raw, ensure_ascii=False)[:2000] if raw else None, datetime.now(TZ).isoformat(timespec="seconds")),
        )
        await self.store.c.commit()

    async def _search(self, q: str, region_id: str, want_house: bool) -> tuple[Point | None, dict | None]:
        if self.session is None:
            return None, None
        params = {
            "q": f"{q}, {REGION_PLACE.get(region_id, '')}".strip(", "),
            "format": "jsonv2", "addressdetails": 1, "limit": 5, "countrycodes": "ua", "accept-language": "uk",
        }
        if region_id in VIEWBOX:
            params.update(viewbox=VIEWBOX[region_id], bounded=1)
        async with self._lock:
            wait = self._last + self.MIN_INTERVAL - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with self.session.get(NOMINATIM, params=params, headers={"User-Agent": GEO_UA}) as r:
                    data = await r.json(content_type=None) if r.status == 200 else []
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as e:
                log.info("Nominatim: %s", e)
                data = []
            finally:
                self._last = time.monotonic()
        if not isinstance(data, list) or not data:
            return None, None

        def rank(x: dict) -> tuple:
            addr = x.get("address") or {}
            in_city = addr.get("city") == REGION_PLACE.get(region_id)
            is_house = bool(addr.get("house_number"))
            is_road = x.get("category") == "highway" or x.get("addresstype") == "road"
            return (in_city, is_house if want_house else is_road, float(x.get("importance") or 0))

        best = max(data, key=rank)
        if want_house and not (best.get("address") or {}).get("house_number"):
            return None, None
        return Point(float(best["lat"]), float(best["lon"]), _area(best.get("address") or {})), best

    async def street(self, region: Region, name: str, qual: str | None = None, city: str | None = None) -> Point | None:
        key = f"s|{region.id}|{city or ''}|{name}"
        hit, p = await self._cached(key)
        if hit:
            return p
        p = raw = None
        for q in street_queries(name, qual):
            if city:
                q = f"{q}, {city}"
            p, raw = await self._search(q, region.id, want_house=False)
            if p:
                break
        await self._save(key, p, raw)
        return p

    async def house(self, region: Region, street: str, house: str, city: str | None = None) -> Point | None:
        key = f"h|{region.id}|{city or ''}|{street}|{house}"
        hit, p = await self._cached(key)
        if hit:
            return p
        p = raw = None
        for q in street_queries(street)[:2]:
            q = f"{q} {house}" + (f", {city}" if city else "")
            p, raw = await self._search(q, region.id, want_house=True)
            if p:
                break
        await self._save(key, p, raw)
        return p
