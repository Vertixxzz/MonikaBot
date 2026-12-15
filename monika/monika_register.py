from __future__ import annotations
import logging
from aiogram import Dispatcher, Router

from .middlewares.messagestats import MessageStatsMiddleware
from .handlers.greetings import register_greetings

from .handlers.promote import router as promote_router
from .handlers.stats import router as stats_router
from .handlers.help import router as help_router
from .handlers.garem import router as garem_router
from .handlers.day import router as day_router
from .handlers.beer import router as beer_router
from .handlers.dinki import router as dinki_router
from .handlers.speech_rec import router as sr_router
from .handlers.translate import router as translate_router
from .handlers.alive import router as alive_router
from .handlers.ecomoniks import router as ec_router
from .handlers.warn import router as warn_router
from .handlers.remember import router as remember_router
from .handlers.antiiris import router as antiiris_router
from .handlers.silence import router as silence_router
from .handlers.weather import router as weather_router
from .handlers.spam import router as spam_router
from .handlers.brutemute import router as anton_router
from .handlers.openai import router as openai_router
from .handlers.promo import router as promo_router
from .handlers.secret import router as secret_router
from .handlers.wedding import router as wedding_router
from .handlers.antiharem import router as antiharem_router
from .handlers.kick import router as kick_router
from .handlers.ban import router as ban_router
from .handlers.mute import router as mute_router
from .handlers.tga import router as tga_router
from .handlers.tga_admin import router as tga_admin_router
from .handlers.tga_vote import router as tga_vote_router, register_vote_deeplink
from .handlers.garem_spawns import router as garem_spawns_router
from .handlers.adblock import router as adblock_router, admin_router as adblock_admin_router
from .handlers.outage import router as outage_router
from .handlers.outage_notify import router as outage_notify_router
logger = logging.getLogger(__name__)


def register_monika_middlewares(dp: Dispatcher, pool) -> None:
    dp.message.middleware(MessageStatsMiddleware(pool))
    logger.info("Middlewares registered (message_stats)")


def register_monika_handlers(dp: Dispatcher) -> None:
    # «/start vote» (кнопка «Голосовать») — раньше приветствия, иначе /start заберёт приветствие
    register_vote_deeplink(dp)
    register_greetings(dp)

    routers: tuple[Router, ...] = (
        garem_spawns_router,  # спавны гаремников с /claim — раньше адблока, он ловит всё от этих ботов
        adblock_router,  # сообщения чужих ботов — до всех остальных хендлеров
        adblock_admin_router,  # «адблок ...» в ЛС — раньше опроса, чтобы не записалось как ответ
        tga_admin_router,  # админ-команды «тга ...» раньше опроса, чтобы не записались как ответ
        tga_vote_router,  # до опроса: «моника голосование» не должна записаться как номинант
        tga_router,  # первым: в состоянии опроса ответы не должны уходить в другие хендлеры
        outage_router,  # «свет/график <город>» — графики отключений
        outage_notify_router,  # «моника (не) напоминай свет» — напоминания в личку
        kick_router,
        ban_router,
        mute_router,
        wedding_router,
        antiharem_router,
        secret_router,
        promote_router,
        promo_router,
        openai_router,
        weather_router,
        stats_router,
        help_router,
        garem_router,
        day_router,
        beer_router,
        dinki_router,
        translate_router,
        alive_router,
        ec_router,
        warn_router,
        remember_router,
        antiiris_router,
        spam_router,
        anton_router,
    )

    for r in routers:
        dp.include_router(r)

    logger.info("Handlers registered (functions: 1, routers: %d)", len(routers))



