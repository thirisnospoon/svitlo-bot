"""Time helpers: current state, upcoming transitions, intervals."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .config import TZ
from .models import SLOT_MIN, SLOTS_PER_DAY, DayStatus, MergedGroup, S, Slots


def slot_start(d: date, idx: int) -> datetime:
    if idx >= SLOTS_PER_DAY:
        return slot_start(d + timedelta(days=1), idx - SLOTS_PER_DAY)
    return datetime(d.year, d.month, d.day, idx * SLOT_MIN // 60, idx * SLOT_MIN % 60, tzinfo=TZ)


def slot_index(dt: datetime) -> int:
    dt = dt.astimezone(TZ)
    return (dt.hour * 60 + dt.minute) // SLOT_MIN


def intervals(slots: Slots) -> list[tuple[int, int, S]]:
    """Collapse slots into (start, end, state) runs; end is exclusive."""
    out: list[tuple[int, int, S]] = []
    for i, s in enumerate(slots):
        if out and out[-1][2] == s:
            out[-1] = (out[-1][0], i + 1, s)
        else:
            out.append((i, i + 1, s))
    return out


def off_minutes(slots: Slots, state: S = S.OFF) -> int:
    return sum(SLOT_MIN for s in slots if s == state)


@dataclass
class NowInfo:
    status: DayStatus               # today's status
    state: S | None                 # None if there is no schedule
    until: datetime | None = None   # when the current state ends
    next_state: S | None = None     # None if the schedule beyond that is unknown
    emergency: bool = False


def _sequence(m: MergedGroup, today: date) -> list[S]:
    seq: list[S] = []
    for d in (today, today + timedelta(days=1)):
        md = m.day(d)
        if not md or md.slots is None:
            break
        seq.extend(md.slots)
    return seq


def now_info(m: MergedGroup | None, now: datetime) -> NowInfo:
    now = now.astimezone(TZ)
    today = now.date()
    if m is None:
        return NowInfo(status=DayStatus.UNKNOWN, state=None)
    md = m.day(today)
    status = md.status if md else DayStatus.UNKNOWN
    emergency = status == DayStatus.EMERGENCY
    seq = _sequence(m, today)
    if not seq:
        return NowInfo(status=status, state=None, emergency=emergency)
    i = slot_index(now)
    cur = seq[i]
    j = i
    while j < len(seq) and seq[j] == cur:
        j += 1
    until = slot_start(today, j)
    nxt = seq[j] if j < len(seq) else None
    return NowInfo(status=status, state=cur, until=until, next_state=nxt, emergency=emergency)


@dataclass(frozen=True)
class Transition:
    at: datetime
    before: S
    after: S


def transitions(m: MergedGroup | None, now: datetime, hours: int = 26) -> list[Transition]:
    """Upcoming state changes within the known schedule."""
    if m is None:
        return []
    now = now.astimezone(TZ)
    today = now.date()
    seq = _sequence(m, today)
    out: list[Transition] = []
    start = slot_index(now) + 1
    limit = now + timedelta(hours=hours)
    for j in range(max(1, start), len(seq)):
        if seq[j] != seq[j - 1]:
            at = slot_start(today, j)
            if at > limit:
                break
            if at > now:
                out.append(Transition(at, seq[j - 1], seq[j]))
    return out
