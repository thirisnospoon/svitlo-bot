"""Phone-friendly schedule image in a light, minimal style.

Narrow (logical width 720, roughly 340dp on a phone), large type, white background:
a header with the group, a prominent "now" block (state plus "until HH:MM"),
then today and tomorrow as two continuous 12-hour bars each, the outage list and the source line.
Everything lives on the image rather than in a caption, so the Telegram bubble keeps a stable size.

Font: Inter (fonts-inter package in Docker); falls back to Segoe UI on Windows, then DejaVu.
"""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

from .config import TZ
from .models import SLOT_MIN, DayStatus, MergedGroup, S
from .regions import REGIONS, SOURCE_TITLES
from .render import MONTHS, WEEKDAYS, duration, hm, when
from .timeline import intervals, now_info, off_minutes

W = 720        # logical width
SC = 2         # supersampling for smooth edges (3x uses too much memory)
OUT = 1.5      # final width 1080 px (Telegram downscales photos to 1280)
PAD = 36
MAX_H = 1800   # headroom for two days with emergencies, notices and long outage lists


def _hex(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


BG = _hex("#FFFFFF")
INK = _hex("#0F172A")
MUTED = _hex("#64748B")
HAIR = _hex("#E2E8F0")
NOTE_BG = _hex("#F1F5F9")
OFF = _hex("#E5484D")
ON = _hex("#CFEBD8")       # deliberately muted so outages stand out
MAYBE = _hex("#F5A524")
MAYBE_TEXT = _hex("#B7791F")
GOOD = _hex("#2FA36B")     # "power on" dot/text; the light green is unreadable on white
COL = {S.ON: ON, S.OFF: OFF, S.MAYBE: MAYBE}

_FONT_FILES = {
    "light": ("Inter-Light.otf", "Inter-Light.ttf", "segoeuil.ttf", "DejaVuSans.ttf"),
    "regular": ("Inter-Regular.otf", "Inter-Regular.ttf", "segoeui.ttf", "DejaVuSans.ttf"),
    "semibold": ("Inter-SemiBold.otf", "Inter-SemiBold.ttf", "seguisb.ttf", "DejaVuSans-Bold.ttf"),
}
_FONTS: dict[tuple[int, str], ImageFont.ImageFont] = {}


def font(size: int, weight: str = "regular") -> ImageFont.ImageFont:
    key = (size, weight)
    if key not in _FONTS:
        for name in _FONT_FILES[weight]:
            try:
                _FONTS[key] = ImageFont.truetype(name, size * SC)
                break
            except OSError:
                continue
        else:
            _FONTS[key] = ImageFont.load_default(size=size * SC)
    return _FONTS[key]


def _mix(a: tuple, b: tuple, k: float) -> tuple[int, int, int]:
    return tuple(int(x + (y - x) * k) for x, y in zip(a, b))  # type: ignore[return-value]


def _slot_hm(slot: int) -> str:
    return "24:00" if slot >= 48 else f"{slot * SLOT_MIN // 60:02d}:{slot * SLOT_MIN % 60:02d}"


class _Pen:
    def __init__(self, img: Image.Image):
        self.img = img
        self.d = ImageDraw.Draw(img)

    def text(self, x, y, s, size, weight="regular", fill=INK, anchor="la"):
        self.d.text((x * SC, y * SC), s, font=font(size, weight), fill=fill, anchor=anchor)

    def width(self, s, size, weight="regular") -> float:
        return self.d.textlength(s, font=font(size, weight)) / SC

    def rect(self, x0, y0, x1, y1, fill, r=0, outline=None, w=0):
        self.d.rounded_rectangle([x0 * SC, y0 * SC, x1 * SC, y1 * SC], radius=r * SC, fill=fill,
                                 outline=outline, width=int(w * SC))

    def dot(self, x, y, d, fill):
        self.d.ellipse([x * SC, y * SC, (x + d) * SC, (y + d) * SC], fill=fill)

    def line(self, x0, y0, x1, y1, fill, w=1):
        self.d.line([x0 * SC, y0 * SC, x1 * SC, y1 * SC], fill=fill, width=max(1, int(w * SC)))

    def wrap(self, text: str, size: int, weight: str, maxw: float) -> list[str]:
        lines, cur = [], ""
        for word in text.split():
            t = f"{cur} {word}".strip()
            if not cur or self.width(t, size, weight) <= maxw:
                cur = t
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        return lines


# ---------- current state ----------
def _hero(m: MergedGroup | None, now: datetime) -> tuple[str, str, tuple, bool]:
    """Return (state, until, dot colour, emergency), e.g. ('Світла немає', 'до 24:00', OFF, True)."""
    info = now_info(m, now)
    if info.state is None:
        if info.status == DayStatus.EMERGENCY:
            return "Екстрені відключення", "графік зараз не діє", OFF, False
        if info.status == DayStatus.WAITING:
            return "Графік ще не опубліковано", "", MUTED, False
        return "Немає даних про графік", "", MUTED, False
    u = info.until.astimezone(TZ) if info.until else None
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), TZ)
    if u is None:
        until = ""
    elif u == midnight:
        until = "до 24:00"  # end of day, even if the schedule beyond it is unknown
    elif info.next_state is None:
        until = ""
    else:
        until = f"до {when(u, now)}"
    if info.state == S.ON:
        return "Світло є", until or "відключень не видно", GOOD, info.emergency
    if info.state == S.OFF:
        return "Світла немає", until or "до кінця графіка", OFF, info.emergency
    return "Можливе відключення", until, MAYBE, info.emergency


# ---------- day ----------
def _bar(p: _Pen, x0: float, x1: float, y: float, slots, row: int, now_pos: float | None) -> float:
    """Draw half a day as one bar: row 0 is 00-12, row 1 is 12-24. now_pos is the current slot (today only)."""
    bh, span, base = 38, x1 - x0, row * 24
    bar = Image.new("RGB", (round(span * SC), bh * SC), ON)
    bd = ImageDraw.Draw(bar)

    def px(slot: float) -> float:
        return (slot - base) / 24 * span * SC

    ivs = intervals(slots)
    for s, e, st in ivs:
        a, b = max(s, base), min(e, base + 24)
        if a >= b:
            continue
        bd.rectangle([px(a), 0, px(b), bh * SC], fill=COL[st])
        if now_pos is not None and a < now_pos:  # fade the past
            bd.rectangle([px(a), 0, px(min(b, now_pos)), bh * SC], fill=_mix(COL[st], BG, 0.55))
    for s, _, _ in ivs[1:]:
        if base < s < base + 24:
            bd.line([px(s), 0, px(s), bh * SC], fill=BG, width=3 * SC)
    mask = Image.new("L", bar.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, bar.size[0] - 1, bar.size[1] - 1], radius=bh // 2 * SC, fill=255)
    p.img.paste(bar, (round(x0 * SC), round(y * SC)), mask)

    if now_pos is not None and base <= now_pos < base + 24:
        nx = x0 + span * (now_pos - base) / 24
        p.rect(nx - 4, y - 8, nx + 4, y + bh + 8, BG, r=4)      # white cutout around the marker
        p.rect(nx - 2.5, y - 7, nx + 2.5, y + bh + 7, INK, r=3)
    for h in range(0, 13, 3):
        hx = x0 + span * h / 12
        anchor = "la" if h == 0 else ("ra" if h == 12 else "ma")
        p.text(hx, y + bh + 10, f"{row * 12 + h:02d}", 20, fill=MUTED, anchor=anchor)
    return y + bh + 48


def _list(p: _Pen, x0: float, x1: float, y: float, slots, now_pos: float | None) -> float:
    """Inline list of outages (dot + "19:30–24:00"). Past ones are faded and struck through."""
    lx = x0
    for s, e, st in intervals(slots):
        if st == S.ON:
            continue
        txt = f"{_slot_hm(s)}–{_slot_hm(e)}"
        extra = " можливо" if st == S.MAYBE else ""
        past = now_pos is not None and e <= now_pos
        w = 22 + p.width(txt, 26, "semibold") + (p.width(extra, 22) if extra else 0)
        if lx > x0 and lx + w > x1:
            lx, y = x0, y + 44
        dot = _mix(COL[st], BG, 0.55 if past else 0)
        ink = _mix(INK, BG, 0.55) if past else INK
        p.dot(lx, y + 12, 14, dot)
        p.text(lx + 22, y, txt, 26, "semibold", ink)
        if extra:
            p.text(lx + 22 + p.width(txt, 26, "semibold"), y + 4, extra, 22, fill=MAYBE_TEXT)
        if past:
            tw = p.width(txt, 26, "semibold")
            p.line(lx + 22, y + 18, lx + 22 + tw, y + 18, ink, 2)
        lx += w + 26
    return y + 44


def _day(p: _Pen, x0: float, x1: float, y: float, d: date, md, today: date, now: datetime, sel: bool) -> float:
    rel = "Сьогодні" if d == today else ("Завтра" if d == today + timedelta(days=1) else "")
    sub = f"{WEEKDAYS[d.weekday()][:2]}, {d.day} {MONTHS[d.month - 1]}"
    head_col = INK if sel else _mix(INK, BG, 0.35)
    p.text(x0, y, rel, 30, "semibold", head_col)
    p.text(x0 + p.width(rel, 30, "semibold") + 14, y + 8, sub, 22, fill=MUTED)
    if md is not None and md.slots is not None:
        off = off_minutes(md.slots, S.OFF)
        maybe = off_minutes(md.slots, S.MAYBE)
        if off:
            summary, col = f"{duration(off)} без світла", OFF
        elif maybe:
            summary, col = f"можливо {duration(maybe)}", MAYBE_TEXT
        else:
            summary, col = "без відключень", GOOD
        p.text(x1, y + 8, summary, 22, "semibold", col, anchor="ra")
    y += 58

    if md is None or md.slots is None:
        if md is not None and md.status == DayStatus.EMERGENCY:
            msg, col, wt = "Екстрені відключення — графік не діє", OFF, "semibold"
        elif d > today:
            msg, col, wt = "Графік ще не опубліковано · надішлю, щойно зʼявиться", MUTED, "regular"
        else:
            msg, col, wt = "Немає даних про графік", MUTED, "regular"
        for ln in p.wrap(msg, 24, wt, x1 - x0):
            p.text(x0, y, ln, 24, wt, col)
            y += 34
        return y + 8

    if md.status == DayStatus.EMERGENCY and d != today:  # for today it's already shown in the header
        p.text(x0, y - 8, "Екстрені відключення — графік може не діяти", 22, "semibold", OFF)
        y += 30
    now_pos = (now.hour * 60 + now.minute) / SLOT_MIN if d == today else None
    for row in (0, 1):
        y = _bar(p, x0, x1, y, md.slots, row, now_pos)
    if any(st != S.ON for st in md.slots):
        y = _list(p, x0, x1, y + 4, md.slots, now_pos)
    return y + 12


# ---------- full image ----------
def render_schedule(title: str, subtitle: str, m: MergedGroup | None, now: datetime,
                    days: int = 2, selected: int = 0, footer: str = "", notes: list[str] | None = None,
                    tag: str = "") -> bytes:
    now = now.astimezone(TZ)
    today = now.date()
    img = Image.new("RGB", (W * SC, MAX_H * SC), BG)
    p = _Pen(img)
    x0, x1 = PAD, W - PAD

    # header
    y = 34
    tag_w = p.width(tag, 22, "semibold") + 28 if tag else 0
    p.text(x0, y, title, 40, "semibold")
    if tag:
        p.rect(x1 - tag_w, y + 6, x1, y + 44, None, r=19, outline=HAIR, w=2)
        p.text(x1 - tag_w / 2, y + 25, tag, 22, "semibold", anchor="mm")
    y += 58
    p.text(x0, y, subtitle, 22, fill=MUTED)
    y += 62

    # current state
    state, until, dot, emergency = _hero(m, now)
    p.text(x0, y, f"ЗАРАЗ · {hm(now)}", 20, "semibold", MUTED)
    y += 34
    lines = p.wrap(state, 46, "semibold", x1 - x0 - 36)
    p.dot(x0, y + 20, 22, dot)
    for ln in lines:
        p.text(x0 + 36, y, ln, 46, "semibold")
        y += 60
    if until:
        for ln in p.wrap(until, 64, "light", x1 - x0):
            p.text(x0, y - 2, ln, 64, "light")
            y += 84
    if emergency:
        for ln in p.wrap("Екстрені відключення — графік може не діяти", 22, "semibold", x1 - x0):
            p.text(x0, y, ln, 22, "semibold", OFF)
            y += 32
    y += 30

    for k in range(days):
        d = today + timedelta(days=k)
        p.line(x0, y, x1, y, HAIR, 2)
        y += 30
        y = _day(p, x0, x1, y, d, m.day(d) if m else None, today, now, k == selected)

    for note in notes or []:
        lines = p.wrap(note, 20, "regular", x1 - x0 - 36)
        if len(lines) > 6:
            lines = lines[:6]
            lines[-1] = lines[-1].rstrip(".,;: ") + "…"
        bh = 24 + 28 * len(lines)
        p.rect(x0, y, x1, y + bh, NOTE_BG, r=14)
        for i, ln in enumerate(lines):
            p.text(x0 + 18, y + 12 + 28 * i, ln, 20)
        y += bh + 16

    if footer:
        p.line(x0, y, x1, y, HAIR, 2)
        y += 24
        for ln in p.wrap(footer, 20, "regular", x1 - x0):
            p.text(x0, y, ln, 20, fill=MUTED)
            y += 28
    y = min(y + 30, MAX_H)

    out = io.BytesIO()
    img.crop((0, 0, W * SC, round(y * SC))).resize((round(W * OUT), round(y * OUT)), Image.LANCZOS).save(
        out, format="PNG", optimize=True
    )
    return out.getvalue()


# ---------- sources ----------
def _names(xs) -> str:
    return " і ".join(SOURCE_TITLES.get(x, x) for x in xs if x)


def sources_note(m: MergedGroup | None, d: date) -> str:
    """One-line summary of where the schedule for day d came from."""
    if m is None:
        return ""
    md = m.day(d)
    if md is None or md.slots is None:
        return f"Джерела: {' + '.join(SOURCE_TITLES.get(k, k) for k in m.per_source)}" if m.per_source else ""
    if md.agree:
        s = f"Графік збігається у {_names([md.primary] + md.agree)}"
    elif md.only:
        s = f"Поки що графік є лише у {_names(md.only)}"
    else:
        s = f"Джерело графіка: {_names([md.primary])}"
    if md.lagging:
        s += f" · {_names(md.lagging)} ще не оновився"
    if md.conflicts:
        s += " · де джерела розходяться — жовтим"
    return s


def notices(m: MergedGroup | None) -> list[str]:
    if m is None:
        return []
    out, seen = [], set()
    for src, text in m.notices:
        t = " ".join(text.split())
        if t and t not in seen:
            seen.add(t)
            out.append(f"{SOURCE_TITLES.get(src, src)}: {t}")
    if m.stale:
        out.append("Джерела зараз недоступні — показано останні отримані дані.")
    return out


def schedule_png(label: str, region_id: str, grp: str, m: MergedGroup | None, now: datetime, selected: int = 0) -> bytes:
    sub = REGIONS[region_id].title
    if m and m.updated_at:
        sub += f" · оновлено {hm(m.updated_at)}"
    d = now.astimezone(TZ).date() + timedelta(days=selected)
    return render_schedule(label, sub, m, now, days=2, selected=selected,
                           footer=sources_note(m, d), notes=notices(m), tag=f"черга {grp}")
