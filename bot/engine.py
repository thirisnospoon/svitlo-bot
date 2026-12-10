"""Polls all sources and keeps the merged schedules in memory."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import aiohttp

from .config import TZ
from .merge import merge_group
from .models import MergedGroup, SourceHealth, SourceSnapshot
from .regions import REGIONS, group_sort_key
from .sources import OduSource, YasnoSource

log = logging.getLogger(__name__)

# How long to keep a source's last good data while it is temporarily unavailable.
KEEP_LAST_GOOD = timedelta(hours=3)
STALE_AFTER = timedelta(minutes=30)


class Engine:
    def __init__(self, session: aiohttp.ClientSession | None):
        self.session = session
        self.sources = [YasnoSource(r) for r in REGIONS.values() if r.yasno] + [
            OduSource(r) for r in REGIONS.values() if r.odu
        ]
        self.snapshots: dict[tuple[str, str], SourceSnapshot] = {}
        self.health: dict[tuple[str, str], SourceHealth] = {
            (s.kind, s.region.id): SourceHealth(s.kind, s.region.id) for s in self.sources
        }
        self.merged: dict[tuple[str, str], MergedGroup] = {}
        self.last_refresh: datetime | None = None
        self._lock = asyncio.Lock()

    async def refresh(self, now: datetime | None = None) -> None:
        async with self._lock:
            now = now or datetime.now(TZ)
            await asyncio.gather(*(self._fetch(s, now) for s in self.sources))
            self.rebuild(now)
            self.last_refresh = now

    async def _fetch(self, src, now: datetime) -> None:
        key = (src.kind, src.region.id)
        h = self.health[key]
        try:
            assert self.session is not None
            snap = await src.fetch(self.session, now)
        except Exception as e:  # noqa: BLE001 - a failing source must never take the bot down
            h.failures += 1
            h.last_error = str(e)[:200] or type(e).__name__
            h.last_error_at = now
            log.warning("Source %s/%s unavailable (%d failures): %s", *key, h.failures, h.last_error)
            old = self.snapshots.get(key)
            if old and now - old.fetched_at > KEEP_LAST_GOOD:
                del self.snapshots[key]
            return
        self.snapshots[key] = snap
        h.failures = 0
        h.last_ok = now

    def load_snapshot(self, snap: SourceSnapshot) -> None:
        """Inject prepared data (used by tests and the demo)."""
        self.snapshots[(snap.source, snap.region)] = snap
        h = self.health.setdefault((snap.source, snap.region), SourceHealth(snap.source, snap.region))
        h.last_ok = snap.fetched_at
        h.failures = 0

    def rebuild(self, now: datetime) -> None:
        today = now.astimezone(TZ).date()
        days = [today, today + timedelta(days=1)]
        merged: dict[tuple[str, str], MergedGroup] = {}
        for region in REGIONS:
            snaps = [s for (_, r), s in self.snapshots.items() if r == region]
            if not snaps:
                continue
            notices = [(s.source, s.notice) for s in snaps if s.notice]
            stale = all(self._is_stale((s.source, region), now) for s in snaps)
            groups = {g for s in snaps for g in s.groups}
            for g in groups:
                sgs = [s.groups[g] for s in snaps if g in s.groups]
                mg = merge_group(region, g, sgs, days, notices)
                mg.stale = stale
                merged[(region, g)] = mg
        self.merged = merged

    def _is_stale(self, key: tuple[str, str], now: datetime) -> bool:
        h = self.health.get(key)
        return not h or not h.last_ok or now - h.last_ok > STALE_AFTER

    def get(self, region: str, group: str) -> MergedGroup | None:
        return self.merged.get((region, group))

    def groups(self, region: str) -> list[str]:
        known = {g for (r, g) in self.merged if r == region}
        if not known:
            known = set(REGIONS[region].default_groups)
        return sorted(known, key=group_sort_key)

    def region_health(self, region: str) -> list[SourceHealth]:
        return [h for (k, r), h in self.health.items() if r == region]
