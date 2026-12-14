"""Продажа дубликатов карточек Юри.

  юри продать <ник>          — продать одну лишнюю копию
  юри продать <ник> <N>      — продать N лишних копий
  юри продать <ник> все      — продать все лишние копии
  + кнопка «Продать дубль» в открытой карточке из «юри коллекция»

Последняя копия не продаётся никогда. Цена — половина RARITY_PRICE (см. common/db/gacha_sell.py).
"""
from __future__ import annotations

import logging
import re
from html import escape

from aiogram import F, Router, types

from common.db.gacha_sell import SellResult, sell_duplicates
from common.db.utilities import get_user_id_by_username
from yuri.handlers.collection import CB_SELL, kb_card_view, parse_cb

logger = logging.getLogger(__name__)
router = Router()

SELL_RE = re.compile(r"^\s*юри\s+продать(?:\s+(\S+))?(?:\s+(\d+|все|всё))?\s*$", re.IGNORECASE)


def _fail_text(res: SellResult) -> str:
    if res.reason == "NO_CARD":
        return "Х-хм.. у тебя нет такой карточки в коллекции"
    if res.reason == "NO_DUPLICATES":
        return "Это твоя единственная копия.. я не могу её забрать"
    if res.reason == "NOT_ENOUGH_COPIES":
        return f"У тебя только {res.duplicates} лишних копий этой карточки"
    return "Что-то пошло не так.."


# ---------- команда ----------

@router.message(F.text.func(lambda t: t and t.lower().strip().startswith("юри продать")))
async def sell_command(message: types.Message, pool):
    m = SELL_RE.match(message.text or "")
    if not m or not m.group(1):
        await message.reply(
            "Формат: <code>юри продать &lt;ник&gt; [количество|все]</code>\n"
            "Продаются только лишние копии — последняя остаётся у тебя",
            parse_mode="HTML",
        )
        return

    nick, amount_raw = m.group(1), m.group(2)
    if amount_raw is None:
        amount: int | None = 1
    elif amount_raw.lower() in ("все", "всё"):
        amount = None  # все дубликаты
    else:
        amount = int(amount_raw)
        if amount <= 0:
            await message.reply("Количество должно быть больше нуля")
            return

    card_user_id = await get_user_id_by_username(pool, nick)
    if not card_user_id:
        await message.reply("Я не нашла человека с таким ником..")
        return

    user = message.from_user
    res = await sell_duplicates(
        pool,
        chat_id=message.chat.id,
        owner_id=user.id,
        username=user.username or user.full_name,
        card_user_id=card_user_id,
        amount=amount,
    )

    if not res.ok:
        await message.reply(_fail_text(res))
        return

    await message.reply(
        f"Продала <b>{res.sold}</b> шт. карточки {escape(nick.lstrip('@'))} "
        f"({escape(res.rarity)}) за <code>{res.earned}</code>\n"
        f"Осталось копий: <code>{res.copies_left}</code>\n"
        f"Твой баланс: <code>{res.balance_after}</code>",
        parse_mode="HTML",
    )


# ---------- кнопка в коллекции ----------

@router.callback_query(F.data.startswith(f"{CB_SELL}:"))
async def sell_button(q: types.CallbackQuery, pool):
    parsed = parse_cb(q.data, 3)
    if not q.message or not parsed:
        await q.answer()
        return
    owner_id, page, card_user_id = parsed

    if q.from_user.id != owner_id:
        await q.answer("Это меню не для тебя", show_alert=True)
        return

    user = q.from_user
    res = await sell_duplicates(
        pool,
        chat_id=q.message.chat.id,
        owner_id=owner_id,
        username=user.username or user.full_name,
        card_user_id=card_user_id,
        amount=1,
    )

    if not res.ok:
        await q.answer(_fail_text(res), show_alert=True)
    else:
        await q.answer(
            f"Продано за {res.earned}. Баланс: {res.balance_after}",
            show_alert=False,
        )

    # Обновляем кнопку: новое число лишних копий или только «Назад», если дублей не осталось
    copies = res.copies_left
    if copies <= 0:
        return
    try:
        await q.message.edit_reply_markup(
            reply_markup=kb_card_view(owner_id, page, card_user_id, copies, res.rarity),
        )
    except Exception:
        logger.debug("Не удалось обновить кнопки карточки", exc_info=True)
