"""Адблок для чужих ботов в чате.

Работает через Bot-to-Bot Communication Mode (включается у Моники в @BotFather):
Моника — админ, поэтому видит сообщения других ботов в группе.

Настройки в .env:
  ADBLOCK_BOTS=7084965046,7896566560,6704842953   — за кем следим (по умолчанию — эти три)
  ADBLOCK_MODE=watch | delete                      — watch: только записывать в лог (по умолчанию)

  ADBLOCK_ADMINS=123,456                           — кто может смотреть лог (пусто — никто)

Команды для ADBLOCK_ADMINS (только ЛС):
  адблок                 — режим и статистика за 7 дней
  адблок реклама [N]     — последние N сообщений, которые сочтены рекламой
  адблок чисто [N]       — последние N сообщений, которые рекламой НЕ сочтены
  адблок лог [N]         — последние N сообщений вообще
"""
from __future__ import annotations

import logging
import os
import random
import re
from dataclasses import dataclass
from html import escape

from aiogram import F, Router
from aiogram.enums import MessageEntityType
from aiogram.types import Message

from common.db.adblock import (
    cleanup_old,
    ensure_adblock_table,
    get_recent,
    get_stats,
    log_bot_message,
    mark_deleted,
)

logger = logging.getLogger(__name__)


def _env_ids(name: str) -> set[int]:
    return {
        int(x) for x in os.getenv(name, "").replace(" ", "").split(",")
        if x.lstrip("-").isdigit()
    }


# Кто может читать лог адблока. Как с TGA_ADMINS: сначала cfg.py,
# а если там переменной нет (cfg на проде правится руками) — прямо из .env.
try:
    from cfg import ADBLOCK_ADMINS
except ImportError:
    ADBLOCK_ADMINS = _env_ids("ADBLOCK_ADMINS")


BOT_NAMES = {
    7084965046: "@GIFgarem_bot",
    7896566560: "@Horny_GaremBot",
    6704842953: "@garem_chatbot",
}
WATCHED_BOTS: set[int] = _env_ids("ADBLOCK_BOTS") or set(BOT_NAMES)
MODE = os.getenv("ADBLOCK_MODE", "watch").strip().lower()
DELETE_ENABLED = MODE == "delete"

# Первая версия признаков. Подкручиваем по реальным примерам из «адблок реклама / чисто».
AD_KEYWORDS = (
    "реклама", "#реклама", "#ad", "спонсор", "партнёр", "партнер", "erid",
    "подпишись", "подписывайся", "подписаться", "промокод", "скидк", "переходи",
)
LINK_ENTITY_TYPES = {MessageEntityType.URL, MessageEntityType.TEXT_LINK}
TG_LINK_RE = re.compile(r"(t\.me/|telegram\.me/|https?://)", re.IGNORECASE)

router = Router()
# Ловим только сообщения отслеживаемых ботов в группах — всё остальное идёт мимо
router.message.filter(
    F.chat.type.in_({"group", "supergroup"}),
    F.from_user.id.in_(WATCHED_BOTS),
)


@dataclass
class Verdict:
    is_ad: bool
    is_reply: bool
    has_link: bool
    has_url_btn: bool
    reasons: list[str]


def classify(message: Message) -> Verdict:
    text = message.text or message.caption or ""
    entities = (message.entities or []) + (message.caption_entities or [])

    has_link = any(e.type in LINK_ENTITY_TYPES for e in entities) or bool(TG_LINK_RE.search(text))

    has_url_btn = False
    markup = message.reply_markup
    if markup is not None and getattr(markup, "inline_keyboard", None):
        has_url_btn = any(btn.url for row in markup.inline_keyboard for btn in row)

    # Ответ на сообщение человека — почти наверняка полезный ответ на команду
    reply = message.reply_to_message
    is_reply = reply is not None and reply.from_user is not None and not reply.from_user.is_bot

    low = text.lower()
    found_kw = [kw for kw in AD_KEYWORDS if kw in low]

    reasons: list[str] = []
    if has_link:
        reasons.append("ссылка")
    if has_url_btn:
        reasons.append("кнопка-ссылка")
    if found_kw:
        reasons.append("слова: " + ", ".join(found_kw[:3]))

    is_ad = not is_reply and bool(reasons)
    if is_reply:
        reasons.append("реплай человеку")

    return Verdict(is_ad, is_reply, has_link, has_url_btn, reasons)


# ---------- сам адблок ----------

@router.message()
async def adblock_watch(message: Message, pool):
    await ensure_adblock_table(pool)
    v = classify(message)

    log_id = await log_bot_message(
        pool,
        chat_id=message.chat.id,
        message_id=message.message_id,
        bot_id=message.from_user.id,
        text=(message.text or message.caption or "")[:2000] or f"[{message.content_type}]",
        is_reply=v.is_reply,
        has_link=v.has_link,
        has_url_btn=v.has_url_btn,
        is_ad=v.is_ad,
        reasons="; ".join(v.reasons),
    )

    if v.is_ad and DELETE_ENABLED:
        try:
            await message.delete()
            await mark_deleted(pool, log_id)
        except Exception:
            logger.warning("Adblock: не удалось удалить msg=%s", message.message_id, exc_info=True)

    if random.random() < 0.01:  # изредка чистим старые записи
        await cleanup_old(pool)


# ---------- просмотр лога (ЛС, только админы) ----------

admin_router = Router()
admin_router.message.filter(F.chat.type == "private", F.from_user.id.in_(set(ADBLOCK_ADMINS)))

LOG_CMD_RE = re.compile(r"^\s*адблок\s+(реклама|чисто|лог)(?:\s+(\d+))?\s*$", re.IGNORECASE)


def _msg_link(chat_id: int, message_id: int) -> str | None:
    s = str(chat_id)
    if s.startswith("-100"):  # супергруппа: t.me/c/<id без -100>/<msg>
        return f"https://t.me/c/{s[4:]}/{message_id}"
    return None


@admin_router.message(F.text.func(lambda t: (t or "").strip().lower() in {"адблок", "адблок стата"}))
async def adblock_stats(message: Message, pool):
    await ensure_adblock_table(pool)
    rows = await get_stats(pool, 7)

    lines = [
        "<b>Адблок</b>",
        f"Режим: <b>{'удаление' if DELETE_ENABLED else 'только смотрю'}</b>",
        "Слежу за: " + ", ".join(escape(BOT_NAMES.get(b, str(b))) for b in sorted(WATCHED_BOTS)),
        "",
        "<b>За 7 дней</b> (всего / реклама / удалено):",
    ]
    if not rows:
        lines.append("<i>Пока ни одного сообщения. Проверь, что Bot-to-Bot Mode включён у Моники в @BotFather</i>")
    for r in rows:
        name = escape(BOT_NAMES.get(r["bot_id"], str(r["bot_id"])))
        lines.append(f"{name}: {r['total']} / {r['ads']} / {r['deleted']}")

    lines += ["", "Посмотреть: <code>адблок реклама</code>, <code>адблок чисто</code>, <code>адблок лог</code>"]
    await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


@admin_router.message(F.text.func(lambda t: bool(LOG_CMD_RE.match(t or ""))))
async def adblock_log(message: Message, pool):
    await ensure_adblock_table(pool)
    m = LOG_CMD_RE.match(message.text)
    kind = m.group(1).lower()
    limit = min(int(m.group(2) or 10), 30)
    only_ads = {"реклама": True, "чисто": False, "лог": None}[kind]

    rows = await get_recent(pool, limit, only_ads)
    if not rows:
        await message.answer("Записей нет")
        return

    # Склеиваем записи в сообщения до ~3800 символов, чтобы не словить флуд-лимит
    chunk = ""
    for r in rows:
        name = escape(BOT_NAMES.get(r["bot_id"], str(r["bot_id"])))
        mark = "🚫 реклама" if r["is_ad"] else "✅ не реклама"
        if r["deleted"]:
            mark += " (удалено)"
        link = _msg_link(r["chat_id"], r["message_id"])
        parts = [
            f"<b>{name}</b> · {mark} · {r['created_at']:%d.%m %H:%M}",
            f"<i>Почему: {escape(r['reasons'] or '—')}</i>",
            escape((r["text"] or "")[:500]),
        ]
        if link and not r["deleted"]:
            parts.append(f'<a href="{link}">открыть в чате</a>')
        entry = "\n".join(parts) + "\n\n"

        if chunk and len(chunk) + len(entry) > 3800:
            await message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = ""
        chunk += entry

    if chunk:
        await message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
