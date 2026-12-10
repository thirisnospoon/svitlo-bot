"""Merging schedules from several sources.

Rules:
1. The most recently published schedule (by the provider's update time) is the base;
   on a tie, the source with the higher priority wins.
2. If one source has published a schedule and the others have not, show it right away.
3. If another source has an older version (updated more than LAG earlier), assume it
   simply hasn't caught up yet and ignore it rather than confuse the user.
4. If sources updated at about the same time but disagree, the disputed half-hour
   slots are marked as MAYBE so the user is not caught off guard.
5. If any source reports emergency outages, that shows up in the status.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .models import DayStatus, MergedDay, MergedGroup, S, SourceGroup

LAG = timedelta(minutes=30)
PRIORITY = {"yasno": 2, "odu": 1}
_MIN = datetime.min.replace(tzinfo=None)


def _sort_key(sg: SourceGroup) -> tuple:
    ts = sg.updated_at.timestamp() if sg.updated_at else 0.0
    return (ts, PRIORITY.get(sg.source, 0))


def _ranges(idxs: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for i in idxs:
        if out and out[-1][1] == i:
            out[-1] = (out[-1][0], i + 1)
        else:
            out.append((i, i + 1))
    return out


def merge_day(d: date, sgs: list[SourceGroup]) -> MergedDay:
    entries = [(sg, sg.days.get(d)) for sg in sgs]
    emergency_by = [sg.source for sg, dd in entries if dd and dd.status == DayStatus.EMERGENCY]
    cands = sorted(
        ((sg, dd) for sg, dd in entries if dd and dd.slots is not None),
        key=lambda x: _sort_key(x[0]),
        reverse=True,
    )
    if not cands:
        if emergency_by:
            status = DayStatus.EMERGENCY
        elif any(dd and dd.status == DayStatus.WAITING for _, dd in entries):
            status = DayStatus.WAITING
        else:
            status = DayStatus.UNKNOWN
        return MergedDay(day=d, status=status, slots=None, emergency_by=emergency_by)

    primary_sg, primary_dd = cands[0]
    assert primary_dd.slots is not None
    merged = list(primary_dd.slots)
    agree: list[str] = []
    lagging: list[str] = []
    diff_idx: set[int] = set()
    for sg, dd in cands[1:]:
        assert dd.slots is not None
        if dd.slots == primary_dd.slots:
            agree.append(sg.source)
            continue
        if primary_sg.updated_at and sg.updated_at and primary_sg.updated_at - sg.updated_at > LAG:
            lagging.append(sg.source)
            continue
        for i, (a, b) in enumerate(zip(primary_dd.slots, dd.slots)):
            if a != b:
                diff_idx.add(i)
                merged[i] = S.MAYBE

    only: list[str] = []
    if len(cands) == 1 and len(sgs) > 1:
        only = [primary_sg.source]

    return MergedDay(
        day=d,
        status=DayStatus.EMERGENCY if emergency_by else DayStatus.SCHEDULE,
        slots=tuple(merged),
        primary=primary_sg.source,
        agree=agree,
        lagging=lagging,
        conflicts=_ranges(sorted(diff_idx)),
        only=only,
        emergency_by=emergency_by,
    )


def merge_group(
    region: str,
    group: str,
    sgs: list[SourceGroup],
    days: list[date],
    notices: list[tuple[str, str]] | None = None,
) -> MergedGroup:
    updated = [sg.updated_at for sg in sgs if sg.updated_at]
    return MergedGroup(
        region=region,
        group=group,
        days={d: merge_day(d, sgs) for d in days},
        notices=list(notices or []),
        updated_at=max(updated) if updated else None,
        per_source={sg.source: sg for sg in sgs},
    )
