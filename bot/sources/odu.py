"""Outage Data UA: an open mirror of the DTEK website schedules, updated about every 5 minutes.

https://github.com/uapowerguardkit/outage-data-ua
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import aiohttp

from ..config import TZ
from ..models import SLOTS_PER_DAY, DayData, DayStatus, S, SourceGroup, SourceSnapshot
from ..regions import Region, normalize_group
from .http import SourceError, get_json

RAW = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/{name}.json"

# hour state -> (first half-hour, second half-hour)
_HOUR = {
    "yes": (S.ON, S.ON),
    "no": (S.OFF, S.OFF),
    "first": (S.OFF, S.ON),
    "second": (S.ON, S.OFF),
    "maybe": (S.MAYBE, S.MAYBE),
    "mfirst": (S.MAYBE, S.ON),
    "msecond": (S.ON, S.MAYBE),
}


def _parse_local(raw: str | None) -> datetime | None:
    """'02.12.2026 09:54' (Kyiv time)."""
    if not raw:
        return None
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(TZ)
    except ValueError:
        return None


def _hours_to_slots(hours: dict[str, Any]) -> tuple[S, ...] | None:
    out: list[S] = []
    for h in range(1, 25):
        v = hours.get(str(h))
        if v is None:
            return None
        out.extend(_HOUR.get(str(v), (S.MAYBE, S.MAYBE)))
    return tuple(out) if len(out) == SLOTS_PER_DAY else None


def parse_odu(data: dict[str, Any], region: Region, now: datetime) -> SourceSnapshot:
    if not isinstance(data, dict) or "fact" not in data:
        raise SourceError("unexpected outage-data-ua format")
    fact = data.get("fact") or {}
    updated = _parse_local(fact.get("update")) or _parse_local((data.get("preset") or {}).get("updateFact"))
    scraped = _parse_iso(data.get("lastUpdated"))
    status = data.get("lastUpdateStatus") or {}
    if status.get("ok") is False and scraped and (now - scraped).total_seconds() > 3 * 3600:
        raise SourceError(f"mirror is not updating: {status.get('message') or status.get('status')}")

    attention = data.get("attention")
    notice = None
    if isinstance(attention, dict):
        notice = (attention.get("text") or "").strip() or None
    elif isinstance(attention, str):
        notice = attention.strip() or None

    snap = SourceSnapshot(source="odu", region=region.id, fetched_at=now, notice=notice, updated_at=updated)
    today = now.astimezone(TZ).date()
    per_group: dict[str, dict[date, DayData]] = {}
    for ts, groups in (fact.get("data") or {}).items():
        try:
            d = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TZ).date()
        except (TypeError, ValueError, OSError):
            continue
        if d < today or not isinstance(groups, dict):
            continue
        for key, hours in groups.items():
            group = normalize_group(key)
            if not group or not isinstance(hours, dict):
                continue
            slots = _hours_to_slots(hours)
            if slots is None:
                continue
            per_group.setdefault(group, {})[d] = DayData(day=d, status=DayStatus.SCHEDULE, slots=slots)

    # Groups listed in the preset but with no data for today or tomorrow
    for key in (data.get("preset") or {}).get("sch_names") or {}:
        g = normalize_group(key)
        if g:
            per_group.setdefault(g, {})

    for group, days in per_group.items():
        snap.groups[group] = SourceGroup("odu", region.id, group, days, updated)
    if not snap.groups:
        raise SourceError("outage-data-ua: no groups")
    return snap


class OduSource:
    kind = "odu"

    def __init__(self, region: Region):
        assert region.odu
        self.region = region

    @property
    def url(self) -> str:
        return RAW.format(name=self.region.odu)

    async def fetch(self, session: aiohttp.ClientSession, now: datetime) -> SourceSnapshot:
        data = await get_json(session, self.url)
        return parse_odu(data, self.region, now)
