"""Эффекты активных предметов.

Эффект — async-функция (ctx) -> EffectResult. Предмет списывается ДО вызова эффекта;
если эффект вернул ok=False или упал, предмет возвращается в инвентарь.
"""
from __future__ import annotations

import random
from html import escape
from dataclasses import dataclass
from typing import Awaitable, Callable

from aiogram.types import Message

from common.db.economics import add_balance
from common.db.gacha import roll_once
from common.db.utilities import get_usernames_by_ids


@dataclass
class EffectContext:
    pool: object
    message: Message
    chat_id: int
    user_id: int
    username: str


@dataclass
class EffectResult:
    ok: bool
    text: str  # HTML


EffectFn = Callable[[EffectContext], Awaitable[EffectResult]]
EFFECTS: dict[str, EffectFn] = {}


def effect(item_id: str):
    def deco(fn: EffectFn) -> EffectFn:
        EFFECTS[item_id] = fn
        return fn
    return deco


# ---------- примеры ----------

@effect("coin_pouch")
async def _coin_pouch(ctx: EffectContext) -> EffectResult:
    amount = random.randint(300, 1500)
    await add_balance(ctx.pool, ctx.user_id, ctx.username, amount)
    return EffectResult(True, f"Внутри было <code>{amount}</code> докидолларов!")


@effect("roll_ticket")
async def _roll_ticket(ctx: EffectContext) -> EffectResult:
    res = await roll_once(ctx.pool, ctx.chat_id, ctx.user_id, ctx.username, cost=0)
    if not res.ok:
        return EffectResult(False, "Пул карточек пустой.. я верну тебе билет")

    names = await get_usernames_by_ids(ctx.pool, [int(res.dropped_user_id)])
    who = escape(names.get(int(res.dropped_user_id), str(res.dropped_user_id)))
    return EffectResult(
        True,
        f"Бесплатная крутка! Выпала карточка <b>{who}</b> "
        f"(копий: <code>x{res.copies}</code>)\n"
        f"Посмотреть её можно в <code>юри коллекция</code>",
    )
