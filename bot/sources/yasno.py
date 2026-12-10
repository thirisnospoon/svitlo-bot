"""YASNO: schedules (planned-outages) and group lookup by address."""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import aiohttp

from ..config import TZ
from ..models import SLOT_MIN, SLOTS_PER_DAY, DayData, DayStatus, S, SourceGroup, SourceSnapshot
from ..regions import Region, normalize_group
from .http import SourceError, get_json

BASE = "https://app.yasno.ua/api/blackout-service/public/shutdowns"

_STATUS = {
    "ScheduleApplies": DayStatus.SCHEDULE,
    "EmergencyShutdowns": DayStatus.EMERGENCY,
    "WaitingForSchedule": DayStatus.WAITING,
}


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def _slots_from_minutes(raw_slots: list[dict[str, Any]]) -> tuple[S, ...] | None:
    if not raw_slots:
        return None
    out = [S.ON] * SLOTS_PER_DAY
    for sl in raw_slots:
        t = str(sl.get("type", ""))
        if t == "NotPlanned":
            continue
        # Definite means an outage; treat Possible and unknown types as MAYBE to be safe
        state = S.OFF if t == "Definite" else S.MAYBE
        start = max(0, int(sl.get("start", 0)))
        end = min(24 * 60, int(sl.get("end", 0)))
        # a slot only partly covered by an outage still counts as affected
        for i in range(start // SLOT_MIN, min(SLOTS_PER_DAY, (end + SLOT_MIN - 1) // SLOT_MIN)):
            if out[i] != S.OFF:
                out[i] = state
    return tuple(out)


def parse_planned(data: dict[str, Any], region: Region, now: datetime) -> SourceSnapshot:
    snap = SourceSnapshot(source="yasno", region=region.id, fetched_at=now)
    if not isinstance(data, dict) or not data:
        raise SourceError("empty YASNO response")
    newest: datetime | None = None
    for key, payload in data.items():
        group = normalize_group(key)
        if not group or not isinstance(payload, dict):
            continue
        updated = _parse_dt(payload.get("updatedOn"))
        days: dict[date, DayData] = {}
        for part in ("today", "tomorrow"):
            p = payload.get(part)
            if not isinstance(p, dict):
                continue
            d_raw = _parse_dt(p.get("date"))
            if d_raw is None:
                continue
            d = d_raw.date()
            slots = _slots_from_minutes(p.get("slots") or [])
            status = _STATUS.get(str(p.get("status")), DayStatus.UNKNOWN)
            if slots is not None and status == DayStatus.UNKNOWN:
                status = DayStatus.SCHEDULE
            if status == DayStatus.SCHEDULE and slots is None:
                # schedule applies but has no slots, i.e. no outages planned
                slots = tuple([S.ON] * SLOTS_PER_DAY)
            days[d] = DayData(day=d, status=status, slots=slots)
        snap.groups[group] = SourceGroup("yasno", region.id, group, days, updated)
        if updated and (newest is None or updated > newest):
            newest = updated
    if not snap.groups:
        raise SourceError("YASNO: no groups found")
    snap.updated_at = newest
    return snap


class YasnoSource:
    kind = "yasno"

    def __init__(self, region: Region):
        assert region.yasno
        self.region = region

    @property
    def url(self) -> str:
        rid, dso = self.region.yasno  # type: ignore[misc]
        return f"{BASE}/regions/{rid}/dsos/{dso}/planned-outages"

    async def fetch(self, session: aiohttp.ClientSession, now: datetime) -> SourceSnapshot:
        data = await get_json(session, self.url)
        return parse_planned(data, self.region, now)


@dataclass(frozen=True)
class Item:
    id: int
    name: str


class YasnoAddresses:
    """Outage group lookup by address via the YASNO API."""

    CACHE_TTL = 6 * 3600
    CACHE_MAX = 2000

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self._cache: dict[tuple, tuple[float, list[Item]]] = {}

    @staticmethod
    def _base(region: Region) -> dict[str, Any]:
        assert region.yasno
        rid, dso = region.yasno
        return {"regionId": rid, "dsoId": dso}

    async def _items(self, path: str, params: dict[str, Any], cache: bool = True) -> list[Item]:
        key = (path, tuple(sorted((k, str(v).lower()) for k, v in params.items())))
        hit = self._cache.get(key) if cache else None
        if hit and time.monotonic() - hit[0] < self.CACHE_TTL:
            return hit[1]
        try:
            data = await get_json(self.session, f"{BASE}/addresses/v2/{path}", params=params, retries=1)
        except SourceError as e:
            if str(e).startswith("404"):
                return []
            raise
        out = self._parse_items(data)
        if cache:
            if len(self._cache) >= self.CACHE_MAX:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), out)
        return out

    @staticmethod
    def _parse_items(data: Any) -> list[Item]:
        out = []
        for row in data if isinstance(data, list) else []:
            try:
                out.append(Item(int(row["id"]), str(row["value"]).strip()))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def cities(self, region: Region, query: str) -> list[Item]:
        return await self._items("cities", {**self._base(region), "query": query})

    async def streets(self, region: Region, query: str, city_id: int | None = None, cache: bool = True) -> list[Item]:
        params = {**self._base(region), "query": query}
        if city_id:
            params["cityId"] = city_id
        return await self._items("streets", params, cache=cache)

    async def houses(self, region: Region, street_id: int, query: str = "", city_id: int | None = None) -> list[Item]:
        params = {**self._base(region), "streetId": street_id}
        if query:
            params["query"] = query
        if city_id:
            params["cityId"] = city_id
        return await self._items("houses", params)

    async def group(self, region: Region, street_id: int, house_id: int, city_id: int | None = None) -> str | None:
        params = {**self._base(region), "streetId": street_id, "houseId": house_id}
        if city_id:
            params["cityId"] = city_id
        try:
            data = await get_json(self.session, f"{BASE}/addresses/v2/group", params=params, retries=1)
        except SourceError as e:
            if str(e).startswith("404"):
                return None
            raise
        if not isinstance(data, dict) or data.get("group") is None:
            return None
        return f"{int(data['group'])}.{int(data.get('subgroup') or 1)}"
