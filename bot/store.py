"""SQLite storage: users, addresses, tracked messages and last known schedule state."""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from .config import TZ

MAX_ADDRESSES = 5

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
    chat_id        INTEGER PRIMARY KEY,
    first_name     TEXT    NOT NULL DEFAULT '',
    username       TEXT,
    created_at     TEXT    NOT NULL,
    last_seen      TEXT    NOT NULL,
    active         INTEGER NOT NULL DEFAULT 1,
    lead_off       INTEGER NOT NULL DEFAULT 30,   -- minutes before power off; 0 = no warning
    lead_on        INTEGER NOT NULL DEFAULT 0,    -- minutes before power on; 0 = no warning
    notify_changes INTEGER NOT NULL DEFAULT 1,
    quiet          INTEGER NOT NULL DEFAULT 1,    -- silent notifications 23:00-07:00
    morning        INTEGER NOT NULL DEFAULT -1,   -- minute of day for the morning digest; -1 = off
    pin            INTEGER NOT NULL DEFAULT 1,
    panel_msg      INTEGER,
    pinned_msg     INTEGER,
    pinned_text    TEXT
);
CREATE TABLE IF NOT EXISTS addresses (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
    label      TEXT    NOT NULL,
    region     TEXT    NOT NULL,
    grp        TEXT    NOT NULL,
    city       TEXT,
    street     TEXT,
    house      TEXT,
    position   INTEGER NOT NULL DEFAULT 0,
    muted      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_addr_chat ON addresses(chat_id);
CREATE INDEX IF NOT EXISTS ix_addr_group ON addresses(region, grp);
CREATE TABLE IF NOT EXISTS tracked (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    ref        TEXT,
    created_at TEXT    NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS sent (
    key        TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS group_state (
    region TEXT NOT NULL,
    grp    TEXT NOT NULL,
    day    TEXT NOT NULL,
    status TEXT NOT NULL,
    slots  TEXT,
    PRIMARY KEY (region, grp, day)
);
"""


@dataclass
class User:
    chat_id: int
    first_name: str
    username: str | None
    created_at: str
    last_seen: str
    active: int
    lead_off: int
    lead_on: int
    notify_changes: int
    quiet: int
    morning: int
    pin: int
    panel_msg: int | None
    pinned_msg: int | None
    pinned_text: str | None
    panel_at: str | None = None  # when the panel was sent; bots can't delete messages older than 48h


@dataclass
class Address:
    id: int
    chat_id: int
    label: str
    region: str
    grp: str
    city: str | None
    street: str | None
    house: str | None
    position: int
    muted: int
    created_at: str
    lat: float | None = None
    lon: float | None = None

    @property
    def map_url(self) -> str | None:
        if self.lat is None or self.lon is None:
            return None
        return f"https://www.openstreetmap.org/?mlat={self.lat:.6f}&mlon={self.lon:.6f}#map=17/{self.lat:.6f}/{self.lon:.6f}"

    @property
    def street_line(self) -> str | None:
        parts = [p for p in (self.city, self.street, self.house) if p]
        return ", ".join(parts) if parts else None


@dataclass
class Tracked:
    chat_id: int
    message_id: int
    kind: str
    ref: str | None
    created_at: str
    expires_at: str | None


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _row(cls, row: aiosqlite.Row | None):
    if row is None:
        return None
    names = [f.name for f in fields(cls)]
    return cls(**{n: row[n] for n in names})


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript(SCHEMA)
        await self._migrate()
        await self.db.execute("PRAGMA foreign_keys=ON")
        await self.db.commit()

    async def _migrate(self) -> None:
        async with self.c.execute("PRAGMA table_info(addresses)") as cur:
            cols = {r[1] for r in await cur.fetchall()}
        for col in ("lat", "lon"):
            if col not in cols:
                await self.c.execute(f"ALTER TABLE addresses ADD COLUMN {col} REAL")
        async with self.c.execute("PRAGMA table_info(users)") as cur:
            ucols = {r[1] for r in await cur.fetchall()}
        if "panel_at" not in ucols:
            await self.c.execute("ALTER TABLE users ADD COLUMN panel_at TEXT")

    async def close(self) -> None:
        if self.db:
            await self.db.close()
            self.db = None

    @property
    def c(self) -> aiosqlite.Connection:
        assert self.db is not None, "Store.open() has not been called"
        return self.db

    # ---------- users ----------
    async def touch_user(self, chat_id: int, first_name: str = "", username: str | None = None) -> User:
        now = _now()
        await self.c.execute(
            """INSERT INTO users(chat_id, first_name, username, created_at, last_seen)
               VALUES(?,?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET first_name=excluded.first_name,
                   username=excluded.username, last_seen=excluded.last_seen, active=1""",
            (chat_id, first_name or "", username, now, now),
        )
        await self.c.commit()
        user = await self.user(chat_id)
        assert user
        return user

    async def user(self, chat_id: int) -> User | None:
        async with self.c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)) as cur:
            return _row(User, await cur.fetchone())

    async def update_user(self, chat_id: int, **values: Any) -> None:
        if not values:
            return
        cols = ", ".join(f"{k}=?" for k in values)
        await self.c.execute(f"UPDATE users SET {cols} WHERE chat_id=?", (*values.values(), chat_id))
        await self.c.commit()

    async def active_users(self) -> list[User]:
        async with self.c.execute(
            "SELECT * FROM users WHERE active=1 AND chat_id IN (SELECT chat_id FROM addresses)"
        ) as cur:
            return [_row(User, r) for r in await cur.fetchall()]

    async def delete_user(self, chat_id: int) -> None:
        await self.c.execute("DELETE FROM addresses WHERE chat_id=?", (chat_id,))
        await self.c.execute("DELETE FROM tracked WHERE chat_id=?", (chat_id,))
        await self.c.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))
        await self.c.commit()

    # ---------- addresses ----------
    async def addresses(self, chat_id: int) -> list[Address]:
        async with self.c.execute(
            "SELECT * FROM addresses WHERE chat_id=? ORDER BY position, id", (chat_id,)
        ) as cur:
            return [_row(Address, r) for r in await cur.fetchall()]

    async def address(self, chat_id: int, address_id: int) -> Address | None:
        async with self.c.execute(
            "SELECT * FROM addresses WHERE chat_id=? AND id=?", (chat_id, address_id)
        ) as cur:
            return _row(Address, await cur.fetchone())

    async def add_address(
        self,
        chat_id: int,
        label: str,
        region: str,
        grp: str,
        city: str | None = None,
        street: str | None = None,
        house: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
    ) -> int:
        async with self.c.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM addresses WHERE chat_id=?", (chat_id,)
        ) as cur:
            (pos,) = await cur.fetchone()
        cur = await self.c.execute(
            """INSERT INTO addresses(chat_id, label, region, grp, city, street, house, position, created_at, lat, lon)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (chat_id, label, region, grp, city, street, house, pos, _now(), lat, lon),
        )
        await self.c.commit()
        return int(cur.lastrowid)

    async def update_address(self, chat_id: int, address_id: int, **values: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in values)
        await self.c.execute(
            f"UPDATE addresses SET {cols} WHERE chat_id=? AND id=?", (*values.values(), chat_id, address_id)
        )
        await self.c.commit()

    async def delete_address(self, chat_id: int, address_id: int) -> None:
        await self.c.execute("DELETE FROM addresses WHERE chat_id=? AND id=?", (chat_id, address_id))
        await self.c.commit()

    async def make_primary(self, chat_id: int, address_id: int) -> None:
        addrs = await self.addresses(chat_id)
        order = [a.id for a in addrs if a.id == address_id] + [a.id for a in addrs if a.id != address_id]
        for pos, aid in enumerate(order):
            await self.c.execute("UPDATE addresses SET position=? WHERE id=?", (pos, aid))
        await self.c.commit()

    async def subscribed_groups(self) -> set[tuple[str, str]]:
        async with self.c.execute(
            "SELECT DISTINCT a.region, a.grp FROM addresses a JOIN users u USING(chat_id) WHERE u.active=1"
        ) as cur:
            return {(r[0], r[1]) for r in await cur.fetchall()}

    async def addresses_for_group(self, region: str, grp: str) -> list[Address]:
        async with self.c.execute(
            """SELECT a.* FROM addresses a JOIN users u USING(chat_id)
               WHERE u.active=1 AND a.region=? AND a.grp=?""",
            (region, grp),
        ) as cur:
            return [_row(Address, r) for r in await cur.fetchall()]

    # ---------- tracked messages (for cleaning up old ones) ----------
    async def track(
        self, chat_id: int, message_id: int, kind: str, ref: str | None = None, expires_at: datetime | None = None
    ) -> None:
        await self.c.execute(
            "INSERT OR REPLACE INTO tracked VALUES(?,?,?,?,?,?)",
            (chat_id, message_id, kind, ref, _now(), expires_at.isoformat(timespec="seconds") if expires_at else None),
        )
        await self.c.commit()

    async def tracked(self, chat_id: int, kinds: tuple[str, ...] | None = None) -> list[Tracked]:
        q = "SELECT * FROM tracked WHERE chat_id=?"
        args: list[Any] = [chat_id]
        if kinds:
            q += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        async with self.c.execute(q + " ORDER BY created_at", args) as cur:
            return [_row(Tracked, r) for r in await cur.fetchall()]

    async def untrack(self, chat_id: int, message_id: int) -> None:
        await self.c.execute("DELETE FROM tracked WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        await self.c.commit()

    async def expired(self, now: datetime, max_age: timedelta = timedelta(hours=40)) -> list[Tracked]:
        """Messages due for cleanup. Telegram only lets bots delete messages younger than 48h."""
        oldest = (now - max_age).isoformat(timespec="seconds")
        async with self.c.execute(
            "SELECT * FROM tracked WHERE (expires_at IS NOT NULL AND expires_at <= ?) OR created_at <= ?",
            (now.isoformat(timespec="seconds"), oldest),
        ) as cur:
            return [_row(Tracked, r) for r in await cur.fetchall()]

    # ---------- deduplication ----------
    async def once(self, key: str) -> bool:
        """Return True the first time a key is seen."""
        cur = await self.c.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (key, _now()))
        await self.c.commit()
        return cur.rowcount > 0

    async def prune(self, now: datetime) -> None:
        old = (now - timedelta(days=3)).isoformat(timespec="seconds")
        await self.c.execute("DELETE FROM sent WHERE created_at < ?", (old,))
        await self.c.execute("DELETE FROM group_state WHERE day < ?", ((now - timedelta(days=2)).date().isoformat(),))
        await self.c.commit()

    # ---------- last known schedule state (for change detection) ----------
    async def group_states(self) -> dict[tuple[str, str, str], tuple[str, str | None]]:
        async with self.c.execute("SELECT * FROM group_state") as cur:
            return {(r["region"], r["grp"], r["day"]): (r["status"], r["slots"]) for r in await cur.fetchall()}

    async def set_group_state(self, region: str, grp: str, day: str, status: str, slots: str | None) -> None:
        await self.c.execute(
            "INSERT OR REPLACE INTO group_state VALUES(?,?,?,?,?)", (region, grp, day, status, slots)
        )
        await self.c.commit()

    # ---------- stats ----------
    async def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with self.c.execute("SELECT COUNT(*), SUM(active) FROM users") as cur:
            total, active = await cur.fetchone()
        out["users"] = total or 0
        out["active"] = active or 0
        async with self.c.execute("SELECT region, COUNT(*) FROM addresses GROUP BY region") as cur:
            out["by_region"] = {r[0]: r[1] for r in await cur.fetchall()}
        return out
