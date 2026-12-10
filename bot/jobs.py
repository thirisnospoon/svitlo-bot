"""Background jobs: polling sources, notifications, pinned status updates and cleanup."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta

from . import chart, render
from .config import TZ, Config
from .engine import Engine
from .models import DayStatus, MergedGroup, S
from .store import Address, Store, User
from .tg import Tg, is_quiet
from .timeline import slot_index, transitions
from .ui import UI

log = logging.getLogger(__name__)

EDIT_WINDOW = timedelta(minutes=20)  # back-to-back changes edit the same notification


def encode(slots) -> str | None:
    return None if slots is None else "".join(str(int(s)) for s in slots)


def _day_end(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=TZ) + timedelta(days=1)


class Jobs:
    def __init__(self, store: Store, engine: Engine, tg: Tg, ui: UI, config: Config):
        self.store = store
        self.engine = engine
        self.tg = tg
        self.ui = ui
        self.config = config
        self._last_prune: datetime | None = None
        self._live_minute: tuple[int, int] | None = None

    async def run(self) -> None:
        await asyncio.gather(self._refresh_loop(), self._tick_loop())

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.refresh_seconds)
            try:
                await self.engine.refresh()
                await self.detect_changes(datetime.now(TZ))
            except Exception:  # noqa: BLE001
                log.exception("Source refresh failed")

    async def _tick_loop(self) -> None:
        while True:
            try:
                await self.tick(datetime.now(TZ))
            except Exception:  # noqa: BLE001
                log.exception("Tick failed")
            await asyncio.sleep(self.config.tick_seconds)

    # ------------------------------------------------------------------
    async def tick(self, now: datetime) -> None:
        if self.engine.last_refresh and now.date() != self.engine.last_refresh.date():
            # Past midnight "tomorrow" is now "today"; rebuild without waiting for the next fetch.
            self.engine.rebuild(now)
        for user in await self.store.active_users():
            addrs = await self.store.addresses(user.chat_id)
            await self.ui.sync_pinned(user.chat_id, now, user=user, addrs=addrs)
            await self.reminders(user, addrs, now)
            await self.morning(user, addrs, now)
            await self.repost_old_panel(user, addrs, now)
        if (now.hour, now.minute) != self._live_minute:
            self._live_minute = (now.hour, now.minute)
            await self.refresh_live(now)
        await self.cleanup(now)

    # ---------- live schedule panels ----------
    async def refresh_live(self, now: datetime) -> None:
        """Silently redraw open schedule images every minute (current-time marker, fresh data)."""
        for chat_id, lv in self.ui.live_panels(now):
            await self.ui.refresh_live(chat_id, lv, now)

    async def repost_old_panel(self, user: User, addrs: list[Address], now: datetime) -> None:
        """Re-post the panel before it becomes undeletable.

        Telegram does not allow bots to delete messages older than 48 hours, so during the day
        the schedule is quietly re-sent at the bottom of the chat and the old one removed while
        that is still possible.
        """
        if not addrs or not (8 <= now.hour < 22) or not self.ui.panel_is_old(user, now):
            return
        await self.ui.alert(user.chat_id, None, 0, "", now, kind="repost", silent=True)

    def _silent(self, user: User, now: datetime) -> bool:
        return bool(user.quiet) and is_quiet(now)

    # ---------- reminders before outages and restorations ----------
    async def reminders(self, user: User, addrs: list[Address], now: datetime) -> None:
        for a in addrs:
            if a.muted:
                continue
            m = self.engine.get(a.region, a.grp)
            trs = transitions(m, now, hours=3)
            for i, t in enumerate(trs):
                if t.before == S.ON and t.after in (S.OFF, S.MAYBE):
                    kind, lead = ("off" if t.after == S.OFF else "maybe"), user.lead_off
                elif t.before != S.ON and t.after == S.ON:
                    kind, lead = "on", user.lead_on
                else:
                    continue
                if lead <= 0 or not (t.at - timedelta(minutes=lead) <= now < t.at):
                    continue
                key = f"rem:{a.id}:{kind}:{t.at.isoformat()}"
                if not await self.store.once(key):
                    continue
                after_until = trs[i + 1].at if i + 1 < len(trs) else None
                label = len(addrs) > 1

                def text(n: datetime, a=a, kind=kind, at=t.at, until=after_until, label=label) -> str:
                    return render.reminder_text(a, kind, at, until, n, label=label)  # re-rendered each minute for the countdown

                await self.ui.alert(
                    user.chat_id, a.id, 0, text, now, kind=f"rem:{a.id}:{kind}",
                    silent=self._silent(user, now), caption_until=t.at,
                )

    # ---------- morning schedule ----------
    async def morning(self, user: User, addrs: list[Address], now: datetime) -> None:
        if user.morning < 0 or not addrs:
            return
        minute = now.hour * 60 + now.minute
        if not (user.morning <= minute < user.morning + 30):
            return
        if not await self.store.once(f"morning:{user.chat_id}:{now.date().isoformat()}"):
            return
        await self.ui.alert(
            user.chat_id, addrs[0].id, 0, "☀️ <b>Доброго ранку!</b> Графік на сьогодні", now, kind="morning",
            silent=self._silent(user, now), caption_until=now + timedelta(hours=2),
        )

    @staticmethod
    async def _chart(a: Address, m: MergedGroup | None, now: datetime, offset: int) -> bytes | None:
        try:
            return await asyncio.to_thread(chart.schedule_png, a.label, a.region, a.grp, m, now, offset)
        except Exception:  # noqa: BLE001
            log.exception("Failed to render schedule chart")
            return None

    # ---------- schedule change detection ----------
    async def detect_changes(self, now: datetime) -> None:
        states = await self.store.group_states()
        today = now.date()
        for region, grp in await self.store.subscribed_groups():
            m = self.engine.get(region, grp)
            if m is None:
                continue
            for d in (today, today + timedelta(days=1)):
                md = m.day(d)
                if md is None:
                    continue
                new_status, new_slots = md.status.value, encode(md.slots)
                old = states.get((region, grp, d.isoformat()))
                # If the source temporarily drops the schedule, keep the last known slots.
                keep_slots = new_slots if new_slots is not None else (old[1] if old else None)
                await self.store.set_group_state(region, grp, d.isoformat(), new_status, keep_slots)
                if old is None:
                    continue  # first sighting: record state without notifying
                old_status, old_slots = old
                event = None
                if d == today and old_status != DayStatus.EMERGENCY.value and new_status == DayStatus.EMERGENCY.value:
                    event = "emergency_on"
                elif d == today and old_status == DayStatus.EMERGENCY.value and new_status == DayStatus.SCHEDULE.value:
                    event = "emergency_off"
                elif new_slots is not None and old_slots is None:
                    event = "published"
                elif new_slots is not None and old_slots is not None:
                    start = slot_index(now) if d == today else 0
                    if new_slots[start:] != old_slots[start:]:
                        event = "changed"
                if event:
                    log.info("Event %s: %s/%s for %s", event, region, grp, d)
                    await self.notify_change(region, grp, d, event, m, now)

    async def notify_change(self, region: str, grp: str, d: date, event: str, m: MergedGroup, now: datetime) -> None:
        offset = 0 if d == now.date() else 1
        for a in await self.store.addresses_for_group(region, grp):
            user = await self.store.user(a.chat_id)
            if user is None or a.muted:
                continue
            if not user.notify_changes and not event.startswith("emergency"):
                continue
            text = render.change_text(a, event, d, m, now, short=True)
            await self.ui.alert(
                a.chat_id, a.id, offset, text, now, kind=f"change:{a.id}:{d.isoformat()}:{event}",
                silent=self._silent(user, now), caption_until=now + timedelta(hours=3),
            )
            await self.ui.sync_pinned(a.chat_id, now)

    # ---------- cleanup ----------
    async def cleanup(self, now: datetime) -> None:
        for t in await self.store.expired(now):
            await self.tg.delete(t.chat_id, t.message_id)
            await self.store.untrack(t.chat_id, t.message_id)
        if self._last_prune is None or now - self._last_prune > timedelta(hours=6):
            await self.store.prune(now)
            self._last_prune = now
