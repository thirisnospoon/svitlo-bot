from __future__ import annotations

from bot.search import house_digits, norm_house, parse_query, score, smart_search
from bot.sources.yasno import Item

NAMES = [
    "вул. Хрещатик", "вул. Набережно-Хрещатицька", "вул. Лобановського", "просп. Лобановського Валерія",
    "пров. Валерія Лобановського", "вул. Лобановського Валерія", "бул. Шевченка Тараса", "вул. Шевченка",
    "наб. Оболонська", "пл. Оболонська", "вул. Оболонська", "просп. Голосіївський", "пров. Голосіївський",
]
ITEMS = [Item(i, n) for i, n in enumerate(NAMES)]


async def fetch(q: str):
    return [it for it in ITEMS if len(q) >= 3 and q.lower() in it.name.lower()][:20]


def test_parse_query():
    q = parse_query("проспект лобановского 22")
    assert q.type == "просп." and q.words == ["лобановского"] and q.house == "22"
    q = parse_query("вул.Хрещатик, буд. 10-Б, кв 5")
    assert q.type == "вул." and q.words == ["хрещатик"] and q.house == "10-Б"
    q = parse_query("8 Березня")
    assert q.house is None and q.words == ["8", "березня"]
    assert parse_query("просп").type == "просп."


def test_score_ru_vs_ua():
    q = parse_query("лобановского")
    assert score(q, "вул. Лобановського") >= 1.0
    assert score(parse_query("Крещатик"), "вул. Хрещатик") > score(parse_query("Крещатик"), "вул. Набережно-Хрещатицька")


async def test_decisions():
    r = await smart_search(fetch, "проспект лобановского")
    assert r.decision == "one" and r.best.name == "просп. Лобановського Валерія"
    r = await smart_search(fetch, "лобановского")
    assert r.decision == "many" and len(r.ranked) == 4
    r = await smart_search(fetch, "Крещатик 22")
    assert r.decision == "one" and r.best.name == "вул. Хрещатик" and r.query.house == "22"
    r = await smart_search(fetch, "хрещятик")          # typo
    assert r.best.name == "вул. Хрещатик"
    r = await smart_search(fetch, "оболонська набережна")
    assert r.decision == "one" and r.best.name == "наб. Оболонська"
    r = await smart_search(fetch, "тараса шевченка бульвар")
    assert r.best.name == "бул. Шевченка Тараса"
    r = await smart_search(fetch, "абвгд")
    assert r.decision == "none"


def test_houses():
    assert norm_house("10 б") == norm_house("10Б") == norm_house("10-b")
    assert house_digits("22/1") == "22"


def test_cluster_duplicates():
    from bot.addrdb import cluster_streets, parse_street

    names = {
        1240: "вул. Лобановського", 1926: "вул. Лобановського Валерія", 1607: "просп. Лобановського Валерія",
        1755: "пров. Валерія Лобановського", 937: "вул. Шевченка", 1564: "вул. Шевченка Тараса (Жуляни)",
        5: "Солом’янський,пров.Т. Шевченка", 6: "пров. Шевченка Тараса",
    }
    cl = cluster_streets([parse_street(i, n) for i, n in names.items()])
    groups = sorted(sorted(c.ids) for c in cl)
    assert [1240, 1926] in groups            # same street recorded twice
    assert [1607] in groups and [1755] in groups  # different type means a different street
    assert [1564] in groups                  # district qualifier makes it a separate street
    assert [5] in groups                     # "Солом’янський," prefix is a separate qualifier
    lob = next(c for c in cl if 1240 in c.ids)
    assert lob.name == "вул. Лобановського Валерія"


def test_parse_street_qualifiers():
    from bot.addrdb import parse_street

    s = parse_street(1, "Голосіївський, вул. Бродівська")
    assert s.type == "вул." and s.qual and "бродивска" in s.tokens
    s = parse_street(2, "Солом’янський,пров.Т. Шевченка")
    assert s.type == "пров." and s.tokens == frozenset({"шевченка"})


def test_street_queries():
    from bot.geo import street_queries

    assert street_queries("просп. Лобановського Валерія")[:2] == [
        "проспект Лобановського Валерія", "проспект Валерія Лобановського"]
