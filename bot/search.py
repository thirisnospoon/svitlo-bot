"""Fuzzy street and settlement search on top of YASNO's plain substring search.

YASNO only matches an exact substring (at least 3 characters, up to 20 results), so we:
  * parse the input into street type (вул./просп./пров./...), words and house number;
  * issue several queries: individual words, Ukrainianised variants, stems and fragments.
    This catches Russian spellings ("лобановского"), reordered words and typos;
  * rank everything found by fuzzy comparison of word "skeletons"
    (і/и/ы and е/є/э folded, soft sign and apostrophes dropped), taking street type into account.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Awaitable, Callable

from .sources.yasno import Item

# Type word (lowercase, no trailing dot) -> canonical YASNO form.
TYPE_WORDS = {
    "вулиця": "вул.", "вул": "вул.", "улица": "вул.", "ул": "вул.", "вл": "вул.",
    "проспект": "просп.", "просп": "просп.", "пр-т": "просп.", "пр": "просп.", "пр-кт": "просп.",
    "провулок": "пров.", "пров": "пров.", "переулок": "пров.", "пер": "пров.",
    "бульвар": "бул.", "бульв": "бул.", "бул": "бул.", "б-р": "бул.",
    "площа": "пл.", "пл": "пл.", "площадь": "пл.",
    "набережна": "наб.", "наб": "наб.", "набережная": "наб.",
    "узвіз": "узв.", "узв": "узв.", "спуск": "узв.",
    "шосе": "шосе", "шоссе": "шосе",
    "тупик": "туп.", "туп": "туп.",
    "алея": "алея", "аллея": "алея", "майдан": "майдан",
    "проїзд": "проїзд", "проезд": "проїзд",
    "дорога": "дорога",
    "лінія": "лінія", "линия": "лінія",
    "квартал": "кв-л", "мікрорайон": "мкрн", "микрорайон": "мкрн", "мкрн": "мкрн", "мкр": "мкрн",
    # settlements
    "місто": "м.", "город": "м.", "м": "м.", "г": "м.",
    "село": "с.", "с": "с.",
    "селище": "сел.", "сел": "сел.", "поселок": "сел.", "смт": "смт", "пгт": "смт",
}

_HOUSE_TAIL = re.compile(
    r"[\s,]+(?:буд(?:инок)?\.?|д(?:ом)?\.?|№)?\s*(\d+[\s\-]?[a-zа-яіїєґ]?(?:\s*[/\\]\s*\d+[a-zа-яіїєґ]?)?)\s*$",
    re.IGNORECASE,
)
_FLAT_TAIL = re.compile(r"[\s,]+(кв|квартира|під['ʼ’]?їзд|подъезд|под)\.?\s*\d+.*$", re.IGNORECASE)
_APOS = "'ʼ’`´"


@dataclass
class Query:
    raw: str
    words: list[str]            # significant words, lowercase, type word removed
    type: str | None = None     # canonical type, if the user gave one
    house: str | None = None

    @property
    def text(self) -> str:
        return " ".join(self.words)


def parse_query(text: str, with_house: bool = True) -> Query:
    t = " ".join((text or "").replace("ё", "е").split())
    t = _FLAT_TAIL.sub("", t)
    house = None
    if with_house:
        m = _HOUSE_TAIL.search(t)
        # Only treat it as a house number if there is a name before it.
        if m and len(t[: m.start()].strip(" ,.")) >= 2:
            house = re.sub(r"\s+", "", m.group(1))
            t = t[: m.start()]
    words: list[str] = []
    typ = None
    for raw in re.split(r"[\s,]+", t.lower()):
        w = raw.strip(".;:\"()«»")
        if not w:
            continue
        key = w.rstrip(".")
        if key in TYPE_WORDS and (typ is None):
            typ = TYPE_WORDS[key]
            continue
        # "вул.Хрещатик" with no space after the type
        m = re.match(r"^([а-яіїєґ\-]{1,9})\.(.+)$", w)
        if m and m.group(1) in TYPE_WORDS and typ is None:
            typ = TYPE_WORDS[m.group(1)]
            w = m.group(2)
        words.append(w)
    return Query(raw=text, words=words, type=typ, house=house)


def skeleton(word: str) -> str:
    """Normalise a word so Ukrainian and Russian spellings (and common typos) compare equal."""
    w = word.lower()
    for a in _APOS:
        w = w.replace(a, "")
    w = w.translate(str.maketrans({"і": "и", "ї": "и", "ы": "и", "й": "и", "є": "е", "э": "е", "ё": "е", "ґ": "г", "ь": "", "ъ": ""}))
    return w


def _tokens(s: str) -> list[str]:
    # Single letters are initials ("Т. Шевченка") and only add noise to matching.
    return [t for t in (skeleton(x) for x in re.split(r"[\s\-,.()/«»\"]+", s.lower()) if x) if len(t) > 1 or t.isdigit()]


def name_parts(name: str) -> tuple[str | None, list[str]]:
    """'просп. Лобановського Валерія' -> ('просп.', ['лобановського', 'валерия'])."""
    m = re.match(r"^\s*([а-яіїєґ\-]+)(?:\.\s*|\s+)(.*)$", name, re.IGNORECASE)
    typ = None
    rest = name
    if m:
        key = m.group(1).lower().rstrip(".")
        if key in TYPE_WORDS:
            typ, rest = TYPE_WORDS[key], m.group(2)
    return typ, _tokens(rest)


_COLLAPSE = str.maketrans({"е": "и", "о": "и"})


def _tok_sim_raw(q: str, c: str) -> float:
    if q == c:
        return 1.0
    if len(q) >= 3 and c.startswith(q):
        return 0.93 if len(c) - len(q) <= 4 else 0.88
    return SequenceMatcher(None, q, c).ratio()


def _tok_sim(q: str, c: str) -> float:
    # Retry with е/о folded so Russian "Днепр/Рог" matches Ukrainian "Дніпро/Ріг".
    return max(_tok_sim_raw(q, c), _tok_sim_raw(q.translate(_COLLAPSE), c.translate(_COLLAPSE)) - 0.06)


def split_qualifier(name: str) -> tuple[str, str]:
    """'вул. Садова (Голосіївський)' -> ('вул. Садова', 'Голосіївський');
    'Голосіївський, вул. Бродівська' -> ('вул. Бродівська', 'Голосіївський')."""
    s, qual = name, ""
    m = re.search(r"\(([^)]*)\)\s*$", s)
    if m:
        s, qual = s[: m.start()].strip(), m.group(1)
    m = re.match(r"^([^,.]+),\s*(.+)$", s)
    if m and "." in m.group(2)[:8]:
        return m.group(2), (qual + " " + m.group(1)).strip()
    if "," in s:
        s, tail = s.split(",", 1)
        qual = (qual + " " + tail).strip()
    return s.strip(), qual


def score(q: Query, name: str) -> float:
    qt = [skeleton(w) for w in q.words if w]
    if not qt:
        return 0.0
    main, qual = split_qualifier(name)
    ctype, ct = name_parts(main)
    if not ct:
        return 0.0
    qual_toks = _tokens(qual) if qual else []
    sims = []
    used: set[int] = set()
    for w in qt:
        best, best_j = 0.0, -1
        for j, c in enumerate(ct):
            s = _tok_sim(w, c)
            if s > best:
                best, best_j = s, j
        # A match on the district qualifier alone ("(Голосіївський)") counts for much less.
        for c in qual_toks:
            best = max(best, _tok_sim(w, c) - 0.3)
        sims.append(best)
        if best >= 0.75 and best_j >= 0:
            used.add(best_j)
    s = sum(sims) / len(sims)
    s -= 0.03 * (len(ct) - len(used))          # unmatched words in the name
    if sorted(qt) == sorted(ct):
        s += 0.05                               # exact word match
    if q.type and ctype:
        s += 0.1 if q.type == ctype else -0.1
    return round(s, 3)


def _ua_variants(w: str) -> list[str]:
    v = w
    for a, b in (("ского", "ського"), ("цкого", "цького"), ("ской", "ської"), ("ская", "ська"), ("ский", "ський"),
                 ("ы", "и"), ("э", "е"), ("ъ", "'")):
        v = v.replace(a, b)
    out = [v]
    # Russian е/о in a closed syllable is often Ukrainian і: Днепр -> Дніпр, Рог -> Ріг.
    if "е" in v[1:]:
        out.append(v[0] + v[1:].replace("е", "і"))
    if "о" in v[1:-1]:
        out.append(v[0] + v[1:-1].replace("о", "і") + v[-1])
    return out


def query_plan(q: Query) -> tuple[list[str], list[str]]:
    """Return (primary queries, fallback queries), deduplicated, each at least 3 characters."""
    words = sorted({w for w in q.words if len(w) >= 3}, key=len, reverse=True)[:3]
    first: list[str] = []
    if q.text and len(q.text) >= 3:
        first.append(q.text)
    for w in words:
        first += [w, *_ua_variants(w)]
    second: list[str] = []
    for w in words[:2]:
        if len(w) >= 6:
            second.append(w[:6])
        if len(w) >= 5:
            second.append(w[:4])
        if len(w) >= 7:  # mid-word fragments survive a typo in the first letter
            second += [w[1:6], w[3:8]]
        elif len(w) >= 4:
            second.append(w[1:])

    def uniq(xs: list[str], seen: set[str]) -> list[str]:
        out = []
        for x in xs:
            x = x.strip()
            if len(x) >= 3 and x not in seen:
                seen.add(x)
                out.append(x)
        return out

    seen: set[str] = set()
    return uniq(first, seen)[:8], uniq(second, seen)[:6]


GOOD = 0.85      # confident match
MIN = 0.62       # below this, results are not shown
GAP = 0.1        # lead over the runner-up required to offer a single suggestion


@dataclass
class SearchResult:
    query: Query
    ranked: list[tuple[Item, float]] = field(default_factory=list)
    found: list[Item] = field(default_factory=list)  # everything the source returned, used to grow the local index

    @property
    def best(self) -> Item | None:
        return self.ranked[0][0] if self.ranked else None

    @property
    def decision(self) -> str:
        return decide(self.ranked)


def decide(ranked: list) -> str:
    """Return 'none', 'one' (confirm a single match) or 'many' (pick from a list)."""
    if not ranked:
        return "none"
    top = ranked[0][1]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if top >= GOOD and (len(ranked) == 1 or top - second >= GAP):
        return "one"
    return "many"


async def smart_search(
    fetch: Callable[[str], Awaitable[list[Item]]], text: str, *, with_house: bool = True, limit: int = 10
) -> SearchResult:
    q = parse_query(text, with_house=with_house)
    res = SearchResult(query=q)
    if not q.words:
        return res
    found: dict[int, Item] = {}

    async def run(queries: list[str]) -> None:
        results = await asyncio.gather(*(fetch(x) for x in queries), return_exceptions=True)
        errors = [r for r in results if isinstance(r, Exception)]
        if errors and len(errors) == len(results):
            raise errors[0]
        for r in results:
            if isinstance(r, list):
                for it in r:
                    found.setdefault(it.id, it)

    first, second = query_plan(q)
    await run(first)
    scored = _rank(q, found)
    if (not scored or scored[0][1] < GOOD) and second:
        await run(second)
        scored = _rank(q, found)
    res.ranked = [x for x in scored if x[1] >= MIN][:limit]
    res.found = list(found.values())
    return res


def _rank(q: Query, found: dict[int, Item]) -> list[tuple[Item, float]]:
    out = [(it, score(q, it.name)) for it in found.values()]
    out.sort(key=lambda x: (-x[1], len(x[0].name)))
    return out


# ---------- house numbers ----------
_LAT = str.maketrans({"a": "а", "b": "б", "v": "в", "g": "г", "d": "д", "e": "е", "k": "к", "c": "с", "o": "о"})


def norm_house(h: str) -> str:
    h = (h or "").lower().translate(_LAT)
    h = re.sub(r"[\s\-]+", "", h)
    h = h.replace("\\", "/")
    return h


def house_digits(h: str) -> str:
    m = re.match(r"\d+", norm_house(h))
    return m.group(0) if m else ""
