"""Entry point: python -m bot"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from .addrdb import AddressIndex
from .address_flow import router as address_router
from .config import TZ, load_config
from .engine import Engine
from .geo import Geo
from .handlers import UserMiddleware, router
from .jobs import Jobs
from .regions import REGIONS
from .sources import YasnoAddresses
from .sources.http import make_session
from .staticmap import MapRenderer
from .store import Store
from .svc import Svc
from .tg import Tg
from .ui import UI

log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="start", description="Головне меню"),
    BotCommand(command="today", description="Графік на сьогодні"),
    BotCommand(command="tomorrow", description="Графік на завтра"),
    BotCommand(command="addresses", description="Мої адреси"),
    BotCommand(command="settings", description="Налаштування сповіщень"),
    BotCommand(command="help", description="Як це працює"),
]
DESCRIPTION = (
    "Графіки відключень світла для Києва, Київщини, Дніпропетровщини та Одещини.\n\n"
    "• Закріплений статус: є світло чи ні і до котрої\n"
    "• Перевіряю кілька джерел (YASNO, ДТЕК) і показую графік, щойно він зʼявився\n"
    "• Попередження перед вимкненням, графік на завтра, екстрені відключення\n"
    "• Без сміття в чаті: старі сповіщення прибираю сам"
)
SHORT = "Чи є світло і до котрої — за графіками YASNO та ДТЕК. Сповіщення без сміття в чаті."


async def setup_profile(bot: Bot) -> None:
    try:
        await bot.set_my_commands(COMMANDS)
        await bot.set_my_description(DESCRIPTION)
        await bot.set_my_short_description(SHORT)
    except Exception as e:  # noqa: BLE001
        log.warning("Failed to update bot profile: %s", e)


async def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    store = Store(cfg.db_path)
    await store.open()
    session = make_session()
    engine = Engine(session)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    tg = Tg(bot, store)
    ui = UI(store, engine, tg)
    jobs = Jobs(store, engine, tg, ui, cfg)
    addr_api = YasnoAddresses(session)
    index = AddressIndex(store)
    await index.open()
    geo = Geo(store, session)
    await geo.open()
    maps = MapRenderer(cfg.db_path.parent / "tiles", session)
    svc = Svc(store, engine, tg, ui, addr_api, index, geo, maps, cfg)

    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(UserMiddleware(store))
    dp.callback_query.outer_middleware(UserMiddleware(store))
    dp.include_router(address_router)  # must precede the main router, which has a catch-all text handler
    dp.include_router(router)
    dp.workflow_data.update(store=store, engine=engine, tg=tg, ui=ui, config=cfg, addr_api=addr_api, svc=svc)

    me = await bot.get_me()
    log.info("Starting bot @%s", me.username)
    await setup_profile(bot)
    await engine.refresh()
    await jobs.detect_changes(datetime.now(TZ))
    for h in engine.health.values():
        log.info("Source %s/%s: %s", h.source, h.region, "OK" if h.ok else h.last_error)

    bg = asyncio.create_task(jobs.run())
    # Build the Kyiv street index in the background if it is missing or older than a week.
    svc.background(index.ensure_harvested(addr_api, REGIONS["kyiv"]))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), drop_pending_updates=False)
    finally:
        bg.cancel()
        await session.close()
        await store.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code not in (None, 0):
            raise
