from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup

from .regions import REGIONS
from .store import MAX_ADDRESSES, Address, User


class Cb(CallbackData, prefix="c", sep="|"):
    a: str          # action
    v: str = ""     # argument


def btn(text: str, a: str, v: str | int = "") -> B:
    return B(text=text, callback_data=Cb(a=a, v=str(v)).pack())


def kb(*rows: list[B]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def chunks(items: list[B], n: int) -> list[list[B]]:
    return [items[i:i + n] for i in range(0, len(items), n)]


def main_kb(addrs: list[Address]) -> InlineKeyboardMarkup:
    if not addrs:
        return kb([btn("➕ Додати адресу", "add")], [btn("❓ Як це працює", "help")])
    first = addrs[0].id
    return kb(
        [btn("📅 Сьогодні", "day", f"{first}:0"), btn("📆 Завтра", "day", f"{first}:1")],
        [btn("📍 Мої адреси", "addrs"), btn("⚙️ Налаштування", "set")],
        [btn("🧠 Джерела", "src", first), btn("❓ Довідка", "help")],
    )


def day_kb(addrs: list[Address], current: Address, offset: int) -> InlineKeyboardMarkup:
    rows: list[list[B]] = []
    other = 1 - offset
    rows.append([
        btn("📆 Завтра ▶" if offset == 0 else "◀ Сьогодні", "day", f"{current.id}:{other}"),
        btn("🔄 Оновити", "day", f"{current.id}:{offset}:r"),
    ])
    if len(addrs) > 1:
        rows += chunks(
            [btn(("• " if a.id == current.id else "") + a.label, "day", f"{a.id}:{offset}") for a in addrs], 3
        )
    rows.append([btn("🧠 Джерела", "src", current.id), btn("🏠 Меню", "main")])
    return kb(*rows)


def back_kb(to: str = "main", v: str | int = "") -> InlineKeyboardMarkup:
    return kb([btn("◀ Назад", to, v)])


def pinned_kb() -> InlineKeyboardMarkup:
    return kb([btn("📅 Графік", "open"), btn("🔄 Оновити", "pinref")])


def notif_kb(address_id: int, offset: int = 0) -> InlineKeyboardMarkup:
    return kb([btn("📅 Відкрити графік", "openday", f"{address_id}:{offset}"), btn("✖️ Прибрати", "dismiss")])


def regions_kb() -> InlineKeyboardMarkup:
    rows = [[btn(r.title, "reg", r.id)] for r in REGIONS.values()]
    rows.append([btn("✖️ Скасувати", "main")])
    return kb(*rows)


def search_kb(items: list[tuple[str, str, str]], region_id: str, retype: str | None = None) -> InlineKeyboardMarkup:
    """items: (text, action, argument)."""
    rows = [[btn(t[:60], a, v)] for t, a, v in items]
    if retype:
        rows.append([btn("✏️ Ввести інакше", "retype", retype)])
    rows.append([btn("🔢 Я знаю свою чергу", "manual", region_id)])
    rows.append([btn("✖️ Скасувати", "main")])
    return kb(*rows)


def confirm_found_kb(kind: str, item_id: int, has_more: bool, region_id: str) -> InlineKeyboardMarkup:
    rows = [[btn("✅ Так, це моя" if kind == "street" else "✅ Так", kind, item_id)]]
    second = []
    if has_more:
        second.append(btn("📋 Інші варіанти", "more", kind))
    second.append(btn("✏️ Ввести інакше", "retype", kind))
    rows.append(second)
    rows.append([btn("🔢 Я знаю свою чергу", "manual", region_id), btn("✖️ Скасувати", "main")])
    return kb(*rows)


def confirm_house_kb(house_id: int, region_id: str) -> InlineKeyboardMarkup:
    return kb(
        [btn("✅ Так, це моя", "house", house_id)],
        [btn("✏️ Інший будинок", "retype_house"), btn("✖️ Скасувати", "main")],
    )


def houses_kb(items: list[tuple[str, str]], region_id: str) -> InlineKeyboardMarkup:
    rows = chunks([btn(t[:20], "house", v) for t, v in items], 4)
    rows.append([btn("🔢 Я знаю свою чергу", "manual", region_id)])
    rows.append([btn("✖️ Скасувати", "main")])
    return kb(*rows)


def prompt_kb(region_id: str) -> InlineKeyboardMarkup:
    return kb([btn("🔢 Я знаю свою чергу", "manual", region_id)], [btn("✖️ Скасувати", "main")])


def groups_kb(groups: list[str], action: str, check_url: str | None, cancel: str = "main") -> InlineKeyboardMarkup:
    per_row = 6 if all(g.endswith(".1") for g in groups) and len(groups) > 12 else 4
    rows = chunks([btn(g, action, g) for g in groups], per_row)
    if check_url:
        rows.append([B(text="🔎 Дізнатися свою чергу на сайті", url=check_url)])
    rows.append([btn("✖️ Скасувати", cancel)])
    return kb(*rows)


LABELS = [("🏠 Дім", "Дім"), ("🏢 Робота", "Робота"), ("👪 Батьки", "Батьки"), ("🏡 Дача", "Дача")]


def labels_kb(taken: set[str]) -> InlineKeyboardMarkup:
    items = [btn(t, "lbl", v) for t, v in LABELS if v not in taken]
    rows = chunks(items, 2)
    rows.append([btn("✏️ Своя назва", "lblc")])
    return kb(*rows)


def addrs_kb(addrs: list[Address]) -> InlineKeyboardMarkup:
    rows = [[btn(("⭐ " if i == 0 else "📍 ") + a.label + f" · {a.grp}", "addr", a.id)] for i, a in enumerate(addrs)]
    if len(addrs) < MAX_ADDRESSES:
        rows.append([btn("➕ Додати адресу", "add")])
    rows.append([btn("🏠 Меню", "main")])
    return kb(*rows)


def addr_kb(a: Address, is_primary: bool) -> InlineKeyboardMarkup:
    rows = [[btn("📅 Графік", "day", f"{a.id}:0")]]
    if a.map_url:
        rows[0].append(B(text="🗺 На карті", url=a.map_url))
    if not is_primary:
        rows.append([btn("⭐ Зробити основною", "primary", a.id)])
    rows.append([btn("✏️ Перейменувати", "rename", a.id), btn("🔢 Змінити чергу", "regroup", a.id)])
    rows.append([
        btn("🔔 Увімкнути сповіщення" if a.muted else "🔕 Вимкнути сповіщення", "mute", a.id),
        btn("🗑 Видалити", "del", a.id),
    ])
    rows.append([btn("◀ До адрес", "addrs")])
    return kb(*rows)


def confirm_kb(yes: tuple[str, str, str | int], no: tuple[str, str, str | int]) -> InlineKeyboardMarkup:
    return kb([btn(*yes), btn(*no)])


def settings_kb(u: User) -> InlineKeyboardMarkup:
    return kb(
        [btn("⏰ Перед вимкненням", "setk", "lead_off")],
        [btn("💡 Перед увімкненням", "setk", "lead_on")],
        [btn("🔄 Зміни графіка", "setk", "notify_changes"), btn("🌙 Тихі години", "setk", "quiet")],
        [btn("☀️ Ранковий графік", "setk", "morning"), btn("📌 Закріплення", "setk", "pin")],
        [btn("🗑 Видалити мої дані", "forget")],
        [btn("🏠 Меню", "main")],
    )
