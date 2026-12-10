"""User-facing message texts (Ukrainian)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from html import escape

from .config import TZ
from .engine import Engine
from .models import SLOT_MIN, DayStatus, MergedDay, MergedGroup, S
from .regions import REGIONS, SOURCE_DESCRIPTIONS, SOURCE_TITLES
from .store import Address, User
from .timeline import NowInfo, intervals, now_info, off_minutes, slot_index

WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
          "вересня", "жовтня", "листопада", "грудня"]

DOT = {S.ON: "🟢", S.OFF: "🔴", S.MAYBE: "🟡"}


# ---------- small formatters ----------
def hm(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%H:%M")


def slot_hm(idx: int) -> str:
    m = idx * SLOT_MIN
    return f"{m // 60:02d}:{m % 60:02d}"


def duration(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    if h and m:
        return f"{h} год {m} хв"
    if h:
        return f"{h} год"
    return f"{m} хв"


def day_title(d: date, today: date) -> str:
    base = f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"
    if d == today:
        return f"Сьогодні, {base}"
    if d == today + timedelta(days=1):
        return f"Завтра, {base}"
    return base[0].upper() + base[1:]


def when(dt: datetime, now: datetime) -> str:
    dt = dt.astimezone(TZ)
    d0 = now.astimezone(TZ).date()
    if dt.date() == d0:
        return hm(dt)
    if dt.date() == d0 + timedelta(days=1):
        return "00:00" if (dt.hour, dt.minute) == (0, 0) else f"завтра {hm(dt)}"
    return f"{dt.day} {MONTHS[dt.month - 1]} {hm(dt)}"


def group_name(region_id: str, grp: str) -> str:
    return f"черга {grp}"


def src_list(sources: list[str]) -> str:
    names = [SOURCE_TITLES.get(s, s) for s in sources]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " і " + names[-1]


def address_title(a: Address) -> str:
    return f"{escape(a.label)} · {group_name(a.region, a.grp)} · {REGIONS[a.region].short}"


# ---------- current state ----------
def state_phrase(info: NowInfo, now: datetime) -> tuple[str, str]:
    """Return (emoji, phrase), e.g. ('🟢', 'світло є до 18:00')."""
    if info.state is None:
        if info.status == DayStatus.EMERGENCY:
            return "🚨", "екстрені відключення — графік не діє"
        if info.status == DayStatus.WAITING:
            return "⚪", "графік ще не опубліковано"
        return "⚪", "немає даних про графік"

    until = when(info.until, now) if info.until else ""
    if info.state == S.ON:
        if info.next_state is None:
            text = "світло є, відключень за графіком не заплановано"
        elif info.next_state == S.MAYBE:
            text = f"світло є, можливе відключення о {until}"
        else:
            text = f"світло є до {until}"
        emoji = "🟢"
    elif info.state == S.OFF:
        if info.next_state is None:
            text = "світла немає (до кінця відомого графіка)"
        elif info.next_state == S.MAYBE:
            text = f"світла немає до {until}, далі — можливо"
        else:
            text = f"світла немає до {until}"
        emoji = "🔴"
    else:
        text = f"можливе відключення до {until}" if info.next_state is not None else "можливе відключення"
        emoji = "🟡"
    if info.emergency:
        return "🚨", f"екстрені відключення · за графіком {text}"
    return emoji, text


def pinned_text(user: User, addrs: list[Address], engine: Engine, now: datetime) -> str:
    """Pinned status text. Holds only rarely changing info to keep Telegram edits to a minimum."""
    if not addrs:
        return "⚪ Додайте адресу, щоб бачити, чи є світло"
    lines: list[str] = []
    if len(addrs) == 1:
        a = addrs[0]
        emoji, phrase = state_phrase(now_info(engine.get(a.region, a.grp), now), now)
        lines.append(f"{emoji} {phrase[0].upper()}{phrase[1:]}")
        lines.append(f"📍 {address_title(a)}")
    else:
        for a in addrs:
            emoji, phrase = state_phrase(now_info(engine.get(a.region, a.grp), now), now)
            lines.append(f"{emoji} <b>{escape(a.label)}</b>: {phrase}")
    stale = any((m := engine.get(a.region, a.grp)) is None or m.stale for a in addrs)
    lines.append("")
    lines.append("⚠️ Джерела зараз недоступні — дані можуть бути застарілими" if stale else "🕐 Статус за графіком, оновлюється автоматично")
    return "\n".join(lines)


# ---------- daily schedule ----------
CAPTION_MAX = 1024


def caption(text: str, limit: int = CAPTION_MAX) -> str:
    """Fit text into a photo caption. Cuts on whole lines, since every line closes its own tags."""
    if len(text) <= limit:
        return text
    out, n = [], 0
    for ln in text.split("\n"):
        if n + len(ln) + 1 > limit - 2:
            break
        out.append(ln)
        n += len(ln) + 1
    return "\n".join(out).rstrip() + "\n…"


def _sources_lines(md: MergedDay, m: MergedGroup) -> list[str]:
    out: list[str] = []
    if md.slots is None:
        return out
    upd = m.per_source.get(md.primary or "")
    upd_txt = f" · оновлено {hm(upd.updated_at)}" if upd and upd.updated_at else ""
    if md.agree:
        out.append(f"✅ Збігається у {src_list([md.primary or ''] + md.agree)}{upd_txt}")
    elif md.only:
        out.append(f"⚡ Поки що графік є лише у {src_list(md.only)}{upd_txt}")
    else:
        out.append(f"ℹ️ Джерело: {src_list([md.primary or ''])}{upd_txt}")
    if md.conflicts:
        spans = ", ".join(f"{slot_hm(a)}–{slot_hm(b)}" for a, b in md.conflicts[:4])
        out.append(f"⚠️ Джерела розходяться ({spans}) — ці проміжки позначено жовтим")
    if md.lagging:
        out.append(f"🔄 {src_list(md.lagging)} ще показує старішу версію графіка")
    return out


def day_view(a: Address, m: MergedGroup | None, d: date, now: datetime) -> str:
    today = now.astimezone(TZ).date()
    lines = [f"📍 <b>{escape(a.label)}</b> · {group_name(a.region, a.grp)} · {REGIONS[a.region].short}"]
    lines.append(f"📅 <b>{day_title(d, today)}</b>")
    lines.append("")
    md = m.day(d) if m else None
    if md is None or md.slots is None:
        if md and md.status == DayStatus.EMERGENCY:
            lines.append("🚨 <b>Діють екстрені відключення.</b> Графіки зараз не застосовуються — "
                         "світло можуть вимкнути будь-коли без попередження.")
        elif d > today:
            lines.append("⏳ Графік на завтра ще не опубліковано.\nЩойно він зʼявиться в будь-якому з джерел — я одразу надішлю.")
        else:
            lines.append("⚪ Немає даних про графік для цієї черги.")
        lines += _notice_lines(m)
        return "\n".join(lines)

    slots = md.slots
    if md.status == DayStatus.EMERGENCY:
        lines.append(f"🚨 <b>{src_list(md.emergency_by)}: діють екстрені відключення</b> — графік нижче може не виконуватись.")
        lines.append("")
    off = off_minutes(slots, S.OFF)
    maybe = off_minutes(slots, S.MAYBE)
    if off == 0 and maybe == 0:
        lines.append("🎉 Відключень за графіком не заплановано.")
    else:
        cur = slot_index(now) if d == today else -1
        for s, e, st in intervals(slots):
            label = slot_hm(s) + "–" + ("24:00" if e == 48 else slot_hm(e))
            tail = ""
            if st != S.ON:
                tail = f" · {duration((e - s) * SLOT_MIN)}"
                if st == S.MAYBE:
                    tail += " (можливо)"
            mark = "  ◀ <i>зараз</i>" if s <= cur < e else ""
            past = d == today and e <= cur
            row = f"{DOT[st]} {label}{tail}{mark}"
            lines.append(f"<s>{row}</s>" if past else row)
        lines.append("")
        summary = f"Без світла: <b>{duration(off)}</b>"
        if maybe:
            summary += f" · можливо ще {duration(maybe)}"
        lines.append(summary)
    lines.append("")
    lines += _sources_lines(md, m)  # type: ignore[arg-type]
    lines += _notice_lines(m)
    return "\n".join(lines)


def day_caption(m: MergedGroup | None, d: date, now: datetime) -> str:
    """Caption for the schedule image. Hours, group, date and totals are already drawn,
    so this only covers where the schedule came from and source notices."""
    today = now.astimezone(TZ).date()
    md = m.day(d) if m else None
    lines: list[str] = []
    if md is not None and md.slots is not None:
        lines += _sources_lines(md, m)  # type: ignore[arg-type]
    elif d > today and not (md and md.status == DayStatus.EMERGENCY):
        lines.append("⏳ Щойно графік зʼявиться в будь-якому з джерел — одразу надішлю.")
    lines += _notice_lines(m)
    return "\n".join(lines).strip()


def _notice_lines(m: MergedGroup | None) -> list[str]:
    if not m or not m.notices:
        return []
    out = [""]
    seen = set()
    for src, text in m.notices:
        t = " ".join(text.split())
        if t in seen:
            continue
        seen.add(t)
        if len(t) > 350:
            t = t[:347] + "…"
        out.append(f"📢 <i>{escape(SOURCE_TITLES.get(src, src))}: {escape(t)}</i>")
    if m.stale:
        out.append("⚠️ Джерела зараз недоступні — показано останні отримані дані.")
    return out


# ---------- main menu ----------
def main_view(user: User, addrs: list[Address], engine: Engine, now: datetime) -> str:
    if not addrs:
        return welcome_text(user)
    lines = ["⚡ <b>Світло</b> — графіки відключень", ""]
    for a in addrs:
        m = engine.get(a.region, a.grp)
        emoji, phrase = state_phrase(now_info(m, now), now)
        lines.append(f"📍 <b>{escape(a.label)}</b> · {group_name(a.region, a.grp)}")
        lines.append(f"{emoji} {phrase[0].upper()}{phrase[1:]}")
        tm = m.day(now.astimezone(TZ).date() + timedelta(days=1)) if m else None
        if tm and tm.slots is not None:
            off = off_minutes(tm.slots, S.OFF)
            lines.append(f"📆 Завтра: {'без відключень' if off == 0 else 'без світла ' + duration(off)}")
        elif tm and tm.status == DayStatus.EMERGENCY:
            lines.append("📆 Завтра: екстрені відключення")
        else:
            lines.append("📆 Завтра: графік ще не опубліковано")
        lines.append("")
    lines.append("<i>Статус — за графіками YASNO та ДТЕК, не за фактичною наявністю світла.</i>")
    return "\n".join(lines)


def welcome_text(user: User) -> str:
    name = escape(user.first_name) if user.first_name else "вітаю"
    return (
        f"👋 Привіт, {name}!\n\n"
        "Я показую графіки відключень світла і завжди тримаю вгорі чату "
        "закріплений статус: <b>є світло чи ні</b> і до котрої.\n\n"
        "• Перевіряю кілька джерел (YASNO, ДТЕК) і показую той графік, що зʼявився раніше\n"
        "• Попереджаю перед вимкненням і повідомляю про зміни графіка\n"
        "• Прибираю старі сповіщення — у чаті без сміття\n\n"
        "Почнімо: додайте свою адресу 👇"
    )


HELP = (
    "❓ <b>Як користуватися</b>\n\n"
    "📌 <b>Закріплене повідомлення</b> вгорі чату завжди показує, чи є зараз світло за графіком і до котрої. "
    "Воно оновлюється саме.\n\n"
    "🔔 <b>Сповіщення</b>: попередження перед вимкненням (налаштовується), зміни графіка, "
    "графік на завтра, екстрені відключення. Старі сповіщення я видаляю, щоб не засмічувати чат.\n\n"
    "🧠 <b>Звідки дані</b>: офіційний API YASNO та сайти ДТЕК (через відкритий проєкт Outage Data UA). "
    "Якщо одне джерело оновилось раніше — показую його одразу. Якщо джерела розходяться — "
    "спірні проміжки позначаю 🟡 «можливо».\n\n"
    "⚠️ Статус — це <b>графік</b>, а не датчик. Під час екстрених відключень графіки можуть не діяти.\n\n"
    "Команди:\n"
    "/start — головне меню\n"
    "/today — графік на сьогодні\n"
    "/tomorrow — графік на завтра\n"
    "/addresses — мої адреси\n"
    "/settings — налаштування\n"
    "/help — ця довідка"
)


# ---------- sources ----------
def sources_view(a: Address, m: MergedGroup | None, engine: Engine, now: datetime) -> str:
    today = now.astimezone(TZ).date()
    lines = [f"🧠 <b>Джерела даних</b> — {escape(a.label)}, {group_name(a.region, a.grp)}", ""]
    for h in engine.region_health(a.region):
        title = SOURCE_TITLES.get(h.source, h.source)
        desc = SOURCE_DESCRIPTIONS.get(h.source, "")
        sg = m.per_source.get(h.source) if m else None
        if h.ok:
            head = f"✅ <b>{title}</b> ({desc})"
        elif h.last_ok:
            head = f"⚠️ <b>{title}</b> ({desc}) — тимчасово недоступне, останні дані о {hm(h.last_ok)}"
        else:
            head = f"❌ <b>{title}</b> ({desc}) — недоступне"
        lines.append(head)
        if sg is None:
            lines.append("   немає даних для цієї черги")
        else:
            if sg.updated_at:
                lines.append(f"   опубліковано: {when(sg.updated_at, now)}")
            for d, label in ((today, "сьогодні"), (today + timedelta(days=1), "завтра")):
                dd = sg.days.get(d)
                if dd is None or (dd.slots is None and dd.status != DayStatus.EMERGENCY):
                    lines.append(f"   {label}: ще немає")
                elif dd.slots is None:
                    lines.append(f"   {label}: 🚨 екстрені відключення")
                else:
                    off = off_minutes(dd.slots, S.OFF)
                    extra = " (🚨 екстрені)" if dd.status == DayStatus.EMERGENCY else ""
                    lines.append(f"   {label}: без світла {duration(off)}{extra}")
        lines.append("")
    lines.append(
        "<b>Як я обираю:</b> беру найсвіжіший графік; якщо інше джерело ще не оновилось — "
        "не зважаю на нього; якщо оновились майже одночасно, але розходяться — "
        "спірні проміжки позначаю 🟡."
    )
    return "\n".join(lines)


# ---------- notifications ----------
def reminder_text(
    a: Address, kind: str, at: datetime, after_until: datetime | None, now: datetime, label: bool = False
) -> str:
    """label=True appends the address name, for users with several addresses."""
    mins = max(1, round((at - now).total_seconds() / 60))
    where = f" · {escape(a.label)}" if label else ""
    if kind == "off":
        tail = f" (до {when(after_until, now)})" if after_until else ""
        return f"⏰ <b>Через {duration(mins)} — вимкнення світла</b>\nо {when(at, now)}{tail}{where}"
    if kind == "maybe":
        return f"⏰ <b>Через {duration(mins)} — можливе вимкнення</b>\nо {when(at, now)}{where}"
    return f"💡 <b>Через {duration(mins)} світло має зʼявитися</b>\nо {when(at, now)}{where}"


def change_text(a: Address, kind: str, d: date, m: MergedGroup, now: datetime, short: bool = False) -> str:
    """short=True: the text goes in as an image caption, so the schedule is left out."""
    today = now.astimezone(TZ).date()
    which = "сьогодні" if d == today else "завтра"
    if kind == "published":
        head = f"📅 <b>Зʼявився графік на {which}</b>"
    elif kind == "emergency_on":
        head = "🚨 <b>Оголошено екстрені відключення</b>"
    elif kind == "emergency_off":
        head = "✅ <b>Екстрені відключення скасовано</b> — знову діють графіки"
    else:
        head = f"🔄 <b>Графік на {which} змінився</b>"
    if short:  # schedule is on the image; keep the headline short so the photo bubble doesn't grow
        return head.split(" — ")[0]  # drop the " — ..." explanation; the <b> tag is closed before it
    return head + "\n\n" + day_view(a, m, d, now)


def morning_text(user: User, addrs: list[Address], engine: Engine, now: datetime, short: bool = False) -> str:
    today = now.astimezone(TZ).date()
    parts = ["☀️ <b>Доброго ранку! Графік на сьогодні</b>"]
    if short:  # single address, the schedule is on the image
        return "☀️ <b>Доброго ранку!</b>"
    for a in addrs:
        parts.append("")
        parts.append(day_view(a, engine.get(a.region, a.grp), today, now))
    return "\n".join(parts)


def address_card(a: Address, engine: Engine, now: datetime, is_primary: bool) -> str:
    r = REGIONS[a.region]
    lines = [f"📍 <b>{escape(a.label)}</b>{' ⭐' if is_primary else ''}", ""]
    lines.append(f"Регіон: {r.title}")
    lines.append(f"Оператор: {r.operator}")
    if a.street_line:
        lines.append(f"Адреса: {escape(a.street_line)}")
    lines.append(f"Черга: <b>{a.grp}</b>")
    lines.append(f"Сповіщення: {'🔕 вимкнено' if a.muted else '🔔 увімкнено'}")
    emoji, phrase = state_phrase(now_info(engine.get(a.region, a.grp), now), now)
    lines.append("")
    lines.append(f"{emoji} Зараз: {phrase}")
    return "\n".join(lines)


def lead_label(minutes: int) -> str:
    return "вимк." if minutes <= 0 else duration(minutes)


def settings_view(user: User) -> str:
    morning = "вимк." if user.morning < 0 else f"{user.morning // 60:02d}:{user.morning % 60:02d}"
    return (
        "⚙️ <b>Налаштування</b>\n\n"
        f"⏰ Попередження перед вимкненням: <b>{lead_label(user.lead_off)}</b>\n"
        f"💡 Попередження перед увімкненням: <b>{lead_label(user.lead_on)}</b>\n"
        f"🔄 Зміни графіка і графік на завтра: <b>{'так' if user.notify_changes else 'ні'}</b>\n"
        f"🌙 Тихі години 23:00–07:00 (без звуку): <b>{'так' if user.quiet else 'ні'}</b>\n"
        f"☀️ Ранковий графік: <b>{morning}</b>\n"
        f"📌 Закріплений статус: <b>{'так' if user.pin else 'ні'}</b>\n\n"
        "<i>Натискайте кнопки, щоб змінити значення.</i>"
    )
