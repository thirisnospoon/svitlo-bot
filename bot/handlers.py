"""Message and callback handlers."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from html import escape
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, TelegramObject

from . import chart, render
from . import keyboards as K
from .config import TZ, Config
from .engine import Engine
from .regions import REGIONS
from .store import MAX_ADDRESSES, Store, User
from .tg import Tg
from .ui import UI

log = logging.getLogger(__name__)
router = Router(name="main")

MANUAL_REFRESH_MIN = timedelta(seconds=60)


class Add(StatesGroup):
    city = State()
    street = State()
    house = State()
    label = State()


class Edit(StatesGroup):
    rename = State()


# ---------- middleware: register / refresh the user ----------
class UserMiddleware(BaseMiddleware):
    def __init__(self, store: Store):
        self.store = store

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        frm = getattr(event, "from_user", None)
        chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
        if chat is not None and chat.type != "private":
            return None  # private chats only
        if frm is not None and not frm.is_bot:
            data["user"] = await self.store.touch_user(frm.id, frm.first_name or "", frm.username)
        return await handler(event, data)


# ---------- helpers ----------
def now() -> datetime:
    return datetime.now(TZ)


async def show(
    ui: UI, user: User, text: str, markup: InlineKeyboardMarkup | None, cb: CallbackQuery | None = None,
    fresh: bool = False, photo: bytes | None = None,
) -> None:
    if cb is not None and (cb.message is None or cb.message.message_id != user.panel_msg):
        fresh = True
    await ui.panel(user.chat_id, text, markup, fresh=fresh, photo=photo)


async def tidy(msg: Message, tg: Tg) -> None:
    """Delete the user's message to keep the chat clean."""
    await tg.delete(msg.chat.id, msg.message_id)




async def main_screen(user: User, store: Store, engine: Engine) -> tuple[str, InlineKeyboardMarkup]:
    addrs = await store.addresses(user.chat_id)
    return render.main_view(user, addrs, engine, now()), K.main_kb(addrs)


async def day_screen(
    user: User, store: Store, engine: Engine, address_id: int | None, offset: int
) -> tuple[str, InlineKeyboardMarkup, bytes | None]:
    """Caption text, keyboard and the schedule chart (today + tomorrow)."""
    addrs = await store.addresses(user.chat_id)
    if not addrs:
        return render.welcome_text(user), K.main_kb([]), None
    a = next((x for x in addrs if x.id == address_id), addrs[0])
    t = now()
    d = t.date() + timedelta(days=offset)
    m = engine.get(a.region, a.grp)
    png = await chart_png(a, m, t, offset)
    text = "" if png else render.day_view(a, m, d, t)  # the chart already shows everything
    return text, K.day_kb(addrs, a, offset), png


async def chart_png(a, m, t: datetime, offset: int = 0) -> bytes | None:
    try:
        return await asyncio.to_thread(chart.schedule_png, a.label, a.region, a.grp, m, t, offset)
    except Exception:  # noqa: BLE001 — fall back to a text reply
        log.exception("Failed to render schedule chart")
        return None


# ---------- commands ----------
@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(msg: Message, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await state.clear()
    await tidy(msg, tg)
    addrs = await store.addresses(user.chat_id)
    if not addrs:
        await ui.panel(user.chat_id, render.welcome_text(user), K.main_kb([]), fresh=True)
        return
    await ui.sync_pinned(user.chat_id, now())
    text, markup = await main_screen(user, store, engine)
    await ui.panel(user.chat_id, text, markup, fresh=True)


@router.message(Command("today", "tomorrow", "now"))
async def cmd_day(msg: Message, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await state.clear()
    await tidy(msg, tg)
    offset = 1 if (msg.text or "").startswith("/tomorrow") else 0
    text, markup, png = await day_screen(user, store, engine, None, offset)
    await ui.panel(user.chat_id, text, markup, fresh=True, photo=png)
    if png:
        ui.mark_live(user.chat_id, None, offset, now())


@router.message(Command("addresses"))
async def cmd_addresses(msg: Message, state: FSMContext, user: User, store: Store, ui: UI, tg: Tg) -> None:
    await state.clear()
    await tidy(msg, tg)
    addrs = await store.addresses(user.chat_id)
    await ui.panel(user.chat_id, addresses_text(addrs), K.addrs_kb(addrs), fresh=True)


@router.message(Command("settings"))
async def cmd_settings(msg: Message, state: FSMContext, user: User, ui: UI, tg: Tg) -> None:
    await state.clear()
    await tidy(msg, tg)
    await ui.panel(user.chat_id, render.settings_view(user), K.settings_kb(user), fresh=True)


@router.message(Command("help"))
async def cmd_help(msg: Message, user: User, ui: UI, tg: Tg) -> None:
    await tidy(msg, tg)
    await ui.panel(user.chat_id, render.HELP, K.back_kb(), fresh=True)


@router.message(Command("stats"))
async def cmd_stats(msg: Message, user: User, store: Store, engine: Engine, config: Config, ui: UI, tg: Tg) -> None:
    await tidy(msg, tg)
    if user.chat_id not in config.admin_ids:
        return
    st = await store.stats()
    lines = [
        "📊 <b>Статистика</b>",
        f"Користувачів: {st['users']} (активних {st['active']})",
        "Адрес за регіонами: " + (", ".join(f"{REGIONS[r].short}: {n}" for r, n in st["by_region"].items()) or "—"),
        "",
        "<b>Джерела:</b>",
    ]
    for h in engine.health.values():
        state_txt = "✅" if h.ok else f"❌ {escape(h.last_error or '')}"
        last = render.hm(h.last_ok) if h.last_ok else "—"
        lines.append(f"{h.source}/{h.region}: {state_txt} (ok {last})")
    if engine.last_refresh:
        lines.append(f"\nОстаннє оновлення: {render.hm(engine.last_refresh)}")
    await ui.panel(user.chat_id, "\n".join(lines), K.back_kb(), fresh=True)


# ---------- service messages ----------
@router.message(F.pinned_message)
async def on_pinned_service(msg: Message, tg: Tg) -> None:
    # Drop the "bot pinned a message" notice so it doesn't clutter the chat
    await tidy(msg, tg)


# ---------- navigation ----------
@router.callback_query(K.Cb.filter(F.a == "main"))
async def cb_main(cb: CallbackQuery, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI) -> None:
    await state.clear()
    text, markup = await main_screen(user, store, engine)
    await show(ui, user, text, markup, cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "open"))
async def cb_open(cb: CallbackQuery, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI) -> None:
    await state.clear()
    text, markup, png = await day_screen(user, store, engine, None, 0)
    await ui.panel(user.chat_id, text, markup, fresh=True, photo=png)
    if png:
        ui.mark_live(user.chat_id, None, 0, now())
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "help"))
async def cb_help(cb: CallbackQuery, user: User, ui: UI) -> None:
    await show(ui, user, render.HELP, K.back_kb(), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a.in_({"day", "openday"})))
async def cb_day(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI) -> None:
    await state.clear()
    parts = callback_data.v.split(":")
    aid = int(parts[0]) if parts and parts[0].isdigit() else None
    offset = 1 if len(parts) > 1 and parts[1] == "1" else 0
    toast = None
    if len(parts) > 2 and parts[2] == "r":
        if engine.last_refresh is None or now() - engine.last_refresh > MANUAL_REFRESH_MIN:
            await cb.answer("Оновлюю…")
            await engine.refresh()
            toast = ""
        else:
            toast = "Дані щойно оновлювались ✅"
    text, markup, png = await day_screen(user, store, engine, aid, offset)
    await show(ui, user, text, markup, cb, fresh=callback_data.a == "openday", photo=png)
    if png:
        ui.mark_live(user.chat_id, aid, offset, now())
    if toast != "":
        await cb.answer(toast or None)


@router.callback_query(K.Cb.filter(F.a == "src"))
async def cb_sources(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, engine: Engine, ui: UI) -> None:
    addrs = await store.addresses(user.chat_id)
    a = next((x for x in addrs if str(x.id) == callback_data.v), addrs[0] if addrs else None)
    if a is None:
        await cb.answer()
        return
    text = render.sources_view(a, engine.get(a.region, a.grp), engine, now())
    await show(ui, user, text, K.back_kb("day", f"{a.id}:0"), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "pinref"))
async def cb_pin_refresh(cb: CallbackQuery, user: User, engine: Engine, ui: UI) -> None:
    if engine.last_refresh is None or now() - engine.last_refresh > MANUAL_REFRESH_MIN:
        await cb.answer("Оновлюю…")
        await engine.refresh()
        await ui.sync_pinned(user.chat_id, now())
        return
    await ui.sync_pinned(user.chat_id, now())
    await cb.answer("Статус актуальний ✅")


@router.callback_query(K.Cb.filter(F.a == "dismiss"))
async def cb_dismiss(cb: CallbackQuery, user: User, store: Store, tg: Tg) -> None:
    if cb.message:
        await tg.delete(user.chat_id, cb.message.message_id)
        await store.untrack(user.chat_id, cb.message.message_id)
    await cb.answer()


# ---------- adding an address ----------
@router.callback_query(K.Cb.filter(F.a == "add"))
async def cb_add(cb: CallbackQuery, state: FSMContext, user: User, store: Store, ui: UI) -> None:
    await state.clear()
    if len(await store.addresses(user.chat_id)) >= MAX_ADDRESSES:
        await cb.answer(f"Можна зберегти до {MAX_ADDRESSES} адрес", show_alert=True)
        return
    await show(ui, user, "🗺 <b>Де ця адреса?</b>\n\nОберіть регіон:", K.regions_kb(), cb)
    await cb.answer()


def street_prompt(region_id: str, city: str | None = None) -> str:
    where = f" у {escape(city)}" if city else ""
    example = "Хрещатик 22" if region_id == "kyiv" else "Гоголя 15"
    return (
        f"🏠 <b>Напишіть вулицю{where}</b>\n\n"
        f"Можна одразу з номером будинку, наприклад: <i>{example}</i>"
    )


@router.callback_query(K.Cb.filter(F.a == "reg"))
async def cb_region(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, engine: Engine, ui: UI) -> None:
    region = REGIONS.get(callback_data.v)
    if region is None:
        await cb.answer()
        return
    await state.set_data({"region": region.id})
    if region.address_lookup and region.has_cities:
        await state.set_state(Add.city)
        await show(ui, user, "🏙 <b>Напишіть населений пункт</b>\n\nНаприклад: <i>Дніпро</i>", K.prompt_kb(region.id), cb)
    elif region.address_lookup:
        await state.set_state(Add.street)
        await show(ui, user, street_prompt(region.id), K.prompt_kb(region.id), cb)
    else:
        await show_group_picker(cb, user, engine, ui, region.id, "grp")
    await cb.answer()


async def show_group_picker(cb: CallbackQuery | None, user: User, engine: Engine, ui: UI, region_id: str, action: str, cancel: str = "main", prefix: str = "") -> None:
    region = REGIONS[region_id]
    text = (
        f"{prefix}🔢 <b>Оберіть свою чергу</b> ({region.title})\n\n"
        "Номер черги вказано на сайті оператора або в його чат-боті. "
        "Кнопка нижче відкриє сайт, де її можна знайти за адресою."
    )
    await show(ui, user, text, K.groups_kb(engine.groups(region_id), action, region.check_url, cancel), cb)


@router.callback_query(K.Cb.filter(F.a == "manual"))
async def cb_manual(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, engine: Engine, ui: UI) -> None:
    data = await state.get_data()
    region_id = data.get("region") or callback_data.v
    if region_id not in REGIONS:
        await cb.answer()
        return
    await state.set_state(None)
    await state.update_data(region=region_id)
    await show_group_picker(cb, user, engine, ui, region_id, "grp")
    await cb.answer()


def lookup_down_text() -> str:
    return (
        "😕 Сервіс пошуку адрес зараз не відповідає.\n\n"
        "Спробуйте трохи пізніше або оберіть чергу вручну."
    )


@router.callback_query(K.Cb.filter(F.a == "grp"))
async def cb_group(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, svc) -> None:
    from .address_flow import ask_label

    data = await state.get_data()
    group = callback_data.v
    if "region" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    if data.get("regroup_id"):
        await store.update_address(user.chat_id, int(data["regroup_id"]), grp=group)
        await state.clear()
        await ui.sync_pinned(user.chat_id, now())
        await cb.answer(f"Чергу змінено на {group}")
        await show_card(cb, user, store, engine, ui, int(data["regroup_id"]))
        return
    await cb.answer()
    await ask_label(user, state, svc, group)


@router.callback_query(K.Cb.filter(F.a == "lbl"))
async def cb_label(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await cb.answer()
    await save_address(user, state, store, engine, ui, callback_data.v)


@router.callback_query(K.Cb.filter(F.a == "lblc"))
async def cb_label_custom(cb: CallbackQuery, state: FSMContext, user: User, ui: UI) -> None:
    await state.set_state(Add.label)
    await show(ui, user, "✏️ Напишіть назву для адреси (до 20 символів):", K.back_kb(), cb)
    await cb.answer()


@router.message(StateFilter(Add.label), F.text)
async def on_label(msg: Message, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await tidy(msg, tg)
    label = " ".join((msg.text or "").split())[:20] or "Адреса"
    await save_address(user, state, store, engine, ui, label)


async def save_address(user: User, state: FSMContext, store: Store, engine: Engine, ui: UI, label: str) -> None:
    data = await state.get_data()
    if "group" not in data or "region" not in data:
        await state.clear()
        return
    if len(await store.addresses(user.chat_id)) >= MAX_ADDRESSES:
        await state.clear()
        await ui.panel(user.chat_id, f"Можна зберегти до {MAX_ADDRESSES} адрес.", K.back_kb("addrs"))
        return
    aid = await store.add_address(
        user.chat_id,
        label=label,
        region=data["region"],
        grp=data["group"],
        city=data.get("city_name"),
        street=data.get("street_name"),
        house=data.get("house_name"),
        lat=data.get("lat"),
        lon=data.get("lon"),
    )
    await state.clear()
    # Pin the status first so the panel ends up at the bottom of the chat
    await ui.sync_pinned(user.chat_id, now(), force=True)
    addrs = await store.addresses(user.chat_id)
    a = next(x for x in addrs if x.id == aid)
    t = now()
    m = engine.get(a.region, a.grp)
    png = await chart_png(a, m, t)
    if png:
        text = f"🎉 Адресу «{escape(label)}» збережено"
    else:
        text = (
            f"🎉 Адресу «{escape(label)}» збережено!\n"
            "Вгорі чату закріплено статус — він оновлюватиметься сам.\n\n"
            + render.day_view(a, m, t.date(), t)
        )
    await ui.panel(user.chat_id, text, K.day_kb(addrs, a, 0), fresh=True, photo=png)
    if png:
        ui.mark_live(user.chat_id, aid, 0, t)


# ---------- my addresses ----------
def addresses_text(addrs) -> str:
    if not addrs:
        return "📍 <b>Мої адреси</b>\n\nПоки що жодної. Додайте першу 👇"
    lines = ["📍 <b>Мої адреси</b>", ""]
    for i, a in enumerate(addrs):
        star = "⭐ " if i == 0 else "• "
        street = f" — {escape(a.street_line)}" if a.street_line else ""
        lines.append(f"{star}<b>{escape(a.label)}</b>: {REGIONS[a.region].short}, черга {a.grp}{street}")
    lines.append("")
    lines.append("<i>⭐ — основна адреса: її графік відкривається першим.</i>")
    return "\n".join(lines)


@router.callback_query(K.Cb.filter(F.a == "addrs"))
async def cb_addrs(cb: CallbackQuery, state: FSMContext, user: User, store: Store, ui: UI) -> None:
    await state.clear()
    addrs = await store.addresses(user.chat_id)
    await show(ui, user, addresses_text(addrs), K.addrs_kb(addrs), cb)
    await cb.answer()


async def show_card(cb: CallbackQuery | None, user: User, store: Store, engine: Engine, ui: UI, aid: int) -> None:
    addrs = await store.addresses(user.chat_id)
    a = next((x for x in addrs if x.id == aid), None)
    if a is None:
        await show(ui, user, addresses_text(addrs), K.addrs_kb(addrs), cb)
        return
    primary = addrs[0].id == a.id
    await show(ui, user, render.address_card(a, engine, now(), primary), K.addr_kb(a, primary), cb)


@router.callback_query(K.Cb.filter(F.a == "addr"))
async def cb_addr(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI) -> None:
    await state.clear()
    await show_card(cb, user, store, engine, ui, int(callback_data.v or 0))
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "primary"))
async def cb_primary(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, engine: Engine, ui: UI) -> None:
    aid = int(callback_data.v)
    await store.make_primary(user.chat_id, aid)
    await ui.sync_pinned(user.chat_id, now())
    await show_card(cb, user, store, engine, ui, aid)
    await cb.answer("Тепер це основна адреса ⭐")


@router.callback_query(K.Cb.filter(F.a == "mute"))
async def cb_mute(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, engine: Engine, ui: UI) -> None:
    aid = int(callback_data.v)
    a = await store.address(user.chat_id, aid)
    if a:
        await store.update_address(user.chat_id, aid, muted=0 if a.muted else 1)
        await cb.answer("Сповіщення увімкнено 🔔" if a.muted else "Сповіщення вимкнено 🔕")
    await show_card(cb, user, store, engine, ui, aid)


@router.callback_query(K.Cb.filter(F.a == "rename"))
async def cb_rename(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, ui: UI) -> None:
    await state.set_state(Edit.rename)
    await state.update_data(rename_id=int(callback_data.v))
    await show(ui, user, "✏️ Напишіть нову назву (до 20 символів):", K.back_kb("addr", callback_data.v), cb)
    await cb.answer()


@router.message(StateFilter(Edit.rename), F.text)
async def on_rename(msg: Message, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await tidy(msg, tg)
    data = await state.get_data()
    await state.clear()
    aid = int(data.get("rename_id") or 0)
    label = " ".join((msg.text or "").split())[:20]
    if aid and label:
        await store.update_address(user.chat_id, aid, label=label)
        await ui.sync_pinned(user.chat_id, now())
    await show_card(None, user, store, engine, ui, aid)


@router.callback_query(K.Cb.filter(F.a == "regroup"))
async def cb_regroup(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI) -> None:
    a = await store.address(user.chat_id, int(callback_data.v))
    if a is None:
        await cb.answer()
        return
    await state.clear()
    await state.update_data(region=a.region, regroup_id=a.id)
    await show_group_picker(cb, user, engine, ui, a.region, "grp", cancel="addrs")
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "del"))
async def cb_delete(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, ui: UI) -> None:
    a = await store.address(user.chat_id, int(callback_data.v))
    if a is None:
        await cb.answer()
        return
    await show(
        ui, user, f"🗑 Видалити адресу «{escape(a.label)}»?",
        K.confirm_kb(("Так, видалити", "delok", a.id), ("Ні", "addr", a.id)), cb,
    )
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "delok"))
async def cb_delete_ok(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, ui: UI, tg: Tg) -> None:
    aid = int(callback_data.v)
    await store.delete_address(user.chat_id, aid)
    for t in await store.tracked(user.chat_id):
        if t.kind.split(":")[1:2] == [str(aid)]:
            await tg.delete(user.chat_id, t.message_id)
            await store.untrack(user.chat_id, t.message_id)
    await ui.sync_pinned(user.chat_id, now(), force=True)
    addrs = await store.addresses(user.chat_id)
    await show(ui, user, addresses_text(addrs), K.addrs_kb(addrs), cb)
    await cb.answer("Адресу видалено")


# ---------- settings ----------
LEADS = [0, 5, 10, 15, 30, 60]
MORNINGS = [-1, 6 * 60, 7 * 60, 8 * 60, 9 * 60]


def _next(values: list[int], cur: int) -> int:
    return values[(values.index(cur) + 1) % len(values)] if cur in values else values[0]


@router.callback_query(K.Cb.filter(F.a == "set"))
async def cb_settings(cb: CallbackQuery, state: FSMContext, user: User, ui: UI) -> None:
    await state.clear()
    await show(ui, user, render.settings_view(user), K.settings_kb(user), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "setk"))
async def cb_setting_key(cb: CallbackQuery, callback_data: K.Cb, user: User, store: Store, ui: UI) -> None:
    key = callback_data.v
    if key in ("lead_off", "lead_on"):
        value = _next(LEADS, getattr(user, key))
    elif key == "morning":
        value = _next(MORNINGS, user.morning)
    elif key in ("notify_changes", "quiet", "pin"):
        value = 0 if getattr(user, key) else 1
    else:
        await cb.answer()
        return
    await store.update_user(user.chat_id, **{key: value})
    user = await store.user(user.chat_id)  # type: ignore[assignment]
    if key == "pin":
        await ui.sync_pinned(user.chat_id, now(), force=True)
        # A new pinned message may land below the panel; resend the panel to keep it last
        await ui.panel(user.chat_id, render.settings_view(user), K.settings_kb(user), fresh=bool(value))
    else:
        await show(ui, user, render.settings_view(user), K.settings_kb(user), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "forget"))
async def cb_forget(cb: CallbackQuery, user: User, ui: UI) -> None:
    await show(
        ui, user,
        "🗑 <b>Видалити всі ваші дані?</b>\n\nАдреси, налаштування і повідомлення бота буде видалено. Це не можна скасувати.",
        K.confirm_kb(("Так, видалити все", "forgetok", ""), ("Ні", "set", "")), cb,
    )
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "forgetok"))
async def cb_forget_ok(cb: CallbackQuery, state: FSMContext, user: User, store: Store, tg: Tg) -> None:
    await state.clear()
    for t in await store.tracked(user.chat_id):
        await tg.delete(user.chat_id, t.message_id)
    if user.pinned_msg:
        await tg.unpin(user.chat_id, user.pinned_msg)
        await tg.delete(user.chat_id, user.pinned_msg)
    await tg.delete(user.chat_id, user.panel_msg)
    await store.delete_user(user.chat_id)
    await cb.answer("Дані видалено")
    await tg.send(user.chat_id, "✅ Ваші дані видалено. Щоб почати знову — /start", silent=True)


# ---------- any other text ----------
@router.message(F.text)
async def on_text(msg: Message, state: FSMContext, user: User, store: Store, engine: Engine, ui: UI, tg: Tg) -> None:
    await tidy(msg, tg)
    text, markup = await main_screen(user, store, engine)
    await ui.panel(user.chat_id, text, markup, fresh=True)


@router.message()
async def on_other(msg: Message, tg: Tg) -> None:
    await tidy(msg, tg)
