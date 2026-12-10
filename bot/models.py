"""Shared data structures: a day's schedule as 30-minute slots."""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import date, datetime

SLOT_MIN = 30
SLOTS_PER_DAY = 24 * 60 // SLOT_MIN  # 48


class S(enum.IntEnum):
    """Slot state."""

    ON = 0
    OFF = 1
    MAYBE = 2   # possible outage, or sources disagree


class DayStatus(str, enum.Enum):
    SCHEDULE = "schedule"
    EMERGENCY = "emergency"   # emergency outages; the schedule does not apply
    WAITING = "waiting"       # schedule not published yet
    UNKNOWN = "unknown"


Slots = tuple[S, ...]


@dataclass(frozen=True)
class DayData:
    day: date
    status: DayStatus
    slots: Slots | None


@dataclass
class SourceGroup:
    """One source's data for one outage group."""

    source: str
    region: str
    group: str
    days: dict[date, DayData]
    updated_at: datetime | None  # when the provider published the data


@dataclass
class SourceSnapshot:
    """Result of a single poll of a source for one region."""

    source: str
    region: str
    fetched_at: datetime
    groups: dict[str, SourceGroup] = field(default_factory=dict)
    notice: str | None = None          # provider announcement, verbatim
    updated_at: datetime | None = None


@dataclass
class SourceHealth:
    source: str
    region: str
    last_ok: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    failures: int = 0

    @property
    def ok(self) -> bool:
        return self.failures == 0 and self.last_ok is not None


@dataclass
class MergedDay:
    day: date
    status: DayStatus
    slots: Slots | None
    primary: str | None = None                       # source whose schedule is the base
    agree: list[str] = field(default_factory=list)   # sources fully matching the base
    lagging: list[str] = field(default_factory=list)  # sources with an older schedule version
    conflicts: list[tuple[int, int]] = field(default_factory=list)  # [start, end) slots where sources disagree
    only: list[str] = field(default_factory=list)    # the sole publisher, if others haven't published yet
    emergency_by: list[str] = field(default_factory=list)


@dataclass
class MergedGroup:
    region: str
    group: str
    days: dict[date, MergedDay]
    notices: list[tuple[str, str]] = field(default_factory=list)  # (source, text)
    updated_at: datetime | None = None
    per_source: dict[str, SourceGroup] = field(default_factory=dict)
    stale: bool = False

    def day(self, d: date) -> MergedDay | None:
        return self.days.get(d)

    @property
    def emergency_now(self) -> bool:
        return any(md.status == DayStatus.EMERGENCY for md in self.days.values())
