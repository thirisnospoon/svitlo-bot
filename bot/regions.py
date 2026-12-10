"""Supported regions and the data sources for each."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Region:
    id: str
    title: str          # button label
    short: str          # short name for status lines
    operator: str
    yasno: tuple[int, int] | None = None   # (regionId, dsoId) in the YASNO API
    odu: str | None = None                 # file name in outage-data-ua
    address_lookup: bool = False           # group can be looked up by address (YASNO)
    has_cities: bool = False               # user must pick a settlement first
    check_url: str | None = None           # where users can check their group themselves
    default_groups: tuple[str, ...] = ()


def _groups(n: int, subs: int) -> tuple[str, ...]:
    return tuple(f"{i}.{s}" for i in range(1, n + 1) for s in range(1, subs + 1))


REGIONS: dict[str, Region] = {
    r.id: r
    for r in (
        Region(
            id="kyiv",
            title="Київ",
            short="Київ",
            operator="ДТЕК Київські електромережі",
            yasno=(25, 902),
            odu="kyiv",
            address_lookup=True,
            check_url="https://www.dtek-kem.com.ua/ua/shutdowns",
            default_groups=_groups(60, 1),
        ),
        Region(
            id="kyiv-region",
            title="Київська область",
            short="Київщина",
            operator="ДТЕК Київські регіональні електромережі",
            odu="kyiv-region",
            check_url="https://www.dtek-krem.com.ua/ua/shutdowns",
            default_groups=_groups(6, 2),
        ),
        Region(
            id="dnipro",
            title="Дніпропетровщина (ДТЕК)",
            short="Дніпро (ДТЕК)",
            operator="ДТЕК Дніпровські електромережі",
            yasno=(3, 301),
            odu="dnipro",
            address_lookup=True,
            has_cities=True,
            check_url="https://www.dtek-dnem.com.ua/ua/shutdowns",
            default_groups=_groups(18, 1),
        ),
        Region(
            id="dnipro-cek",
            title="Дніпропетровщина (ЦЕК)",
            short="Дніпро (ЦЕК)",
            operator="ЦЕК",
            yasno=(3, 303),
            address_lookup=True,
            has_cities=True,
            check_url="https://yasno.ua",
            default_groups=_groups(6, 2),
        ),
        Region(
            id="odesa",
            title="Одещина",
            short="Одещина",
            operator="ДТЕК Одеські електромережі",
            odu="odesa",
            check_url="https://www.dtek-oem.com.ua/ua/shutdowns",
            default_groups=_groups(6, 2),
        ),
    )
}

SOURCE_TITLES = {
    "yasno": "YASNO",
    "odu": "ДТЕК",
}
SOURCE_DESCRIPTIONS = {
    "yasno": "офіційний API YASNO",
    "odu": "сайт ДТЕК через Outage Data UA",
}


def group_sort_key(group: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", group)) or (10**6,)


def normalize_group(raw: str) -> str | None:
    """'GPV19.1' / '19.1' / '19,1' / '19' -> '19.1'."""
    m = re.search(r"(\d{1,2})(?:\s*[.,]\s*(\d))?", raw or "")
    if not m:
        return None
    return f"{int(m.group(1))}.{int(m.group(2) or 1)}"
