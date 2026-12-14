"""Уборка спавнов гача-ботов («гаремников»).

Гаремник присылает «Тут заблудилась вайфу! ... отправив /claim» → Моника удаляет спавн
и держит в чате одно своё объявление со счётчиком. Голый /claim от человека ловит вайфу
у гаремников (они его видят и без спавна), а Моника после этого убирает объявление.

Конец волны — что наступит раньше:
  1. человек написал голый /claim → объявление удаляется через CLAIM_GRACE_SEC секунд
     (гаремники успевают ответить на команду);
  2. SPAWN_WAVE_TIMEOUT_MIN минут без новых спавнов.

Гаремник с картинкой (@garem_chatbot) — отдельная волна: Моника удаляет его спавн и держит
одно своё объявление с той же картинкой (новый спавн подменяет картинку). Тут нужно угадать
имя (/claim <имя>), поэтому попытки людей волну не заканчивают. Конец волны:
  1. ответ бота «…Вы забрали …» — кто-то угадал;
  2. SPAWN_PICTURE_TIMEOUT_MIN минут без спавнов (сам спавн у бота сгорает за 5–10 минут).

Включение — в каждом чате отдельно, командой для админов чата (хранится в БД):
  моника чистка                   — что включено в этом чате
  моника чистка вкл / выкл        — текстовые спавны
  моника чистка картинки вкл / выкл — спавны с картинкой
В .env остаётся общий рубильник SPAWN_CLEANUP_ALLOWED=0 — выключает всё во всех чатах.

Моника НИКОГДА не отвечает ботам: только удаляет их сообщения и пишет/правит своё.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import InputMediaPhoto, Message

from common.db.adblock import ensure_adblock_table, log_bot_message, mark_deleted
from common.db.spawn_settings import SpawnKind, SpawnSettings, load_settings, save_setting

logger = logging.getLogger(__name__)


# ---------- конфиг ----------

def _env_ids(name: str) -> set[int]:
    return {
        int(x) for x in os.getenv(name, "").replace(" ", "").split(",")
        if x.lstrip("-").isdigit()
    }


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return default


# Общий рубильник: по умолчанию разрешено, «0/false/no/off/нет» — выключить всё везде
ALLOWED = os.getenv("SPAWN_CLEANUP_ALLOWED", "1").strip().lower() not in {"0", "false", "no", "off", "нет"}

# Текстовые спавны (голый /claim)
SPAWN_BOTS: set[int] = _env_ids("SPAWN_BOTS") or {
    7084965046,  # @GIFgarem_bot
    7896566560,  # @Horny_GaremBot
}
WAVE_TIMEOUT_SEC = _env_int("SPAWN_WAVE_TIMEOUT_MIN", 10) * 60
CLAIM_GRACE_SEC = 5

ANNOUNCE_TEXT = "Боты по соседству обронили что-то ({n})… напишите /claim, чтобы всё подобрать"

CLAIM_IN_TEXT_RE = re.compile(r"/claim\b", re.IGNORECASE)
BARE_CLAIM_RE = re.compile(r"^\s*/claim\s*$", re.IGNORECASE)  # без имени и без @бота

# Спавны с картинкой (/claim <имя>)
PICTURE_BOTS: set[int] = _env_ids("SPAWN_PICTURE_BOTS") or {
    6704842953,  # @garem_chatbot
}
PICTURE_TIMEOUT_SEC = _env_int("SPAWN_PICTURE_TIMEOUT_MIN", 10) * 60

PICTURE_CAPTION = "Кто-то из ботов обронил вайфу… узнаёте? Пишите /claim <имя>, чтобы забрать"

# «Вячік, Вы забрали ⚪️ Дамп (Дни Сакамото). Вайфу пополнит ваш гарем! OwO»
CLAIM_SUCCESS_RE = re.compile(r"вы\s+забрали|пополнит\s+ваш\s+гарем", re.IGNORECASE)

# «моника чистка», «моника чистка вкл», «моника чистка картинки выкл»
CMD_RE = re.compile(
    r"^\s*моника\s+чистка(?:\s+(картинки|картинка|фото))?(?:\s+(вкл|включить|on|выкл|выключить|off))?\s*$",
    re.IGNORECASE,
)
ON_WORDS = {"вкл", "включить", "on"}
ADMIN_STATUSES = {"administrator", "creator"}


# ---------- настройки чатов (БД + кеш в памяти) ----------

# Кеш нужен, чтобы не ходить в БД на каждое сообщение бота. Меняется только через
# «моника чистка», поэтому после записи в БД просто обновляем кеш.
_SETTINGS: dict[int, SpawnSettings] = {}


async def _settings(pool, chat_id: int) -> SpawnSettings:
    s = _SETTINGS.get(chat_id)
    if s is None:
        s = await load_settings(pool, chat_id)
        _SETTINGS[chat_id] = s
    return s


async def _enabled(pool, chat_id: int, kind: SpawnKind) -> bool:
    if not ALLOWED:
        return False
    try:
        return (await _settings(pool, chat_id)).enabled(kind)
    except Exception:
        logger.exception("Spawns: не удалось прочитать настройки чата %s", chat_id)
        return False  # при сомнениях ничего не удаляем


# ---------- состояние волны (в памяти, на чат и вид объявления) ----------

@dataclass
class Wave:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    announce_id: int | None = None
    count: int = 0
    timer: asyncio.Task | None = None  # таймаут или отложенное удаление объявления


WAVES: dict[tuple[int, SpawnKind], Wave] = {}


def _wave(chat_id: int, kind: SpawnKind) -> Wave:
    return WAVES.setdefault((chat_id, kind), Wave())


def _restart_timer(bot: Bot, chat_id: int, kind: SpawnKind, delay: float, reason: str) -> None:
    wave = _wave(chat_id, kind)
    if wave.timer and not wave.timer.done():
        wave.timer.cancel()
    wave.timer = asyncio.create_task(_end_wave_later(bot, chat_id, kind, delay, reason))


async def _end_wave_later(bot: Bot, chat_id: int, kind: SpawnKind, delay: float, reason: str) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return  # таймер перезапустили — эта волна ещё не кончилась

    wave = _wave(chat_id, kind)
    async with wave.lock:
        if wave.timer is not asyncio.current_task():
            return  # пока ждали лок, таймер успели заменить
        msg_id = wave.announce_id
        wave.announce_id, wave.count, wave.timer = None, 0, None

    if msg_id is None:
        return
    try:
        await bot.delete_message(chat_id, msg_id)
        logger.info("Spawns[%s]: волна закончилась (%s), объявление %s удалено", kind, reason, msg_id)
    except Exception as e:
        logger.warning("Spawns[%s]: не удалось удалить объявление %s: %r", kind, msg_id, e)


async def _log_and_delete_spawn(message: Message, pool, reason: str) -> bool:
    """Пишет спавн в лог адблока и удаляет его. False — удалить не вышло."""
    log_id = None
    try:
        await ensure_adblock_table(pool)
        log_id = await log_bot_message(
            pool,
            chat_id=message.chat.id,
            message_id=message.message_id,
            bot_id=message.from_user.id,
            text=(message.text or message.caption or "")[:2000] or f"[{message.content_type}]",
            is_reply=message.reply_to_message is not None,
            has_link=False,
            has_url_btn=False,
            is_ad=False,
            reasons=reason,
        )
    except Exception:
        logger.exception("Spawns: не удалось записать спавн в лог")

    try:
        await message.delete()
    except Exception as e:
        logger.warning("Spawns: не удалось удалить спавн %s: %r", message.message_id, e)
        return False

    if log_id is not None:
        try:
            await mark_deleted(pool, log_id)
        except Exception:
            logger.exception("Spawns: не удалось отметить удаление в логе")
    return True


async def _drop_announce(bot: Bot, chat_id: int, msg_id: int) -> None:
    """Правка объявления упала: если оно всё-таки живо — убираем, чтобы не было дубля."""
    try:
        await bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


# ---------- роутер ----------

router = Router()
router.message.filter(F.chat.type.in_({"group", "supergroup"}))


# Фильтры только по виду сообщения. Включено ли в чате — проверяет хендлер
# (фильтр синхронный, а настройки лежат в БД); если выключено — SkipHandler,
# и сообщение уходит дальше, в адблок, как будто этого модуля нет.

def _is_spawn(message: Message) -> bool:
    user = message.from_user
    if user is None or not user.is_bot or user.id not in SPAWN_BOTS:
        return False
    return bool(CLAIM_IN_TEXT_RE.search(message.text or message.caption or ""))


def _is_picture_spawn(message: Message) -> bool:
    user = message.from_user
    if user is None or not user.is_bot or user.id not in PICTURE_BOTS:
        return False
    if not message.photo:
        return False
    # Не спавн: подпись об успешной ловле или ответ на чью-то команду (гарем, профиль и т.п.)
    if CLAIM_SUCCESS_RE.search(message.caption or ""):
        return False
    return message.reply_to_message is None


def _is_picture_claimed(message: Message) -> bool:
    user = message.from_user
    if user is None or not user.is_bot or user.id not in PICTURE_BOTS:
        return False
    return bool(CLAIM_SUCCESS_RE.search(message.text or message.caption or ""))


# ----- команда для админов чата -----

async def _is_chat_admin(message: Message) -> bool:
    # Анонимный админ пишет от имени самого чата
    if message.sender_chat is not None and message.sender_chat.id == message.chat.id:
        return True
    if message.from_user is None:
        return False
    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        logger.warning("Spawns: не удалось проверить права %s", message.from_user.id, exc_info=True)
        return False
    return member.status in ADMIN_STATUSES


def _status_text(s: SpawnSettings) -> str:
    def mark(v: bool) -> str:
        return "включена ✅" if v else "выключена"

    lines = [
        "Уборка спавнов гаремников в этом чате:",
        f"• текстовые спавны (/claim): {mark(s.text)}",
        f"• спавны с картинкой (/claim <имя>): {mark(s.picture)}",
    ]
    if not ALLOWED:
        lines.append("\n⚠️ Сейчас уборка выключена на сервере для всех чатов")
    lines.append(
        "\nКоманды для админов: «моника чистка вкл/выкл», «моника чистка картинки вкл/выкл»"
    )
    return "\n".join(lines)


@router.message(F.from_user.is_bot.is_(False), F.text.func(lambda t: bool(t and CMD_RE.match(t))))
async def spawn_settings_cmd(message: Message, pool):
    m = CMD_RE.match(message.text)
    kind: SpawnKind = "picture" if m.group(1) else "text"
    action = (m.group(2) or "").lower()

    if not action:
        await message.reply(_status_text(await _settings(pool, message.chat.id)))
        return

    if not await _is_chat_admin(message):
        await message.reply("Это могут делать только админы чата")
        return

    value = action in ON_WORDS
    user_id = message.from_user.id if message.from_user else 0
    s = await save_setting(pool, message.chat.id, kind, value, user_id)
    _SETTINGS[message.chat.id] = s

    if not value:
        # Выключили — убираем висящее объявление этого вида прямо сейчас
        wave = _wave(message.chat.id, kind)
        async with wave.lock:
            if wave.announce_id is not None:
                _restart_timer(message.bot, message.chat.id, kind, 0, "уборку выключили")

    what = "спавнов с картинкой" if kind == "picture" else "текстовых спавнов"
    await message.reply(f"Уборка {what} {'включена' if value else 'выключена'}.\n\n" + _status_text(s))


# ----- текстовые спавны -----

@router.message(F.func(_is_spawn))
async def on_spawn(message: Message, pool):
    chat_id = message.chat.id
    bot = message.bot

    if not await _enabled(pool, chat_id, "text"):
        raise SkipHandler()

    if not await _log_and_delete_spawn(message, pool, "спавн гаремника (уборка спавнов)"):
        return

    # Одно объявление на волну: правим существующее или шлём новое
    wave = _wave(chat_id, "text")
    async with wave.lock:
        wave.count += 1
        text = ANNOUNCE_TEXT.format(n=wave.count)

        sent_ok = False
        if wave.announce_id is not None:
            try:
                await bot.edit_message_text(text, chat_id=chat_id, message_id=wave.announce_id)
                sent_ok = True
            except Exception as e:  # объявление удалили руками или оно слишком старое
                logger.info("Spawns[text]: не удалось отредактировать объявление, шлю новое: %r", e)
                await _drop_announce(bot, chat_id, wave.announce_id)

        if not sent_ok:
            try:
                # Обычное сообщение, НЕ reply: Моника не отвечает ботам
                sent = await bot.send_message(chat_id, text)
                wave.announce_id = sent.message_id
            except Exception as e:
                logger.warning("Spawns[text]: не удалось отправить объявление: %r", e)
                wave.announce_id = None
                return

        _restart_timer(bot, chat_id, "text", WAVE_TIMEOUT_SEC, "таймаут")


@router.message(
    F.from_user.is_bot.is_(False),
    F.text.func(lambda t: bool(t and BARE_CLAIM_RE.match(t))),
)
async def on_human_claim(message: Message):
    # Настройки тут не нужны: если объявления нет — делать нечего
    wave = _wave(message.chat.id, "text")
    async with wave.lock:
        if wave.announce_id is not None:
            # Всё, что было, подобрано. Если за время задержки придёт новый спавн,
            # он отменит удаление и объявление продолжит жить со счётчиком с нуля (1)
            wave.count = 0
            # Не сразу: гаремники должны успеть ответить на /claim
            _restart_timer(message.bot, message.chat.id, "text", CLAIM_GRACE_SEC, "/claim от человека")

    # Сам /claim не трогаем и не «съедаем»: пусть идёт дальше по остальным хендлерам
    raise SkipHandler()


# ----- спавны с картинкой -----

@router.message(F.func(_is_picture_spawn))
async def on_picture_spawn(message: Message, pool):
    chat_id = message.chat.id
    bot = message.bot

    if not await _enabled(pool, chat_id, "picture"):
        raise SkipHandler()

    # file_id из полученного Моникой апдейта годится для её собственных запросов.
    # Берём его ДО удаления оригинала.
    file_id = message.photo[-1].file_id

    if not await _log_and_delete_spawn(message, pool, "спавн гаремника с картинкой (уборка спавнов)"):
        return

    wave = _wave(chat_id, "picture")
    async with wave.lock:
        wave.count += 1

        sent_ok = False
        if wave.announce_id is not None:
            try:
                # Старый спавн у бота всё равно сгорает — подменяем картинку на актуальную
                await bot.edit_message_media(
                    InputMediaPhoto(media=file_id, caption=PICTURE_CAPTION),
                    chat_id=chat_id,
                    message_id=wave.announce_id,
                )
                sent_ok = True
            except Exception as e:
                logger.info("Spawns[picture]: не удалось подменить картинку, шлю новое: %r", e)
                await _drop_announce(bot, chat_id, wave.announce_id)

        if not sent_ok:
            try:
                sent = await bot.send_photo(chat_id, file_id, caption=PICTURE_CAPTION)
                wave.announce_id = sent.message_id
            except Exception as e:
                logger.warning("Spawns[picture]: не удалось отправить объявление: %r", e)
                wave.announce_id = None
                return

        _restart_timer(bot, chat_id, "picture", PICTURE_TIMEOUT_SEC, "таймаут")


@router.message(F.func(_is_picture_claimed))
async def on_picture_claimed(message: Message):
    wave = _wave(message.chat.id, "picture")
    async with wave.lock:
        if wave.announce_id is not None:
            # Кто-то угадал — убираем объявление сразу (через 0 с, тем же механизмом таймера)
            _restart_timer(message.bot, message.chat.id, "picture", 0, "вайфу забрали")

    # Сообщение бота об успешной ловле не трогаем: пусть дальше попадёт в лог адблока
    raise SkipHandler()
