"""Сундуки и предметы у Юри.

  юри открыть сундук          — тратит сундук + ключ, выдаёт случайный предмет
  юри инвентарь               — сундуки, ключи и предметы
  юри использовать <предмет>  — применить активный предмет (по названию или его началу)

Сундуки выдаёт Моника («дай денег», шанс 33%), ключи продаёт Юри («продай ключ»).
Всё привязано к чату, где получено — это намеренно.
"""
from __future__ import annotations

import logging
import random
import re
from html import escape

from aiogram import F, Router, types

from common.db.items import add_item, ensure_items_table, get_items, has_item, take_item
from common.db.lootboxes import get_lootbox_inventory, open_box_with_item
from yuri.items.catalog import (
    BOOKMARK_ID,
    BOOKMARK_KEEP_KEY_CHANCE,
    ITEMS,
    chance_percent,
    find_item,
    roll_item,
)
from yuri.items.effects import EFFECTS, EffectContext

logger = logging.getLogger(__name__)
router = Router()

USE_RE = re.compile(r"^\s*юри\s+использовать\s+(.+?)\s*$", re.IGNORECASE | re.DOTALL)

KIND_LABEL = {"active": "активка", "passive": "пассивка"}


def _cmd(t: str | None) -> str:
    return re.sub(r"\s+", " ", (t or "").strip().lower())


# ---------- открыть сундук ----------

@router.message(F.text.func(lambda t: _cmd(t) in {"юри открыть сундук", "юри открыть"}))
async def open_chest(message: types.Message, pool):
    await ensure_items_table(pool)
    chat_id, user_id = message.chat.id, message.from_user.id

    boxes, keys = await get_lootbox_inventory(pool, chat_id, user_id)
    if boxes <= 0:
        await message.reply("У тебя нет сундуков.. их иногда даёт Моника, когда просишь денег")
        return
    if keys <= 0:
        await message.reply("Сундук заперт.. нужен ключ. <code>продай ключ</code> — и я помогу", parse_mode="HTML")
        return

    # Пассивка «Закладка Юри»: шанс не потратить ключ
    keep_key = (
        await has_item(pool, chat_id, user_id, BOOKMARK_ID)
        and random.random() < BOOKMARK_KEEP_KEY_CHANCE
    )

    item = roll_item()
    result = await open_box_with_item(pool, user_id, chat_id, item.id, keep_key=keep_key)
    if result is None:  # кто-то успел потратить сундук/ключ параллельно
        await message.reply("Х-хм.. сундук или ключ куда-то пропали. Попробуй ещё раз")
        return

    boxes_left, keys_left, qty = result
    text = (
        "Щёлк.. сундук открыт!\n\n"
        f"{item.emoji} <b>{escape(item.name)}</b> <i>({KIND_LABEL[item.kind]})</i>\n"
        f"{escape(item.description)}\n"
        f"У тебя таких: <code>{qty}</code>\n\n"
    )
    if keep_key:
        text += "🔖 Закладка сработала — ключ остался цел!\n"
    text += f"Сундуков: <code>{boxes_left}</code> · ключей: <code>{keys_left}</code>"
    if item.kind == "active":
        text += f"\n\nИспользовать: <code>юри использовать {escape(item.name.lower())}</code>"

    await message.reply(text, parse_mode="HTML")


# ---------- инвентарь ----------

@router.message(F.text.func(lambda t: _cmd(t) in {"юри инвентарь", "юри инв"}))
async def inventory(message: types.Message, pool):
    await ensure_items_table(pool)
    chat_id, user_id = message.chat.id, message.from_user.id

    boxes, keys = await get_lootbox_inventory(pool, chat_id, user_id)
    owned = await get_items(pool, chat_id, user_id)

    lines = [
        "<b>Твой инвентарь</b>",
        f"📦 Сундуков: <code>{boxes}</code> · 🗝 ключей: <code>{keys}</code>",
        "",
    ]

    if not owned:
        lines.append("<i>Предметов пока нет.. открой сундук: </i><code>юри открыть сундук</code>")
    else:
        for item_id, qty in sorted(owned.items(), key=lambda kv: kv[0]):
            item = ITEMS.get(item_id)
            if item is None:  # предмет убрали из каталога, а в БД он остался
                lines.append(f"❔ <code>{escape(item_id)}</code> ×{qty} <i>(больше не существует)</i>")
                continue
            lines.append(
                f"{item.emoji} <b>{escape(item.name)}</b> ×{qty} <i>({KIND_LABEL[item.kind]})</i>\n"
                f"    {escape(item.description)}"
            )
        lines += ["", "Активку можно применить: <code>юри использовать &lt;название&gt;</code>"]

    await message.reply("\n".join(lines), parse_mode="HTML")


# ---------- что может выпасть ----------

@router.message(F.text.func(lambda t: _cmd(t) in {"юри предметы", "юри сундук"}))
async def item_list(message: types.Message):
    lines = ["<b>Что может лежать в сундуке</b>", ""]
    for item in sorted(ITEMS.values(), key=lambda i: -i.weight):
        lines.append(
            f"{item.emoji} <b>{escape(item.name)}</b> — {chance_percent(item):.0f}% "
            f"<i>({KIND_LABEL[item.kind]})</i>\n    {escape(item.description)}"
        )
    await message.reply("\n".join(lines), parse_mode="HTML")


# ---------- использовать ----------

@router.message(F.text.func(lambda t: _cmd(t).startswith("юри использовать")))
async def use_item(message: types.Message, pool):
    await ensure_items_table(pool)
    m = USE_RE.match(message.text or "")
    if not m:
        await message.reply("Формат: <code>юри использовать &lt;название предмета&gt;</code>", parse_mode="HTML")
        return

    item = find_item(m.group(1))
    if item is None:
        await message.reply("Не понимаю, о каком предмете речь.. посмотри <code>юри инвентарь</code>", parse_mode="HTML")
        return

    if item.kind == "passive":
        await message.reply(f"{item.emoji} {escape(item.name)} работает сам, пока лежит в инвентаре", parse_mode="HTML")
        return

    fn = EFFECTS.get(item.id)
    if fn is None:
        logger.error("Item %s has no effect registered", item.id)
        await message.reply("Я.. пока не знаю, как этим пользоваться")
        return

    chat_id = message.chat.id
    user = message.from_user

    left = await take_item(pool, chat_id, user.id, item.id)
    if left is None:
        await message.reply(f"У тебя нет предмета «{escape(item.name)}»", parse_mode="HTML")
        return

    ctx = EffectContext(
        pool=pool,
        message=message,
        chat_id=chat_id,
        user_id=user.id,
        username=user.username or user.full_name,
    )
    try:
        res = await fn(ctx)
    except Exception:
        logger.exception("Item effect failed: %s user=%s", item.id, user.id)
        await add_item(pool, chat_id, user.id, item.id)  # вернуть предмет
        await message.reply("Ой.. что-то пошло не так. Я вернула предмет обратно")
        return

    if not res.ok:
        await add_item(pool, chat_id, user.id, item.id)
        await message.reply(res.text, parse_mode="HTML")
        return

    await message.reply(
        f"{item.emoji} <b>{escape(item.name)}</b> использован!\n{res.text}\n\n"
        f"Осталось: <code>{left}</code>",
        parse_mode="HTML",
    )
