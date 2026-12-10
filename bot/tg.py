"""Thin wrapper over the Bot API: rate limiting, error handling, cleanup of old messages."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions, Message

from .config import TZ
from .store import Store

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


class RateLimiter:
    """Global limit of ~25 messages/s, just under Telegram's ~30."""

    def __init__(self, rate: float = 25.0):
        self.interval = 1.0 / rate
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
                now = time.monotonic()
            self._next = now + self.interval


def is_quiet(now: datetime) -> bool:
    h = now.astimezone(TZ).hour
    return h >= 23 or h < 7


class Tg:
    def __init__(self, bot: Bot, store: Store):
        self.bot = bot
        self.store = store
        self.limiter = RateLimiter()

    async def _call(self, chat_id: int, coro_factory):
        for attempt in range(3):
            await self.limiter.wait()
            try:
                return await coro_factory()
            except TelegramRetryAfter as e:
                log.warning("Flood control, retrying in %s s", e.retry_after)
                await asyncio.sleep(e.retry_after + 0.5)
            except TelegramForbiddenError:
                log.info("User %s blocked the bot", chat_id)
                await self.store.update_user(chat_id, active=0)
                return None
        return None

    async def send(
        self, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None, silent: bool = False
    ) -> Message | None:
        try:
            return await self._call(
                chat_id,
                lambda: self.bot.send_message(
                    chat_id, text, reply_markup=markup, disable_notification=silent, link_preview_options=NO_PREVIEW
                ),
            )
        except TelegramBadRequest as e:
            log.warning("send %s: %s", chat_id, e)
            return None

    async def edit(self, chat_id: int, message_id: int, text: str, markup: InlineKeyboardMarkup | None = None) -> bool:
        """Return True if the message still exists (edited or unchanged), False if it is gone."""
        try:
            res = await self._call(
                chat_id,
                lambda: self.bot.edit_message_text(
                    text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup,
                    link_preview_options=NO_PREVIEW,
                ),
            )
            return res is not None
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return True
            log.info("edit %s/%s failed: %s", chat_id, message_id, e)
            return False
        except TelegramNotFound:
            return False

    async def send_photo(
        self, chat_id: int, png: bytes, caption: str, markup: InlineKeyboardMarkup | None = None, silent: bool = False
    ) -> Message | None:
        try:
            return await self._call(
                chat_id,
                lambda: self.bot.send_photo(
                    chat_id, BufferedInputFile(png, "grafik.png"), caption=caption or None,
                    reply_markup=markup, disable_notification=silent,
                ),
            )
        except TelegramBadRequest as e:
            log.warning("send_photo %s: %s", chat_id, e)
            return None

    async def edit_photo(
        self, chat_id: int, message_id: int, png: bytes, caption: str, markup: InlineKeyboardMarkup | None = None
    ) -> bool:
        """Replace the photo and caption in place. False if the message is gone or isn't a photo."""
        try:
            res = await self._call(
                chat_id,
                lambda: self.bot.edit_message_media(
                    media=InputMediaPhoto(media=BufferedInputFile(png, "grafik.png"), caption=caption or None),
                    chat_id=chat_id, message_id=message_id, reply_markup=markup,
                ),
            )
            return res is not None
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return True
            log.info("edit_photo %s/%s failed: %s", chat_id, message_id, e)
            return False
        except TelegramNotFound:
            return False

    async def delete(self, chat_id: int, message_id: int | None) -> bool:
        if not message_id:
            return False
        try:
            res = await self._call(chat_id, lambda: self.bot.delete_message(chat_id, message_id))
            return bool(res)
        except (TelegramBadRequest, TelegramNotFound):
            return False

    async def pin(self, chat_id: int, message_id: int) -> bool:
        try:
            res = await self._call(
                chat_id, lambda: self.bot.pin_chat_message(chat_id, message_id, disable_notification=True)
            )
            return bool(res)
        except TelegramBadRequest as e:
            log.info("pin %s: %s", chat_id, e)
            return False

    async def unpin(self, chat_id: int, message_id: int) -> None:
        try:
            await self._call(chat_id, lambda: self.bot.unpin_chat_message(chat_id=chat_id, message_id=message_id))
        except TelegramBadRequest:
            pass

    async def notify(
        self,
        chat_id: int,
        kind: str,
        text: str,
        markup: InlineKeyboardMarkup | None,
        *,
        ref: str | None = None,
        expires_at: datetime | None = None,
        silent: bool = False,
        replace: tuple[str, ...] = (),
        photo: bytes | None = None,
    ) -> Message | None:
        """Send a notification and delete earlier ones of the same kind (or of the kinds in `replace`)."""
        if photo is not None:
            msg = await self.send_photo(chat_id, photo, text, markup, silent=silent)
        else:
            msg = await self.send(chat_id, text, markup, silent=silent)
        if msg is None:
            return None
        for old in await self.store.tracked(chat_id, replace or (kind,)):
            await self.delete(chat_id, old.message_id)
            await self.store.untrack(chat_id, old.message_id)
        await self.store.track(chat_id, msg.message_id, kind, ref, expires_at)
        return msg
