from __future__ import annotations

from datetime import date, datetime, timedelta

from bot.config import TZ
from bot.engine import Engine
from bot.merge import merge_day
from bot.models import DayData, DayStatus, S, SourceGroup
from bot.regions import REGIONS, normalize_group
from bot.render import day_view, duration, pinned_text, state_phrase
from bot.sources.odu import parse_odu
from bot.sources.yasno import parse_planned
from bot.store import Address
from bot.timeline import now_info, transitions

from .conftest import NOW, load

D = NOW.date()
ON, OFF, MB = S.ON, S.OFF, S.MAYBE


def slots(off: list[tuple[int, int]], maybe: list[tuple[int, int]] = ()) -> tuple[S, ...]:
    out = [ON] * 48
    for a, b in off:
        out[a:b] = [OFF] * (b - a)
    for a, b in maybe:
        out[a:b] = [MB] * (b - a)
    return tuple(out)


def sg(source: str, day_slots, updated: datetime, status=DayStatus.SCHEDULE, d: date = D) -> SourceGroup:
    return SourceGroup(source, "kyiv", "1.1", {d: DayData(d, status, day_slots)}, updated)


# ---------- sources ----------
def test_normalize_group():
    assert normalize_group("GPV19.1") == "19.1"
    assert normalize_group("3,2") == "3.2"
    assert normalize_group("7") == "7.1"
    assert normalize_group("abc") is None


def test_yasno_kyiv_emergency():
    snap = parse_planned(load("yasno_kyiv.json"), REGIONS["kyiv"], NOW)
    assert len(snap.groups) == 60
    g = snap.groups["19.1"]
    assert g.days[D].status == DayStatus.EMERGENCY and g.days[D].slots is None
    assert g.updated_at is not None


def test_yasno_dnipro_slots():
    snap = parse_planned(load("yasno_dnipro.json"), REGIONS["dnipro"], NOW)
    s = snap.groups["1.1"].days[D].slots
    # {"start":420,"end":630,"type":"Definite"} -> off 07:00-10:30
    assert s[13] == ON and s[14] == OFF and s[20] == OFF and s[21] == ON
    tomorrow = snap.groups["1.1"].days[D + timedelta(days=1)]
    assert tomorrow.status == DayStatus.WAITING and tomorrow.slots is None


def test_odu_half_hours():
    snap = parse_odu(load("odu_kyiv_region.json"), REGIONS["kyiv-region"], NOW)
    assert "6.2" in snap.groups
    s = snap.groups["1.1"].days[D].slots
    # hour 3 = "second": on 02:00-02:30, off 02:30-03:00; hour 4 = "no"
    assert s[4] == ON and s[5] == OFF and s[6] == OFF
    assert snap.notice and "екстрені" in snap.notice


# ---------- merging ----------
def test_merge_agree():
    t = NOW - timedelta(hours=1)
    a = slots([(10, 14)])
    md = merge_day(D, [sg("yasno", a, t), sg("odu", a, t + timedelta(minutes=5))])
    assert md.slots == a and md.primary == "odu" and md.agree == ["yasno"] and not md.conflicts


def test_merge_earliest_wins_when_other_missing():
    md = merge_day(D, [sg("yasno", None, NOW, DayStatus.WAITING), sg("odu", slots([(2, 4)]), NOW)])
    assert md.primary == "odu" and md.only == ["odu"] and md.slots[2] == OFF


def test_merge_lagging_source_ignored():
    new = slots([(10, 12)])
    old = slots([(20, 24)])
    md = merge_day(D, [sg("yasno", new, NOW), sg("odu", old, NOW - timedelta(hours=2))])
    assert md.slots == new and md.lagging == ["odu"] and not md.conflicts


def test_merge_conflict_marks_maybe():
    a = slots([(10, 12)])
    b = slots([(10, 14)])
    md = merge_day(D, [sg("yasno", a, NOW), sg("odu", b, NOW - timedelta(minutes=10))])
    assert md.slots[10] == OFF and md.slots[12] == MB and md.slots[13] == MB and md.slots[14] == ON
    assert md.conflicts == [(12, 14)]


def test_merge_emergency_keeps_schedule():
    md = merge_day(D, [sg("yasno", None, NOW, DayStatus.EMERGENCY), sg("odu", slots([(0, 2)]), NOW)])
    assert md.status == DayStatus.EMERGENCY and md.slots is not None and md.emergency_by == ["yasno"]


# ---------- timeline ----------
def _engine_with(day_slots: dict[date, tuple]) -> Engine:
    from bot.models import SourceSnapshot

    e = Engine(None)
    days = {d: DayData(d, DayStatus.SCHEDULE, s) for d, s in day_slots.items()}
    snap = SourceSnapshot("yasno", "kyiv", NOW, {"1.1": SourceGroup("yasno", "kyiv", "1.1", days, NOW)})
    e.load_snapshot(snap)
    e.rebuild(NOW)
    return e


def test_now_info_crosses_midnight():
    today = slots([(46, 48)])          # off 23:00-24:00
    tomorrow = slots([(0, 4)])         # off 00:00-02:00
    e = _engine_with({D: today, D + timedelta(days=1): tomorrow})
    m = e.get("kyiv", "1.1")
    at = datetime(2026, 12, 2, 23, 10, tzinfo=TZ)
    info = now_info(m, at)
    assert info.state == OFF and info.until == datetime(2026, 12, 3, 2, 0, tzinfo=TZ)
    emoji, text = state_phrase(info, at)
    assert emoji == "🔴" and "завтра 02:00" in text
    trs = transitions(m, datetime(2026, 12, 2, 22, 0, tzinfo=TZ))
    assert trs[0].at.hour == 23 and trs[0].after == OFF


def test_render_texts():
    e = _engine_with({D: slots([(32, 36)])})  # 16:00–18:00
    a = Address(1, 1, "Дім", "kyiv", "1.1", None, "вул. Хрещатик", "22", 0, 0, "")
    from bot.demo import fake_user

    pt = pinned_text(fake_user(), [a], e, NOW)
    assert pt.startswith("🟢 Світло є до 16:00")
    dv = day_view(a, e.get("kyiv", "1.1"), D, NOW)
    assert "16:00–18:00 · 2 год" in dv and "Без світла: <b>2 год</b>" in dv
    assert duration(90) == "1 год 30 хв"


def test_chart_png_and_caption():
    from datetime import timedelta

    from bot.chart import render_schedule
    from bot.models import DayStatus, MergedDay, MergedGroup, S
    from bot.render import caption

    from .conftest import NOW

    sl = [S.ON] * 48
    sl[10:20] = [S.OFF] * 10
    sl[30:32] = [S.MAYBE] * 2
    d = NOW.date()
    m = MergedGroup("kyiv", "1.1", {
        d: MergedDay(d, DayStatus.EMERGENCY, tuple(sl), primary="yasno"),
        d + timedelta(days=1): MergedDay(d + timedelta(days=1), DayStatus.WAITING, None),
    })
    for sel in (0, 1):
        png = render_schedule("Дім · черга 1.1", "Київ", m, NOW, selected=sel, footer="джерела: YASNO")
        assert png[:4] == b"\x89PNG"
    assert render_schedule("Дім", "Київ", None, NOW)[:4] == b"\x89PNG"

    long = "\n".join(f"<b>рядок {i}</b> " + "х" * 60 for i in range(40))
    c = caption(long)
    assert len(c) <= 1024 and c.endswith("…") and c.count("<b>") == c.count("</b>")
    assert caption("коротко") == "коротко"
