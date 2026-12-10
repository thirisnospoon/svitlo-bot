"""Management of long-lived messages: the panel (menu) and the pinned status."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Union

from aiogram.types import InlineKeyboardMarkup

from . import render
from .config import TZ
from .engine import Engine
from .keyboards import pinned_kb
from .store import Address, Store, User
from .tg import Tg


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


LIVE_FOR = timedelta(hours=12)      # how long an open schedule keeps auto-refreshing
ALERT_MERGE = timedelta(minutes=20)  # repeat alerts of the same kind edit the panel silently instead of re-notifying
REPOST_AFTER = timedelta(hours=40)   # repost before 48h, after which bots can no longer delete the message

Caption = Union[str, Callable[[datetime], str]]


@dataclass
class Live:
    """An open schedule image that the background loop redraws every minute."""
    address_id: int | None
    offset: int
    version: int
    since: datetime
    caption: Caption = ""                 # alert text above the image, or a callable of time for countdowns
    caption_until: datetime | None = None
    alert_kind: str | None = None
    alert_at: datetime | None = None

    def caption_at(self, now: datetime) -> str:
        if not self.caption or (self.caption_until and now >= self.caption_until):
            return ""
        return self.caption(now) if callable(self.caption) else self.caption


class UI:
    def __init__(self, store: Store, engine: Engine, tg: Tg):
        self.store = store
        self.engine = engine
        self.tg = tg
        # Panel version: a background task (e.g. a map render) only replaces the panel
        # if the user hasn't navigated elsewhere in the meantime.
        self.version: dict[int, int] = defaultdict(int)
        self.live: dict[int, Live] = {}

    def mark_live(self, chat_id: int, address_id: int | None, offset: int, now: datetime, **alert) -> None:
        """Mark the current panel as a schedule to keep refreshing until the user opens another screen."""
        self.live[chat_id] = Live(address_id, offset, self.version[chat_id], now, **alert)

    def live_panels(self, now: datetime) -> list[tuple[int, Live]]:
        for chat_id, lv in list(self.live.items()):
            if self.version[chat_id] != lv.version or now - lv.since > LIVE_FOR:
                del self.live[chat_id]
        return list(self.live.items())

    async def panel(
        self, chat_id: int, text: str, markup: InlineKeyboardMarkup | None, *, fresh: bool = False,
        photo: bytes | None = None, silent: bool = True,
    ) -> int:
        """Show the panel. fresh=True sends a new message at the bottom of the chat and deletes
        the old one; otherwise the existing panel is edited. With photo, text becomes the caption."""
        self.version[chat_id] += 1
        user = await self.store.user(chat_id)
        old = user.panel_msg if user else None
        if photo is not None:
            cap = render.caption(text)
            if old and not fresh and await self.tg.edit_photo(chat_id, old, photo, cap, markup):
                return self.version[chat_id]
            msg = await self.tg.send_photo(chat_id, photo, cap, markup, silent=silent)
        else:
            if old and not fresh and await self.tg.edit(chat_id, old, text, markup):
                return self.version[chat_id]
            msg = await self.tg.send(chat_id, text, markup, silent=silent)
        if msg:
            await self.store.update_user(chat_id, panel_msg=msg.message_id, panel_at=_iso(datetime.now(TZ)))
        if old and old != (msg.message_id if msg else None):
            await self.tg.delete(chat_id, old)
        return self.version[chat_id]

    async def panel_photo(
        self, chat_id: int, png: bytes, caption: str, markup: InlineKeyboardMarkup | None, *, if_version: int | None = None
    ) -> bool:
        """Replace the panel with a photo (map). With if_version, only if the panel hasn't changed since."""
        if if_version is not None and self.version[chat_id] != if_version:
            return False
        user = await self.store.user(chat_id)
        old = user.panel_msg if user else None
        msg = await self.tg.send_photo(chat_id, png, render.caption(caption), markup, silent=True)
        if msg is None:
            return False
        if if_version is not None and self.version[chat_id] != if_version:
            # the user moved on while we were rendering; drop the stale map
            await self.tg.delete(chat_id, msg.message_id)
            return False
        self.version[chat_id] += 1
        await self.store.update_user(chat_id, panel_msg=msg.message_id, panel_at=_iso(datetime.now(TZ)))
        if old:
            await self.tg.delete(chat_id, old)
        return True

    # ---------- alerts ----------
    async def alert(
        self, chat_id: int, address_id: int | None, offset: int, caption: Caption, now: datetime, *,
        kind: str, silent: bool = False, caption_until: datetime | None = None,
    ) -> bool:
        """Deliver an alert as a fresh schedule panel rather than a separate message.

        The image with the alert text as its caption is sent to the bottom of the chat (with sound),
        and the old panel and any old alerts are deleted. A repeat of the same alert within
        ALERT_MERGE (e.g. the schedule changed twice in 20 minutes) edits the panel silently."""
        from .handlers import day_screen  # local import: handlers imports ui

        user = await self.store.user(chat_id)
        if user is None or not user.active:
            return False
        lv = self.live.get(chat_id)
        merge = (
            lv is not None and lv.alert_kind == kind and lv.alert_at is not None
            and now - lv.alert_at < ALERT_MERGE and self.version[chat_id] == lv.version
        )
        text, markup, png = await day_screen(user, self.store, self.engine, address_id, offset)
        cap = caption(now) if callable(caption) else caption
        body = cap if png else cap + "\n\n" + text
        for t in await self.store.tracked(chat_id):  # remove legacy standalone alert messages
            await self.tg.delete(chat_id, t.message_id)
            await self.store.untrack(chat_id, t.message_id)
        await self.panel(chat_id, body, markup, fresh=not merge, photo=png, silent=silent)
        self.mark_live(chat_id, address_id, offset, now, caption=caption, caption_until=caption_until,
                       alert_kind=kind, alert_at=lv.alert_at if merge and lv else now)
        return True

    async def refresh_live(self, chat_id: int, lv: Live, now: datetime) -> None:
        """Silently redraw the open image (now marker, fresh data, alert countdown)."""
        from .handlers import day_screen

        user = await self.store.user(chat_id)
        if user is None or not user.active or not user.panel_msg:
            self.live.pop(chat_id, None)
            return
        text, markup, png = await day_screen(user, self.store, self.engine, lv.address_id, lv.offset)
        if png is None or self.version[chat_id] != lv.version:
            return  # user is already on another screen
        if not await self.tg.edit_photo(chat_id, user.panel_msg, png, render.caption(lv.caption_at(now)), markup):
            self.live.pop(chat_id, None)  # message is gone; stop refreshing it

    def panel_is_old(self, user: User, now: datetime) -> bool:
        if not user.panel_msg or not user.panel_at:
            return False
        return now - datetime.fromisoformat(user.panel_at) > REPOST_AFTER

    async def sync_pinned(
        self,
        chat_id: int,
        now: datetime,
        *,
        force: bool = False,
        user: User | None = None,
        addrs: list[Address] | None = None,
    ) -> None:
        user = user or await self.store.user(chat_id)
        if user is None or not user.active:
            return
        addrs = addrs if addrs is not None else await self.store.addresses(chat_id)
        if not user.pin or not addrs:
            if user.pinned_msg:
                await self.tg.unpin(chat_id, user.pinned_msg)
                await self.tg.delete(chat_id, user.pinned_msg)
                await self.store.update_user(chat_id, pinned_msg=None, pinned_text=None)
            return
        text = render.pinned_text(user, addrs, self.engine, now)
        if user.pinned_msg and text == user.pinned_text and not force:
            return
        if user.pinned_msg and await self.tg.edit(chat_id, user.pinned_msg, text, pinned_kb()):
            await self.store.update_user(chat_id, pinned_text=text)
            return
        msg = await self.tg.send(chat_id, text, pinned_kb(), silent=True)
        if msg is None:
            return
        await self.tg.pin(chat_id, msg.message_id)
        await self.store.update_user(chat_id, pinned_msg=msg.message_id, pinned_text=text)
