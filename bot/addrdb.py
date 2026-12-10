"""Local street database: a full copy of the YASNO directory with duplicates merged into clusters.

The YASNO directory often lists one physical street under several names, e.g.
"вул. Лобановського" and "вул. Лобановського Валерія" (house 18 is in queue 6.1 under both).
Such entries are merged into a single street, and houses are looked up across all of them.
Different street types (просп./вул./пров.) or district qualifiers like "(Жуляни)" are kept apart.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import TZ
from .regions import Region
from .search import GOOD, MIN, Query, decide, name_parts, score, skeleton
from .sources.yasno import Item, YasnoAddresses
from .store import Store

log = logging.getLogger(__name__)

Key = tuple[str, int]  # (region, settlement id or 0)

ADDR_SCHEMA = """
CREATE TABLE IF NOT EXISTS streets (
    region  TEXT    NOT NULL,
    city_id INTEGER NOT NULL DEFAULT 0,
    id      INTEGER NOT NULL,
    name    TEXT    NOT NULL,
    seen_at TEXT    NOT NULL,
    PRIMARY KEY (region, city_id, id)
);
CREATE TABLE IF NOT EXISTS harvests (
    region      TEXT    NOT NULL,
    city_id     INTEGER NOT NULL DEFAULT 0,
    finished_at TEXT    NOT NULL,
    streets     INTEGER NOT NULL,
    queries     INTEGER NOT NULL,
    PRIMARY KEY (region, city_id)
);
"""


@dataclass(frozen=True)
class Street:
    id: int
    name: str
    type: str | None
    tokens: frozenset[str]
    qual: str | None  # district/neighbourhood qualifier, e.g. "Жуляни"


@dataclass
class Cluster:
    id: int
    name: str
    members: list[Street] = field(default_factory=list)

    @property
    def ids(self) -> list[int]:
        return [m.id for m in self.members]

    @property
    def qual(self) -> str | None:
        return self.members[0].qual if self.members else None


def _qual_key(q: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", skeleton(q))


def _cluster_tokens(rest: str) -> frozenset[str]:
    # Hyphens are not separators: "Ново-Корчуватська" is not "Корчуватська".
    toks = (skeleton(t) for t in re.split(r"[\s,./()«»\"]+", rest.lower()) if t)
    return frozenset(t for t in toks if len(t) > 1 or t.isdigit())


def parse_street(sid: int, name: str) -> Street:
    s = " ".join(name.split())
    qual = None
    m = re.search(r"\(([^)]*)\)\s*$", s)
    if m:
        qual, s = m.group(1).strip(), s[: m.start()].strip()
    # Leading district: "Голосіївський, вул. Бродівська" / "Солом’янський,пров.Т. Шевченка"
    m = re.match(r"^([^,.]+),\s*(.+)$", s)
    if m and "." in m.group(2)[:8]:
        qual, s = (qual or m.group(1).strip()), m.group(2)
    # Trailing qualifier: "вул. Панаса Мирного,с. Чайки" / "вул. Вінніченка , Петр. Борщ." / "вул. Стеценка, с-т Артемівець"
    elif "," in s:
        s, tail = s.split(",", 1)
        s = s.strip()
        qual = qual or tail.strip() or None
    typ, _ = name_parts(s)
    head = s.split(" ", 1)
    rest = head[1] if typ and len(head) == 2 else s
    if typ and "." in head[0] and len(head) == 1:  # "пров.Т. Шевченка" with no space after the type
        rest = s.split(".", 1)[1]
    return Street(sid, name, typ, _cluster_tokens(rest), _qual_key(qual) if qual else None)


# Words that make it a different street rather than a fuller spelling of the same one.
_DISTINCT = {
    "перша", "друга", "третя", "четверта", "пятa", "пята", "шоста", "сьома", "перши", "други", "трети",
    "нова", "нови", "новии", "стара", "стари", "велика", "великии", "мала", "малии", "верхня", "нижня",
    "верхнии", "нижнии", "пивнична", "пивденна", "схидна", "захидна", "дорога", "линия", "тупик",
    "набережна", "садова", "дачна", "произд", "узвиз",
}


def _related(a: Street, b: Street) -> bool:
    if a.type != b.type or a.qual != b.qual or not a.tokens or not b.tokens:
        return False
    if a.tokens == b.tokens:
        return True
    small, big = (a.tokens, b.tokens) if len(a.tokens) <= len(b.tokens) else (b.tokens, a.tokens)
    if not small < big:
        return False
    extra = big - small
    # Only allow an extra first name: "Лобановського" ~ "Лобановського Валерія".
    return len(extra) == 1 and all(
        t.isalpha() and len(t) >= 3 and t not in _DISTINCT and "-" not in t for t in extra
    ) and not any(c.isdigit() for t in small for c in t)


def cluster_streets(streets: list[Street]) -> list[Cluster]:
    parent = {s.id: s.id for s in streets}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_token: dict[tuple, list[Street]] = defaultdict(list)
    for s in streets:
        for t in s.tokens:
            by_token[(s.type, s.qual, t)].append(s)
    for group in by_token.values():
        if len(group) > 60:  # too common; real pairs will meet via another token
            continue
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if find(a.id) != find(b.id) and _related(a, b):
                    parent[find(a.id)] = find(b.id)

    groups: dict[int, list[Street]] = defaultdict(list)
    for s in streets:
        groups[find(s.id)].append(s)
    out = []
    for members in groups.values():
        members.sort(key=lambda s: s.id)
        # Display the most complete name, preferring ones without a comma qualifier.
        best = max(members, key=lambda s: (len(s.tokens), "," not in s.name, -len(s.name)))
        out.append(Cluster(id=members[0].id, name=best.name, members=members))
    return out


class AddressIndex:
    """Streets held in memory and persisted to SQLite, keyed by (region, settlement)."""

    def __init__(self, store: Store):
        self.store = store
        self.streets: dict[Key, dict[int, Street]] = defaultdict(dict)
        self.clusters: dict[Key, dict[int, Cluster]] = {}
        self.of_street: dict[Key, dict[int, int]] = {}

    async def open(self) -> None:
        await self.store.c.executescript(ADDR_SCHEMA)
        await self.store.c.commit()
        async with self.store.c.execute("SELECT region, city_id, id, name FROM streets") as cur:
            for r in await cur.fetchall():
                self.streets[(r[0], r[1])][r[2]] = parse_street(r[2], r[3])
        for key in list(self.streets):
            self._recluster(key)
        log.info("Address index loaded: %s",{f"{k[0]}/{k[1]}": len(v) for k, v in self.streets.items()})

    def _recluster(self, key: Key) -> None:
        cl = cluster_streets(list(self.streets[key].values()))
        self.clusters[key] = {c.id: c for c in cl}
        self.of_street[key] = {m.id: c.id for c in cl for m in c.members}

    def size(self, key: Key) -> int:
        return len(self.streets.get(key, {}))

    async def add(self, key: Key, items: list[Item]) -> int:
        new = [it for it in items if self.streets[key].get(it.id, None) is None or self.streets[key][it.id].name != it.name]
        if not new:
            return 0
        now = datetime.now(TZ).isoformat(timespec="seconds")
        await self.store.c.executemany(
            "INSERT OR REPLACE INTO streets(region, city_id, id, name, seen_at) VALUES(?,?,?,?,?)",
            [(key[0], key[1], it.id, it.name, now) for it in new],
        )
        await self.store.c.commit()
        for it in new:
            self.streets[key][it.id] = parse_street(it.id, it.name)
        self._recluster(key)
        return len(new)

    async def resolve(self, api: YasnoAddresses, region: Region, key: Key, cluster: Cluster) -> list[int]:
        """Return the street's current YASNO ids.

        YASNO occasionally renumbers the whole directory, so stored ids are not trusted:
        re-query by exact name and update the database.
        """
        fresh: list[Item] = []
        for name in dict.fromkeys(m.name for m in cluster.members):
            items = await api.streets(region, name, key[1] or None, cache=False)
            fresh += [it for it in items if it.name == name]
        if not fresh:
            return cluster.ids  # YASNO unavailable or the name is gone; keep what we have
        new_ids = {it.id for it in fresh}
        stale = [m.id for m in cluster.members if m.id not in new_ids and m.name in {it.name for it in fresh}]
        if stale:
            await self.store.c.executemany(
                "DELETE FROM streets WHERE region=? AND city_id=? AND id=?", [(key[0], key[1], sid) for sid in stale]
            )
            await self.store.c.commit()
            for sid in stale:
                self.streets[key].pop(sid, None)
            log.info("Street '%s': YASNO ids changed %s -> %s", cluster.name, stale, sorted(new_ids))
        await self.add(key, fresh)
        if stale:
            self._recluster(key)
        return sorted(new_ids)

    def cluster(self, key: Key, cluster_id: int) -> Cluster | None:
        return self.clusters.get(key, {}).get(cluster_id)

    def cluster_of(self, key: Key, street_id: int) -> Cluster | None:
        cid = self.of_street.get(key, {}).get(street_id)
        return self.cluster(key, cid) if cid is not None else None

    def search(self, key: Key, q: Query, limit: int = 8) -> list[tuple[Cluster, float]]:
        if not q.words:
            return []
        out = []
        for c in self.clusters.get(key, {}).values():
            s = max(score(q, m.name) for m in c.members)
            if s >= MIN:
                out.append((c, s))
        out.sort(key=lambda x: (-x[1], len(x[0].name)))
        return out[:limit]

    # ---------- initial harvest ----------
    async def last_harvest(self, key: Key) -> datetime | None:
        async with self.store.c.execute(
            "SELECT finished_at FROM harvests WHERE region=? AND city_id=?", key
        ) as cur:
            row = await cur.fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    async def harvest(self, api: YasnoAddresses, region: Region, city_id: int | None = None, rate: float = 4.0) -> int:
        """Crawl the YASNO street directory.

        Search returns at most 20 matches, so any query that hits the cap is extended
        one character at a time until results fit under it.
        """
        key: Key = (region.id, city_id or 0)
        seeds = ["вул. ", "просп. ", "пров. ", "бул. ", "пл. ", "наб. ", "узв. ", "туп. ", "шосе", "алея ",
                 "проїзд", "дорога", "лінія", "майдан", "сел. ", "мкрн", "кв-л", "острів", "площа", "просіка",
                 "хутір", "урочище", "парк ", "тупик", "в'їзд", "узвіз"]
        alphabet = "абвгґдеєжзиіїйклмнопрстуфхцчшщьюя0123456789'-. "
        queue = deque(seeds)
        seen: set[str] = set()
        found: dict[int, Item] = {}
        n = 0
        started = datetime.now(TZ)
        while queue:
            q = queue.popleft()
            if q in seen or len(q.strip()) < 3:
                continue
            seen.add(q)
            try:
                items = await api.streets(region, q, city_id, cache=False)
            except Exception as e:  # noqa: BLE001
                log.warning("Harvest: query '%s' failed: %s", q, e)
                await asyncio.sleep(5)
                continue
            n += 1
            for it in items:
                found[it.id] = it
            if len(items) >= 20 and len(q) < 16:
                for ch in alphabet:
                    if ch == " " and q.endswith((" ", "-", "'", ".")):
                        continue
                    queue.append(q + ch)
            if n % 200 == 0:
                log.info("Harvest %s: %d queries, %d streets, %d queued", key, n, len(found), len(queue))
                await self.add(key, list(found.values()))
            if not queue:
                # Pick up street types that were not among the seeds.
                for it in found.values():
                    head = it.name.split(" ", 1)[0]
                    if head.endswith(".") and head + " " not in seen:
                        queue.append(head + " ")
            await asyncio.sleep(1 / rate)
        added = await self.add(key, list(found.values()))
        if len(found) > 0.8 * max(1, self.size(key)):  # crawl looks complete; drop ids that no longer exist
            gone = [sid for sid in self.streets[key] if sid not in found]
            if gone:
                await self.store.c.executemany(
                    "DELETE FROM streets WHERE region=? AND city_id=? AND id=?", [(key[0], key[1], s) for s in gone]
                )
                for sid in gone:
                    self.streets[key].pop(sid, None)
                self._recluster(key)
                log.info("Harvest %s: removed %d stale ids", key, len(gone))
        await self.store.c.execute(
            "INSERT OR REPLACE INTO harvests VALUES(?,?,?,?,?)",
            (key[0], key[1], datetime.now(TZ).isoformat(timespec="seconds"), len(found), n),
        )
        await self.store.c.commit()
        log.info(
            "Harvest %s finished in %s: %d queries, %d streets (%d new), %d after merging",
            key, datetime.now(TZ) - started, n, len(found), added, len(self.clusters.get(key, {})),
        )
        return len(found)

    async def ensure_harvested(self, api: YasnoAddresses, region: Region, max_age: timedelta = timedelta(days=7)) -> None:
        key: Key = (region.id, 0)
        last = await self.last_harvest(key)
        if last and datetime.now(TZ) - last < max_age:
            return
        await self.harvest(api, region)


def confident(ranked: list[tuple[Cluster, float]]) -> bool:
    return decide(ranked) == "one" and ranked[0][1] >= GOOD
