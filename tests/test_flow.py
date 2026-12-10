"""End-to-end scenarios without network access: Telegram and address lookup are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update
from aiogram.types import User as TgUser

import bot.address_flow as AF
import bot.handlers as H
from bot.addrdb import AddressIndex
from bot.config import TZ, Config
from bot.engine import Engine
from bot.geo import Geo
from bot.jobs import Jobs
from bot.keyboards import Cb
from bot.models import DayData, DayStatus, S, SourceGroup, SourceSnapshot
from bot.sources.yasno import Item
from bot.staticmap import MapRenderer
from bot.store import Store
from bot.svc import Svc
from bot.tg import Tg
from bot.ui import UI

from .conftest import NOW

CHAT = 555
D = NOW.date()


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list = []
        self.ids = count(1000)
        self.deleted: set[int] = set()
        self.pinned: list[int] = []
        self.texts: dict[int, str] = {}
        self.photos: set[int] = set()

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "SendMessage":
            mid = next(self.ids)
            self.texts[mid] = method.text
            return Message(message_id=mid, date=datetime.now(), chat=Chat(id=method.chat_id, type="private"), text=method.text)
        if name == "SendPhoto":
            mid = next(self.ids)
            self.texts[mid] = method.caption or ""
            self.photos.add(mid)
            return Message(message_id=mid, date=datetime.now(), chat=Chat(id=method.chat_id, type="private"),
                           caption=method.caption, photo=[PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)])
        if name == "EditMessageMedia":
            from aiogram.exceptions import TelegramBadRequest

            if method.message_id in self.deleted or method.message_id not in self.photos:
                raise TelegramBadRequest(method=method, message="Bad Request: there is no media in the message to edit")
            self.texts[method.message_id] = method.media.caption or ""
            return True
        if name == "EditMessageText":
            if method.message_id in self.photos:
                from aiogram.exceptions import TelegramBadRequest

                raise TelegramBadRequest(method=method, message="Bad Request: there is no text in the message to edit")
            if method.message_id in self.deleted or method.message_id not in self.texts:
                from aiogram.exceptions import TelegramBadRequest

                raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
            self.texts[method.message_id] = method.text
            return True
        if name == "DeleteMessage":
            self.deleted.add(method.message_id)
            return True
        if name == "PinChatMessage":
            self.pinned.append(method.message_id)
            return True
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **k):  # pragma: no cover
        yield b""

    def names(self) -> list[str]:
        return [type(c).__name__ for c in self.calls]

    def sent(self) -> list:
        """Sent messages and photos; for photos the text is the caption."""
        return [
            SimpleNamespace(text=c.text if type(c).__name__ == "SendMessage" else c.caption, method=c)
            for c in self.calls if type(c).__name__ in ("SendMessage", "SendPhoto")
        ]


STREETS = [
    Item(907, "вул. Хрещатик"), Item(561, "вул. Набережно-Хрещатицька"),
    Item(1240, "вул. Лобановського"), Item(1607, "просп. Лобановського Валерія"),
    Item(1755, "пров. Валерія Лобановського"), Item(1926, "вул. Лобановського Валерія"),
    Item(1001, "вул. Цитадельна"),
]


class FakeAddr:
    """Mimics YASNO: case-insensitive exact substring match, at least 3 characters."""

    queries: list[str] = []

    async def cities(self, region, q):
        return []

    async def streets(self, region, q, city_id=None, cache=True):
        self.queries.append(q)
        if len(q) < 3:
            return []
        return [s for s in STREETS if q.lower() in s.name.lower()][:20]

    async def houses(self, region, street_id, q="", city_id=None):
        all_ = [Item(1, "1"), Item(22, "22"), Item(23, "22А")]
        if street_id == 1607:  # only this street has house 33
            all_ = all_ + [Item(50618, "33")]
        if street_id == 1001:
            all_ = all_ + [Item(42112, "7")]
        if street_id == 911:  # stale id that YASNO no longer recognises
            all_ = []
        return [h for h in all_ if h.name.startswith(q)] if q else all_

    async def group(self, region, street_id, house_id, city_id=None):
        return "20.1"


def make_slots(off):
    s = [S.ON] * 48
    for a, b in off:
        s[a:b] = [S.OFF] * (b - a)
    return tuple(s)


@pytest.fixture
async def env(monkeypatch):
    monkeypatch.setattr(H, "now", lambda: NOW)
    store = Store(":memory:")
    await store.open()
    engine = Engine(None)
    today = make_slots([(32, 36)])  # 16:00-18:00
    snap = SourceSnapshot(
        "yasno", "kyiv", NOW,
        {"20.1": SourceGroup("yasno", "kyiv", "20.1", {
            D: DayData(D, DayStatus.SCHEDULE, today),
            D + timedelta(days=1): DayData(D + timedelta(days=1), DayStatus.WAITING, None),
        }, NOW)},
    )
    engine.load_snapshot(snap)
    engine.rebuild(NOW)
    engine.last_refresh = NOW
    session = FakeSession()
    bot = Bot("123456:" + "A" * 35, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    tg = Tg(bot, store)
    tg.limiter.interval = 0
    ui = UI(store, engine, tg)
    cfg = Config(bot_token="x", admin_ids=frozenset({CHAT}))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(H.UserMiddleware(store))
    dp.callback_query.outer_middleware(H.UserMiddleware(store))
    dp.include_router(AF.router)
    dp.include_router(H.router)
    index = AddressIndex(store)
    await index.open()
    geo = Geo(store, None)
    await geo.open()
    svc = Svc(store, engine, tg, ui, FakeAddr(), index, geo, MapRenderer(Path("."), None), cfg)
    dp.workflow_data.update(store=store, engine=engine, tg=tg, ui=ui, config=cfg, addr_api=svc.addr_api, svc=svc)
    jobs = Jobs(store, engine, tg, ui, cfg)
    yield dict(store=store, engine=engine, session=session, bot=bot, dp=dp, jobs=jobs, snap=snap, svc=svc)
    if svc._tasks:
        await asyncio.gather(*svc._tasks, return_exceptions=True)
    # Routers are module-level singletons; detach them so the next test can attach again.
    H.router._parent_router = None
    AF.router._parent_router = None
    await store.close()


ids = count(1)
FROM = TgUser(id=CHAT, is_bot=False, first_name="Оля")


async def send_text(env, text: str) -> None:
    msg = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=CHAT, type="private"), from_user=FROM, text=text)
    await env["dp"].feed_update(env["bot"], Update(update_id=next(ids), message=msg))


async def press(env, a: str, v: str = "", message_id: int | None = None) -> None:
    store: Store = env["store"]
    u = await store.user(CHAT)
    mid = message_id or (u.panel_msg if u else 1)
    msg = Message(message_id=mid, date=datetime.now(), chat=Chat(id=CHAT, type="private"), text="x")
    cq = CallbackQuery(id=str(next(ids)), from_user=FROM, chat_instance="1", message=msg, data=Cb(a=a, v=v).pack())
    await env["dp"].feed_update(env["bot"], Update(update_id=next(ids), callback_query=cq))


async def test_onboarding_by_address(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]

    await send_text(env, "/start")
    assert "Привіт, Оля" in s.sent()[-1].text
    assert "DeleteMessage" in s.names()  # the user's command is cleaned up

    await press(env, "add")
    await press(env, "reg", "kyiv")
    await send_text(env, "вул. Хрещатик 22")   # street and house in one line
    u = await store.user(CHAT)
    assert "Це ваша адреса?" in s.texts[u.panel_msg] and "вул. Хрещатик, 22" in s.texts[u.panel_msg]
    await press(env, "street", "907")
    assert "Ваша черга: <b>20.1</b>" in s.texts[u.panel_msg]
    assert "вул. Хрещатик, 22" in s.texts[u.panel_msg]

    await press(env, "lbl", "Дім")
    addrs = await store.addresses(CHAT)
    assert [(a.label, a.grp, a.street, a.house) for a in addrs] == [("Дім", "20.1", "вул. Хрещатик", "22")]

    u = await store.user(CHAT)
    assert u.pinned_msg in s.pinned
    assert s.texts[u.pinned_msg].startswith("🟢 Світло є до 16:00")
    assert "Адресу «Дім» збережено" in s.texts[u.panel_msg]
    assert u.panel_msg > u.pinned_msg  # panel sits below the pinned message


async def test_manual_group_and_settings(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv-region")
    u = await store.user(CHAT)
    assert "Оберіть свою чергу" in s.texts[u.panel_msg]
    await press(env, "grp", "3.2")
    await send_text(env, "Дача у Броварах")
    a = (await store.addresses(CHAT))[0]
    assert a.label == "Дача у Броварах" and a.grp == "3.2" and a.region == "kyiv-region"

    await press(env, "set")
    await press(env, "setk", "lead_off")
    assert (await store.user(CHAT)).lead_off == 60
    await press(env, "setk", "quiet")
    assert (await store.user(CHAT)).quiet == 0


async def _onboard(env):
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv")
    await send_text(env, "Хрещатик 22")
    await press(env, "street", "907")
    await press(env, "lbl", "Дім")


async def test_reminder_and_cleanup(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    jobs: Jobs = env["jobs"]
    await _onboard(env)

    old_panel = (await store.user(CHAT)).panel_msg
    t = datetime(2026, 12, 2, 15, 35, tzinfo=TZ)  # 25 min before 16:00
    await jobs.tick(t)
    rem = [m for m in s.sent() if m.text and "вимкнення світла" in m.text]
    assert len(rem) == 1 and "Через 25 хв" in rem[0].text and "о 16:00" in rem[0].text and "до 18:00" in rem[0].text
    assert "черга" not in rem[0].text and "Дім" not in rem[0].text  # single address, so no label
    # The reminder is the schedule panel itself, reposted at the bottom (with sound); the old panel is deleted.
    u = await store.user(CHAT)
    assert type(rem[0].method).__name__ == "SendPhoto" and not rem[0].method.disable_notification
    assert u.panel_msg in s.photos and u.panel_msg > old_panel and old_panel in s.deleted

    await jobs.tick(t + timedelta(minutes=1))
    assert len([m for m in s.sent() if m.text and "вимкнення світла" in m.text]) == 1  # no duplicates
    assert "Через 24 хв" in s.texts[u.panel_msg]  # countdown is updated in place

    # At 16:00 the pinned status is edited (not resent) and the reminder text goes away.
    before = len(s.sent())
    await jobs.tick(datetime(2026, 12, 2, 16, 0, 30, tzinfo=TZ))
    u = await store.user(CHAT)
    assert s.texts[u.pinned_msg].startswith("🔴 Світла немає до 18:00")
    assert len(s.sent()) == before
    assert s.texts[u.panel_msg] == ""


async def test_old_panel_is_reposted(env):
    """Bots cannot delete messages older than 48 h, so the panel is reposted before that."""
    s: FakeSession = env["session"]
    store: Store = env["store"]
    jobs: Jobs = env["jobs"]
    await _onboard(env)
    await store.update_user(CHAT, lead_off=0, lead_on=0, panel_at=NOW.isoformat(timespec="seconds"))
    old = (await store.user(CHAT)).panel_msg
    await jobs.tick(NOW.replace(hour=16))  # fresh panel is left alone
    assert (await store.user(CHAT)).panel_msg == old
    later = NOW + timedelta(hours=41)
    await jobs.tick(later.replace(hour=12))
    u = await store.user(CHAT)
    assert u.panel_msg != old and old in s.deleted and u.panel_msg in s.photos
    sent = [c for c in s.calls if type(c).__name__ == "SendPhoto"][-1]
    assert sent.disable_notification  # silent


async def test_schedule_change_notifications(env):
    s: FakeSession = env["session"]
    engine: Engine = env["engine"]
    jobs: Jobs = env["jobs"]
    await _onboard(env)
    await jobs.detect_changes(NOW)  # baseline, no notifications
    n0 = len(s.sent())

    # tomorrow's schedule appears
    sg = env["snap"].groups["20.1"]
    tm = D + timedelta(days=1)
    sg.days[tm] = DayData(tm, DayStatus.SCHEDULE, make_slots([(10, 14)]))
    engine.rebuild(NOW)
    await jobs.detect_changes(NOW)
    new = s.sent()[n0:]
    assert len(new) == 1 and "Зʼявився графік на завтра" in new[0].text
    assert type(new[0].method).__name__ == "SendPhoto"  # the schedule is in the image
    assert "05:00" not in new[0].text  # caption is just a heading so the photo bubble stays compact

    # today's schedule changes
    sg.days[D] = DayData(D, DayStatus.SCHEDULE, make_slots([(32, 38)]))
    engine.rebuild(NOW)
    await jobs.detect_changes(NOW)
    assert "Графік на сьогодні змінився" in s.sent()[-1].text

    # emergency outages
    sg.days[D] = DayData(D, DayStatus.EMERGENCY, None)
    engine.rebuild(NOW)
    await jobs.detect_changes(NOW)
    assert "Оголошено екстрені відключення" in s.sent()[-1].text

    # a rerun with no changes sends nothing
    n = len(s.sent())
    await jobs.detect_changes(NOW)
    assert len(s.sent()) == n


async def test_forget(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    await _onboard(env)
    u = await store.user(CHAT)
    await press(env, "forget")
    await press(env, "forgetok")
    assert await store.user(CHAT) is None
    assert u.pinned_msg in s.deleted


async def test_fuzzy_street_confirm_and_list(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv")

    # Russian spelling plus the street type -> one confident match
    await send_text(env, "проспект лобановского")
    u = await store.user(CHAT)
    assert "Це ваша адреса?" in s.texts[u.panel_msg]
    assert "просп. Лобановського Валерія" in s.texts[u.panel_msg]

    # "No, other options" -> list
    await press(env, "more", "street")
    u = await store.user(CHAT)
    assert "оберіть свою" in s.texts[u.panel_msg] and "3. " in s.texts[u.panel_msg]

    # no street type, several equally good matches -> list right away
    await press(env, "retype", "street")
    await send_text(env, "лобановского 5")
    u = await store.user(CHAT)
    assert "кілька схожих" in s.texts[u.panel_msg] and "Будинок 5" in s.texts[u.panel_msg]

    # street picked but it has no house 5 -> ask for another number
    await press(env, "street", "1240")
    u = await store.user(CHAT)
    assert "Будинок «5» не знайшов" in s.texts[u.panel_msg]

    # no "22б", but 22 and 22А exist -> suggest similar ones
    await send_text(env, "22б")
    u = await store.user(CHAT)
    assert "ось схожі" in s.texts[u.panel_msg]


async def test_house_number_disambiguates(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv")
    await send_text(env, "лобановского 33")
    u = await store.user(CHAT)
    assert "Це ваша адреса?" in s.texts[u.panel_msg]
    assert "просп. Лобановського Валерія, 33" in s.texts[u.panel_msg]


async def test_schedule_is_a_picture(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv")
    await send_text(env, "вул. Хрещатик 22")
    await press(env, "street", "907")
    await press(env, "lbl", "Дім")
    u = await store.user(CHAT)
    assert u.panel_msg in s.photos  # after saving, the panel is the schedule image
    aid = (await store.addresses(CHAT))[0].id

    photo_msg = u.panel_msg
    await press(env, "day", f"{aid}:1")  # "Tomorrow" swaps the same image in place
    u = await store.user(CHAT)
    assert u.panel_msg == photo_msg and "EditMessageMedia" in s.names()
    assert s.texts[photo_msg] == ""  # everything is in the image; no caption keeps the bubble size stable
    edit = [c for c in s.calls if type(c).__name__ == "EditMessageMedia"][-1]
    assert edit.media.media.data[:4] == b"\x89PNG"

    await press(env, "main")  # text panel replaces the photo: new message, photo deleted
    u = await store.user(CHAT)
    assert u.panel_msg not in s.photos and photo_msg in s.deleted


async def test_open_schedule_refreshes_itself(env):
    s: FakeSession = env["session"]
    store: Store = env["store"]
    jobs: Jobs = env["jobs"]
    await send_text(env, "/start")
    await press(env, "add")
    await press(env, "reg", "kyiv")
    await send_text(env, "вул. Хрещатик 22")
    await press(env, "street", "907")
    await press(env, "lbl", "Дім")
    await store.update_user(CHAT, lead_off=0, lead_on=0)  # no reminders; only test the refresh
    u = await store.user(CHAT)
    photo = u.panel_msg

    def edits() -> int:
        return len([c for c in s.calls if type(c).__name__ == "EditMessageMedia"])

    n = edits()
    await jobs.tick(NOW + timedelta(minutes=1))
    assert edits() == n + 1  # image redrawn in place, no new message
    assert (await store.user(CHAT)).panel_msg == photo
    await jobs.tick(NOW + timedelta(minutes=1, seconds=20))
    assert edits() == n + 1  # same minute, left alone

    await press(env, "main")  # left the schedule view; background refresh stops
    await jobs.tick(NOW + timedelta(minutes=2))
    assert edits() == n + 1


async def test_renumbered_street_ids_are_refreshed(env):
    """YASNO renumbered streets: the DB has stale id 911, the live one is 1001. Houses must still resolve."""
    from bot.regions import REGIONS
    svc = env["svc"]
    key = ("kyiv", 0)
    await svc.index.add(key, [Item(911, "вул. Цитадельна")])
    c = next(c for c in svc.index.clusters[key].values() if c.name.endswith("Цитадельна"))
    ids = await svc.index.resolve(svc.addr_api, REGIONS["kyiv"], key, c)
    assert ids == [1001] and 911 not in svc.index.streets[key]
    async with env["store"].c.execute("SELECT id FROM streets WHERE name='вул. Цитадельна'") as cur:
        assert [r[0] for r in await cur.fetchall()] == [1001]
