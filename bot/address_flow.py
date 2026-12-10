"""Add-address flow: fuzzy lookup of city, street and house, with OpenStreetMap previews."""
from __future__ import annotations

import asyncio
import logging
import re
from html import escape

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import keyboards as K
from .addrdb import Cluster, Key, confident
from .geo import Point
from .handlers import Add, lookup_down_text, show, show_group_picker, street_prompt, tidy
from .regions import REGIONS, Region
from .search import GOOD, Query, decide, house_digits, norm_house, parse_query, smart_search
from .sources.http import SourceError
from .staticmap import Marker
from .store import User
from .svc import Svc

log = logging.getLogger(__name__)
router = Router(name="address")

MAX_SHOWN = 8


def _key(data: dict) -> Key:
    return (data["region"], int(data.get("city_id") or 0))


def with_map_link(markup: InlineKeyboardMarkup, p: Point) -> InlineKeyboardMarkup:
    rows = [list(r) for r in markup.inline_keyboard]
    rows.insert(len(rows) - 1, [InlineKeyboardButton(text="🗺 Відкрити на карті", url=p.osm_url)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ======================================================================
# city / settlement (Dnipropetrovsk region)
# ======================================================================
@router.message(StateFilter(Add.city), F.text)
async def on_city(msg: Message, state: FSMContext, user: User, svc: Svc) -> None:
    await tidy(msg, svc.tg)
    data = await state.get_data()
    region = REGIONS[data["region"]]
    text = msg.text or ""
    if len(parse_query(text, with_house=False).text) < 2:
        await svc.ui.panel(user.chat_id, "✍️ Напишіть хоча б 2 літери назви населеного пункту.", K.prompt_kb(region.id))
        return
    try:
        res = await smart_search(lambda q: svc.addr_api.cities(region, q), text, with_house=False)
    except SourceError:
        await svc.ui.panel(user.chat_id, lookup_down_text(), K.prompt_kb(region.id))
        return
    log.info("City search '%s' (%s): %s %s", text, region.id, res.decision,
             [f"{i.name} {s:.2f}" for i, s in res.ranked[:3]])
    if res.decision == "none":
        await svc.ui.panel(
            user.chat_id,
            f"🔍 Не знайшов населений пункт «{escape(res.query.text)}».\n\nСпробуйте українською, напр. <i>Дніпро</i>, "
            "або лише частину назви.",
            K.prompt_kb(region.id),
        )
        return
    await state.update_data(cities={str(i.id): i.name for i, _ in res.ranked})
    if res.decision == "one":
        best = res.ranked[0][0]
        await svc.ui.panel(
            user.chat_id, f"🔎 <b>Це ваш населений пункт?</b>\n\n📍 {escape(best.name)}",
            K.confirm_found_kb("city", best.id, len(res.ranked) > 1, region.id),
        )
        return
    await svc.ui.panel(
        user.chat_id, "🔎 Знайшов кілька схожих — оберіть свій:",
        K.search_kb([(i.name, "city", str(i.id)) for i, _ in res.ranked], region.id, retype="city"),
    )


@router.callback_query(K.Cb.filter(F.a == "city"))
async def cb_city(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    name = (data.get("cities") or {}).get(callback_data.v)
    if not name or "region" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    await state.update_data(city_id=int(callback_data.v), city_name=name)
    await state.set_state(Add.street)
    await show(svc.ui, user, street_prompt(data["region"], name), K.prompt_kb(data["region"]), cb)
    await cb.answer()


# ======================================================================
# street
# ======================================================================
async def find_streets(svc: Svc, region: Region, city_id: int | None, text: str
                       ) -> tuple[Query, list[tuple[Cluster, float]], list[Cluster]]:
    """Return (query, matches to show, all similar matches for the "other options" button).

    Searches the local index first and falls back to a live YASNO lookup, which also
    backfills the index, when there is no confident match.
    """
    key: Key = (region.id, city_id or 0)
    q = parse_query(text)
    full = svc.index.search(key, q, MAX_SHOWN)
    ranked = prune(full)
    if not confident(ranked):
        try:
            res = await smart_search(lambda x: svc.addr_api.streets(region, x, city_id), text)
            await svc.index.add(key, res.found)
            full = svc.index.search(key, q, MAX_SHOWN)
            ranked = prune(full)
        except SourceError:
            if not ranked:
                raise
    if q.house and len(ranked) > 1:
        ranked = await by_house(svc, region, city_id, ranked, q.house)
    return q, ranked, [c for c, _ in full]


TAIL = 0.12  # max score gap from the best match that is still worth showing


def prune(ranked: list[tuple[Cluster, float]]) -> list[tuple[Cluster, float]]:
    """When there are strong matches, drop the weak tail (e.g. Лобачевського for "лобановського")."""
    if not ranked or ranked[0][1] < GOOD:
        return ranked
    top = ranked[0][1]
    return [x for x in ranked if x[1] >= top - TAIL]


async def by_house(svc: Svc, region: Region, city_id: int | None, ranked: list[tuple[Cluster, float]], house: str) -> list[tuple[Cluster, float]]:
    """Use the house number to disambiguate: keep only streets that actually have that house."""
    cands = ranked[:6]

    async def has(c: Cluster) -> bool:
        lists = await asyncio.gather(
            *(svc.addr_api.houses(region, sid, house_digits(house) or house, city_id) for sid in c.ids),
            return_exceptions=True,
        )
        return any(norm_house(h.name) == norm_house(house) for hs in lists if isinstance(hs, list) for h in hs)

    flags = await asyncio.gather(*(has(c) for c, _ in cands))
    with_house = [x for x, ok in zip(cands, flags) if ok]
    log.info("House %s found on: %s", house, [c.name for c, _ in with_house])
    if not with_house:
        return ranked  # not found anywhere: show the streets and ask for the house later
    if len(with_house) == 1:
        c, s = with_house[0]
        return [(c, max(s, GOOD + 0.2))]  # single candidate: bump it so we ask for confirmation
    return with_house


@router.message(StateFilter(Add.street), F.text)
async def on_street(msg: Message, state: FSMContext, user: User, svc: Svc) -> None:
    await tidy(msg, svc.tg)
    data = await state.get_data()
    region = REGIONS[data["region"]]
    text = msg.text or ""
    if len(parse_query(text).text) < 2:
        await svc.ui.panel(user.chat_id, "✍️ Напишіть хоча б 2 літери назви вулиці.", K.prompt_kb(region.id))
        return
    try:
        q, ranked, full = await find_streets(svc, region, data.get("city_id"), text)
    except SourceError:
        await svc.ui.panel(user.chat_id, lookup_down_text(), K.prompt_kb(region.id))
        return
    log.info("Street search '%s' (%s): %s %s", text, region.id, decide(ranked),
             [f"{c.name}×{len(c.members)} {s:.2f}" for c, s in ranked[:3]])
    await present_streets(user, state, svc, region, q, ranked, full)


async def present_streets(user: User, state: FSMContext, svc: Svc, region: Region, q: Query,
                          ranked: list[tuple[Cluster, float]], full: list[Cluster] | None = None) -> None:
    decision = decide(ranked)
    if decision == "none":
        example = "Лобановського" if region.id == "kyiv" else "Гоголя"
        await svc.ui.panel(
            user.chat_id,
            f"🔍 Не знайшов вулицю «{escape(q.text or q.raw)}».\n\n"
            "Спробуйте:\n"
            f"• написати українською, напр. <i>{example}</i>\n"
            f"• лише частину назви, напр. <i>{example[:5]}</i>\n"
            "• перевірити, чи правильно обрано регіон",
            K.prompt_kb(region.id),
        )
        return
    clusters = [c for c, _ in ranked]
    alts = [c for c in (full or []) if c.id != clusters[0].id] if decision == "one" else []
    await state.update_data(
        streets={str(c.id): c.name for c in clusters + alts},
        alts=[c.id for c in clusters + alts],
        house_hint=q.house,
    )
    data = await state.get_data()
    city = data.get("city_name")
    if decision == "one":
        c = clusters[0]
        shown = c.name + (f", {q.house}" if q.house else "")
        base = f"🔎 <b>Це ваша адреса?</b>\n\n📍 {escape(shown)}"
        markup = K.confirm_found_kb("street", c.id, bool(alts), region.id)
        ver = await svc.ui.panel(user.chat_id, base + "\n\n<i>🗺 Завантажую карту…</i>", markup)
        svc.background(map_one(svc, user.chat_id, ver, region, c, q.house, city, base, markup))
        return
    hint = f"\n<i>Будинок {escape(q.house)} уточню на наступному кроці.</i>" if q.house else ""
    lines = [f"{i}. {escape(c.name)}" for i, c in enumerate(clusters, 1)]
    head = "🔎 <b>Знайшов кілька схожих вулиць — оберіть свою:</b>"
    markup = numbered_kb(clusters, region.id)
    ver = await svc.ui.panel(user.chat_id, f"{head}\n\n" + "\n".join(lines) + hint + "\n\n<i>🗺 Завантажую карту…</i>", markup)
    svc.background(map_many(svc, user.chat_id, ver, region, clusters, city, head, hint, markup))


def numbered_kb(clusters: list[Cluster], region_id: str) -> InlineKeyboardMarkup:
    return K.search_kb([(f"{i}. {c.name}", "street", str(c.id)) for i, c in enumerate(clusters, 1)], region_id, retype="street")


async def map_one(svc: Svc, chat_id: int, ver: int, region: Region, c: Cluster, house: str | None,
                  city: str | None, base: str, markup: InlineKeyboardMarkup) -> None:
    p = await svc.geo.house(region, c.name, house, city) if house else None
    is_house = p is not None
    p = p or await svc.geo.street(region, c.name, c.qual, city)
    png = await svc.maps.render([Marker(p.lat, p.lon)], max_zoom=17 if is_house else 15) if p else None
    caption = base + (f"\n🏙 {escape(p.area)}" if p and p.area else "")
    if png and p and await svc.ui.panel_photo(chat_id, png, caption, with_map_link(markup, p), if_version=ver):
        return
    if svc.ui.version[chat_id] == ver:
        await svc.ui.panel(chat_id, caption, with_map_link(markup, p) if p else markup)


async def map_many(svc: Svc, chat_id: int, ver: int, region: Region, clusters: list[Cluster], city: str | None,
                   head: str, hint: str, markup: InlineKeyboardMarkup) -> None:
    points: list[Point | None] = []
    for c in clusters[:5]:
        if svc.ui.version[chat_id] != ver:
            return  # the user has already moved on, stop geocoding
        try:
            points.append(await asyncio.wait_for(svc.geo.street(region, c.name, c.qual, city), timeout=15))
        except asyncio.TimeoutError:
            points.append(None)
    lines = []
    points += [None] * (len(clusters) - len(points))
    for i, (c, p) in enumerate(zip(clusters, points), 1):
        area = f" — {escape(p.area)}" if p and p.area else ""
        lines.append(f"{i}. {escape(c.name)}{area}")
    caption = f"{head}\n\n" + "\n".join(lines) + hint
    markers = [Marker(p.lat, p.lon, str(i)) for i, p in enumerate(points, 1) if p]
    png = await svc.maps.render(markers, max_zoom=15) if markers else None
    if png and await svc.ui.panel_photo(chat_id, png, caption, markup, if_version=ver):
        return
    if svc.ui.version[chat_id] == ver:
        await svc.ui.panel(chat_id, caption, markup)


@router.callback_query(K.Cb.filter(F.a == "more"))
async def cb_more(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    if "region" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    region = REGIONS[data["region"]]
    if callback_data.v == "city":
        items = data.get("cities") or {}
        await show(svc.ui, user, "🔎 Схожі варіанти — оберіть свій:",
                   K.search_kb([(n, "city", i) for i, n in items.items()], region.id, retype="city"), cb)
        await cb.answer()
        return
    ids = data.get("alts") or [int(x) for x in (data.get("streets") or {})]
    clusters = [c for cid in ids if (c := svc.index.cluster(_key(data), int(cid)))]
    await cb.answer()
    if not clusters:
        return
    head = "🔎 <b>Схожі вулиці — оберіть свою:</b>"
    markup = numbered_kb(clusters, region.id)
    ver = await svc.ui.panel(user.chat_id, head + "\n\n" + "\n".join(f"{i}. {escape(c.name)}" for i, c in enumerate(clusters, 1)), markup,
                             fresh=cb.message is not None and cb.message.photo is not None)
    svc.background(map_many(svc, user.chat_id, ver, region, clusters, data.get("city_name"), head, "", markup))


@router.callback_query(K.Cb.filter(F.a == "retype"))
async def cb_retype(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    region_id = data.get("region")
    if region_id not in REGIONS:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    if callback_data.v == "city":
        await state.set_state(Add.city)
        await show(svc.ui, user, "🏙 <b>Напишіть населений пункт ще раз</b>", K.prompt_kb(region_id), cb)
    else:
        await state.set_state(Add.street)
        await show(svc.ui, user, street_prompt(region_id, data.get("city_name")), K.prompt_kb(region_id), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "street"))
async def cb_street(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    name = (data.get("streets") or {}).get(callback_data.v)
    if not name or "region" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    await cb.answer()
    await choose_street(user, state, svc, int(callback_data.v), name)


async def choose_street(user: User, state: FSMContext, svc: Svc, cluster_id: int, name: str) -> None:
    data = await state.get_data()
    region = REGIONS[data["region"]]
    c = svc.index.cluster(_key(data), cluster_id)
    ids = c.ids if c else [cluster_id]
    try:
        if c:
            ids = await svc.index.resolve(svc.addr_api, region, _key(data), c)  # YASNO street ids can change
    except SourceError:
        pass
    await state.update_data(street_id=ids[0], street_ids=ids, street_name=name, street_qual=c.qual if c else None)
    await state.set_state(Add.house)
    hint = data.get("house_hint")
    try:
        if hint:
            await show_houses(user, state, svc, hint)
            return
        lists = await asyncio.gather(*(svc.addr_api.houses(region, sid, "", data.get("city_id")) for sid in ids))
    except SourceError:
        await svc.ui.panel(user.chat_id, lookup_down_text(), K.prompt_kb(region.id))
        return
    complete = all(len(x) < 20 for x in lists)  # the API caps results at 20; don't offer a truncated list
    houses = _dedupe([(h.id, h.name, sid) for sid, hs in zip(ids, lists) for h in hs])
    text = f"🏠 <b>{escape(name)}</b>\n\nНапишіть номер будинку"
    if complete and 0 < len(houses) <= 40:
        await state.update_data(houses={str(h[0]): [h[1], h[2]] for h in houses})
        await svc.ui.panel(user.chat_id, text + " або оберіть зі списку:",
                           K.houses_kb([(h[1], str(h[0])) for h in houses], region.id))
    else:
        await svc.ui.panel(user.chat_id, text + ":", K.prompt_kb(region.id))


def _dedupe(houses: list[tuple[int, str, int]]) -> list[tuple[int, str, int]]:
    seen: set[str] = set()
    out = []
    for h in sorted(houses, key=lambda h: (house_digits(h[1]).zfill(6), norm_house(h[1]))):
        k = norm_house(h[1])
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out


# ======================================================================
# house
# ======================================================================
async def show_houses(user: User, state: FSMContext, svc: Svc, q: str) -> None:
    """Resolve a house number typed by the user.

    An exact match moves on. If the same number appears under several street records,
    compare their groups first. Otherwise offer similar numbers.
    """
    data = await state.get_data()
    region = REGIONS[data["region"]]
    street = data.get("street_name", "")
    ids: list[int] = data.get("street_ids") or [data["street_id"]]
    digits = house_digits(q)
    lists = await asyncio.gather(*(svc.addr_api.houses(region, sid, digits or q, data.get("city_id")) for sid in ids))
    found = [(h.id, h.name, sid) for sid, hs in zip(ids, lists) for h in hs]
    exact = [h for h in found if norm_house(h[1]) == norm_house(q)]
    if exact:
        if len(exact) > 1:
            groups = await asyncio.gather(*(svc.addr_api.group(region, h[2], h[0], data.get("city_id")) for h in exact))
            if len({g for g in groups if g}) > 1:
                # Same number under several records with different groups: let the user pick
                await state.update_data(houses={str(h[0]): [h[1], h[2]] for h in exact})
                names = {m.id: m.name for m in (svc.index.cluster_of(_key(data), ids[0]) or Cluster(0, "")).members}
                await svc.ui.panel(
                    user.chat_id,
                    f"🏠 Будинок {escape(q)} записано в довіднику кілька разів з різними чергами. Оберіть свій запис:",
                    K.search_kb([(f"{names.get(h[2], street)}, {h[1]}", "house", str(h[0])) for h in exact], region.id),
                )
                return
        h = exact[0]
        await choose_house(user, state, svc, h[0], h[1], h[2])
        return
    similar = _dedupe([h for h in found if digits and house_digits(h[1]) == digits])
    log.info("House search '%s' on %s: no exact match, %d similar", q, street, len(similar))
    if not similar:
        await svc.ui.panel(
            user.chat_id,
            f"🏠 <b>{escape(street)}</b>\n\n🔍 Будинок «{escape(q)}» не знайшов. Напишіть номер ще раз:",
            K.prompt_kb(region.id),
        )
        return
    await state.update_data(houses={str(h[0]): [h[1], h[2]] for h in similar[:40]})
    if len(similar) == 1:
        h = similar[0]
        await svc.ui.panel(user.chat_id, f"🔎 <b>Це ваша адреса?</b>\n\n📍 {escape(street)}, {escape(h[1])}",
                           K.confirm_house_kb(h[0], region.id))
        return
    await svc.ui.panel(
        user.chat_id,
        f"🏠 <b>{escape(street)}</b>\n\nБудинку «{escape(q)}» точно немає, ось схожі — оберіть свій або напишіть інший номер:",
        K.houses_kb([(h[1], str(h[0])) for h in similar[:40]], region.id),
    )


@router.message(StateFilter(Add.house), F.text)
async def on_house(msg: Message, state: FSMContext, user: User, svc: Svc) -> None:
    await tidy(msg, svc.tg)
    data = await state.get_data()
    q = re.sub(r"^(буд\.?|будинок|дом|д\.|№)\s*", "", (msg.text or "").strip(), flags=re.IGNORECASE)
    if not q:
        return
    try:
        await show_houses(user, state, svc, q)
    except SourceError:
        await svc.ui.panel(user.chat_id, lookup_down_text(), K.prompt_kb(data["region"]))


@router.callback_query(K.Cb.filter(F.a == "retype_house"))
async def cb_retype_house(cb: CallbackQuery, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    if "street_id" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    await state.set_state(Add.house)
    await show(svc.ui, user, f"🏠 <b>{escape(data.get('street_name', ''))}</b>\n\nНапишіть номер будинку:",
               K.prompt_kb(data["region"]), cb)
    await cb.answer()


@router.callback_query(K.Cb.filter(F.a == "house"))
async def cb_house(cb: CallbackQuery, callback_data: K.Cb, state: FSMContext, user: User, svc: Svc) -> None:
    data = await state.get_data()
    entry = (data.get("houses") or {}).get(callback_data.v)
    if not entry or "street_id" not in data:
        await cb.answer("Почніть спочатку", show_alert=True)
        return
    await cb.answer("Визначаю чергу…")
    await choose_house(user, state, svc, int(callback_data.v), entry[0], entry[1])


async def choose_house(user: User, state: FSMContext, svc: Svc, house_id: int, name: str, street_id: int) -> None:
    data = await state.get_data()
    region = REGIONS[data["region"]]
    await state.update_data(house_name=name)
    try:
        group = await svc.addr_api.group(region, street_id, house_id, data.get("city_id"))
    except SourceError:
        group = None
    await state.set_state(None)
    if not group:
        await show_group_picker(None, user, svc.engine, svc.ui, region.id, "grp",
                                prefix="😕 Не вдалося автоматично визначити чергу для цієї адреси.\n\n")
        return
    await ask_label(user, state, svc, group)


# ======================================================================
# address label (plus a map of the house)
# ======================================================================
async def ask_label(user: User, state: FSMContext, svc: Svc, group: str) -> None:
    await state.update_data(group=group)
    await state.set_state(Add.label)
    data = await state.get_data()
    addr = ", ".join(x for x in (data.get("city_name"), data.get("street_name"), data.get("house_name")) if x)
    taken = {a.label for a in await svc.store.addresses(user.chat_id)}
    base = f"✅ Ваша черга: <b>{group}</b>\n" + (f"📍 {escape(addr)}\n" if addr else "")
    ask = "\nЯк назвати цю адресу? Оберіть або напишіть свою назву."
    markup = K.labels_kb(taken)
    ver = await svc.ui.panel(user.chat_id, base + ask, markup)
    if data.get("street_name") and data.get("house_name"):
        svc.background(map_house(svc, user.chat_id, ver, state, data, base, ask, markup))


async def map_house(svc: Svc, chat_id: int, ver: int, state: FSMContext, data: dict, base: str, ask: str,
                    markup: InlineKeyboardMarkup) -> None:
    region = REGIONS[data["region"]]
    p = await svc.geo.house(region, data["street_name"], data["house_name"], data.get("city_name"))
    if p is None:
        return
    await state.update_data(lat=p.lat, lon=p.lon)
    png = await svc.maps.render([Marker(p.lat, p.lon)], max_zoom=17)
    caption = base + (f"🏙 {escape(p.area)}\n" if p.area else "") + ask
    if png:
        await svc.ui.panel_photo(chat_id, png, caption, with_map_link(markup, p), if_version=ver)
