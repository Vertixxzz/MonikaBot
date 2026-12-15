"""Напоминания об отключениях света в личку.

  моника напоминай свет         — включить (за 30 минут или за сколько было)
  моника напоминай свет за 15   — включить и предупреждать за 15 минут (5–180)
  моника не напоминай свет      — выключить
  моника комментируй свет / моника не комментируй свет — фраза Моники в карточке (по умолчанию выключена)

Нужна сохранённая точная очередь («моника мой свет днепр 3.1») и понятный поставщик.
Раз в минуту фоновая задача смотрит графики подписчиков и шлёт карточку, если через N минут:
  • начинается отключение,  • дадут свет,  • начинается «возможное» отключение.
Ночью (23:00–07:00 по Киеву) — беззвучно (disable_notification).
Отправленное пишется в outage_notify_log, поэтому после перезапуска бота дублей нет.
Если человек заблокировал Монику — напоминания ему выключаются.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Literal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Message

from common.db.outage_prefs import (
    OutagePref,
    claim_event,
    cleanup_notify_log,
    get_notify_subscribers,
    get_pref,
    set_cute,
    set_notify,
    unclaim_event,
)
from common.utils.outages import KYIV_TZ, QueueSchedule, RegionSchedule, get_region
from .outage import CITIES_BY_NAME, _match_queues, _norm, _regions_for
from .outage_places import PROVIDER_LABELS, REGION_PROVIDER

logger = logging.getLogger(__name__)
router = Router()

CHECK_EVERY_SEC = 60
DEFAULT_LEAD_MIN = 30
LEAD_RANGE = (5, 180)
QUIET_HOURS = (23, 7)  # с 23:00 до 07:00 по Киеву — беззвучно

EventKind = Literal["off", "on", "maybe"]


# ---------- события из графика ----------

@dataclass(frozen=True)
class Event:
    kind: EventKind
    minute: int               # когда случится (минуты от полуночи)
    end: int | None = None    # для off/maybe — когда закончится (1440 = до конца дня)
    next_off: int | None = None  # для on — когда следующее отключение (None — сегодня больше нет)


def find_events(q: QueueSchedule) -> list[Event]:
    """Переходы в графике дня. Полночь (0) пропускаем: предупредить заранее нельзя —
    в источнике только сегодняшний день, вчера мы бы этого не знали."""
    h = q.halves
    events: list[Event] = []

    def block_end(i: int, state: str) -> int:
        j = i
        while j < len(h) and h[j] == state:
            j += 1
        return j * 30

    def next_off_after(i: int) -> int | None:
        for j in range(i, len(h)):
            if h[j] == "off":
                return j * 30
        return None

    for i in range(1, len(h)):
        prev, cur = h[i - 1], h[i]
        if cur == "off" and prev != "off":
            events.append(Event("off", i * 30, end=block_end(i, "off")))
        elif prev == "off" and cur == "on":
            events.append(Event("on", i * 30, next_off=next_off_after(i)))
        elif cur == "maybe" and prev == "on":
            events.append(Event("maybe", i * 30, end=block_end(i, "maybe")))
    return events


# ---------- текст ----------

PHRASES: dict[EventKind, list[str]] = {
    "off": [
        "Самое время поставить телефон на зарядку",
        "Чайник! Успей вскипятить чайник",
        "Павербанки к бою",
        "Сохрани всё, что не сохранено. Я серьёзно",
        "Зажигаем свечи.. то есть фонарики",
        "Если что-то готовишь — поторопись",
        "Заряди ноутбук, наушники и себя заодно",
        "Скачай серию на вечер, пока есть интернет",
        "Я бы на твоём месте уже искала фонарик",
        "Не забудь про роутер, если он у тебя на бесперебойнике",
        "Тёмное время — время для настолок",
        "Последний шанс доиграть катку",
    ],
    "on": [
        "Ура! Скоро снова будет светло",
        "Держись, осталось совсем чуть-чуть",
        "Готовь зарядки — свет уже в пути",
        "Ещё немного, и можно включать чайник",
        "Скоро вернёмся к нормальной жизни 🌸",
        "Свет возвращается — и я вместе с ним",
        "Можно доставать ноутбук из спячки",
        "Почти дождались!",
        "Холодильник скоро скажет спасибо",
        "Свет близко. Я чувствую",
    ],
    "maybe": [
        "Может, пронесёт.. но лучше подготовиться",
        "Не точно, но я бы зарядила телефон",
        "Отключение под вопросом — перестрахуйся",
        "Возможно всё обойдётся. Возможно",
        "На всякий случай — павербанк поближе",
        "Шансы пятьдесят на пятьдесят. Заряжайся",
    ],
}

TITLES: dict[EventKind, tuple[str, str]] = {
    "off": ("⚡", "Отключение через {in}"),
    "on": ("💡", "Свет дадут через {in}"),
    "maybe": ("🟡", "Возможное отключение через {in}"),
}


def _hm(minute: int) -> str:
    return "24:00" if minute >= 1440 else f"{minute // 60:02d}:{minute % 60:02d}"


def _duration(minutes: int) -> str:
    h, m = divmod(max(0, minutes), 60)
    if h and m:
        return f"{h} ч {m} мин"
    return f"{h} ч" if h else f"{m} мин"


def _provider_line(region_id: str, sched: RegionSchedule) -> str:
    label = PROVIDER_LABELS.get(REGION_PROVIDER.get(region_id, ""), "") or sched.affiliation
    return f"{escape(label)} · по графику"


def render_card(ev: Event, minutes_left: int, pref: OutagePref, region_id: str, sched: RegionSchedule) -> str:
    icon, title = TITLES[ev.kind]
    lines = [f"{icon} <b>{title.format(**{'in': _duration(minutes_left)})}</b>"]
    if pref.cute:  # милые фразы — только для тех, кто их включил
        lines.append(f"🌸 <i>{random.choice(PHRASES[ev.kind])}</i>")
    lines += ["", f"▸ Очередь <b>{escape(pref.queue or '')}</b> · {escape(pref.place)}"]
    if ev.kind in ("off", "maybe"):
        end = ev.end if ev.end is not None else 1440
        till = "до конца дня" if end >= 1440 else _duration(end - ev.minute)
        lines.append(f"🕓 <b>{_hm(ev.minute)} – {_hm(end)}</b> · {till}")
    else:
        nxt = f"следующее отключение в {_hm(ev.next_off)}" if ev.next_off is not None else "сегодня больше без отключений"
        lines.append(f"🕓 Свет с <b>{_hm(ev.minute)}</b> · {nxt}")
    lines.append(f"📋 {_provider_line(region_id, sched)}")
    return "\n".join(lines)


def _is_quiet(now: datetime) -> bool:
    start, end = QUIET_HOURS
    return now.hour >= start or now.hour < end


# ---------- проверка подписчиков ----------

@dataclass
class _Target:
    region_id: str
    queue_name: str


def _target_for(pref: OutagePref, sched_by_region: dict[str, RegionSchedule]) -> _Target | None:
    city = CITIES_BY_NAME.get(pref.place)
    if city is None or not pref.queue:
        return None
    regions = _regions_for(city, pref.provider)
    if len(regions) != 1:
        return None  # поставщик не понятен — не шлём, чтобы не было двух противоречащих сообщений
    sched = sched_by_region.get(regions[0])
    if sched is None or not sched.is_today:
        return None
    names = _match_queues(sched.queues, pref.queue)
    if len(names) != 1:
        return None
    return _Target(regions[0], names[0])


async def check_once(bot: Bot, pool, now: datetime | None = None) -> int:
    """Один проход по подписчикам. Возвращает, сколько напоминаний отправлено."""
    now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    now_min = now.hour * 60 + now.minute
    subs = await get_notify_subscribers(pool)
    if not subs:
        return 0

    # Скачиваем каждый нужный регион один раз (там же 10-минутный кеш)
    sched_by_region: dict[str, RegionSchedule] = {}
    for pref in subs:
        city = CITIES_BY_NAME.get(pref.place)
        for rid in (_regions_for(city, pref.provider) if city else []):
            if rid not in sched_by_region:
                try:
                    sched_by_region[rid] = await get_region(rid)
                except Exception:
                    logger.warning("Outage notify: не удалось получить %s", rid)

    sent = 0
    for pref in subs:
        target = _target_for(pref, sched_by_region)
        if target is None:
            continue
        sched = sched_by_region[target.region_id]
        q = sched.queues[target.queue_name]
        for ev in find_events(q):
            left = ev.minute - now_min
            if not 0 < left <= pref.lead_min:
                continue
            key = f"{now:%Y-%m-%d}:{target.region_id}:{target.queue_name}:{ev.kind}:{ev.minute}"
            if not await claim_event(pool, pref.user_id, key):
                continue  # уже отправляли
            text = render_card(ev, left, pref, target.region_id, sched)
            try:
                await bot.send_message(
                    pref.user_id, text, parse_mode="HTML", disable_notification=_is_quiet(now),
                )
                sent += 1
            except TelegramForbiddenError:
                logger.info("Outage notify: %s заблокировал бота — выключаю напоминания", pref.user_id)
                await set_notify(pool, pref.user_id, False)
                break
            except Exception:
                logger.exception("Outage notify: не удалось отправить %s", pref.user_id)
                await unclaim_event(pool, pref.user_id, key)  # попробуем на следующем круге
    return sent


_task: asyncio.Task | None = None


async def _loop(bot: Bot, pool) -> None:
    rounds = 0
    while True:
        try:
            await check_once(bot, pool)
            rounds += 1
            if rounds % 360 == 0:  # раз в ~6 часов чистим журнал
                await cleanup_notify_log(pool)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Outage notify: ошибка в проходе")
        await asyncio.sleep(CHECK_EVERY_SEC)


def start_outage_notifier(bot: Bot, pool) -> None:
    """Запускается один раз при старте (main.py). Повторный вызов ничего не делает."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(bot, pool), name="outage_notifier")
        logger.info("Outage notify: фоновая проверка запущена (каждые %s с)", CHECK_EVERY_SEC)


# ---------- команды ----------

NOTIFY_ON_RE = re.compile(
    r"^\s*моника\s+напоминай\s+(?:свет|світло)(?:\s+за\s+(\d{1,3})\s*(?:мин\w*|хв\w*|m)?)?\s*$", re.IGNORECASE
)
NOTIFY_OFF_RE = re.compile(r"^\s*моника\s+не\s+напоминай\s+(?:свет|світло)\s*$", re.IGNORECASE)


def _why_cannot_notify(pref: OutagePref | None) -> str | None:
    if pref is None:
        return "Сначала скажи мне свою очередь: <code>моника мой свет днепр 3.1</code>"
    if not pref.queue or "." not in pref.queue:
        return (
            "Для напоминаний нужна точная очередь (например 3.1), а у тебя сохранено "
            f"«{escape(pref.place)}{', ' + escape(pref.queue) if pref.queue else ''}». "
            "Сохрани так: <code>моника мой свет днепр 3.1</code>"
        )
    city = CITIES_BY_NAME.get(pref.place)
    if city is None:
        return "Я больше не знаю твоё место.. сохрани заново: <code>моника мой свет &lt;город&gt; &lt;очередь&gt;</code>"
    if len(_regions_for(city, pref.provider)) > 1:
        return (
            "В твоём городе два поставщика, и я не знаю, какой твой. Уточни (написано в квитанции): "
            f"<code>моника мой свет {escape(_norm(pref.place))} {escape(pref.queue)} дтэк</code> или <code>… цэк</code>"
        )
    return None


@router.message(F.text.func(lambda t: bool(t and NOTIFY_ON_RE.match(t))))
async def notify_on(message: Message, pool):
    user_id = message.from_user.id
    m = NOTIFY_ON_RE.match(message.text)
    lead = int(m.group(1)) if m.group(1) else None
    if lead is not None and not LEAD_RANGE[0] <= lead <= LEAD_RANGE[1]:
        await message.reply(f"Могу предупреждать за {LEAD_RANGE[0]}–{LEAD_RANGE[1]} минут")
        return

    pref = await get_pref(pool, user_id)
    reason = _why_cannot_notify(pref)
    if reason:
        await message.reply(reason, parse_mode="HTML")
        return

    lead_final = lead or pref.lead_min or DEFAULT_LEAD_MIN
    await set_notify(pool, user_id, True, lead_final)
    text = (
        f"🔔 Буду напоминать за <b>{lead_final} мин</b> до отключения и до того, как дадут свет "
        f"(очередь {escape(pref.queue)} · {escape(pref.place)}).\n"
        "Ночью, с 23:00 до 07:00, — беззвучно.\n"
        "Поменять время: <code>моника напоминай свет за 15</code> · выключить: <code>моника не напоминай свет</code>"
    )
    if not pref.cute:
        text += "\nХочешь, чтобы я добавляла пару слов от себя? <code>моника комментируй свет</code>"

    if message.chat.type == "private":
        await message.reply(text, parse_mode="HTML")
        return

    # Из группы: проверяем, что можем писать в личку (бот не может первым начать диалог)
    try:
        await message.bot.send_message(user_id, text, parse_mode="HTML")
        await message.reply("Включила 🌸 Подробности — в личке")
    except Exception:
        await set_notify(pool, user_id, False)
        await message.reply("Я не могу писать тебе в личку.. Напиши мне туда любое сообщение и повтори команду")


# «моника комментируй свет» / «моника не комментируй свет» — в пару к «(не) напоминай свет»
CUTE_RE = re.compile(r"^\s*моника\s+(не\s+)?комментируй\s+(?:свет|світло)\s*$", re.IGNORECASE)


@router.message(F.text.func(lambda t: bool(t and CUTE_RE.match(t))))
async def cute_toggle(message: Message, pool):
    on = CUTE_RE.match(message.text).group(1) is None
    if not await set_cute(pool, message.from_user.id, on):
        await message.reply("Сначала скажи мне свою очередь: <code>моника мой свет днепр 3.1</code>", parse_mode="HTML")
        return
    if on:
        await message.reply("🌸 Хорошо! Буду добавлять пару слов от себя. Выключить: <code>моника не комментируй свет</code>", parse_mode="HTML")
    else:
        await message.reply("Поняла, только по делу. Включить снова: <code>моника комментируй свет</code>", parse_mode="HTML")


@router.message(F.text.func(lambda t: bool(t and NOTIFY_OFF_RE.match(t))))
async def notify_off(message: Message, pool):
    if await set_notify(pool, message.from_user.id, False):
        await message.reply("🔕 Больше не напоминаю. Включить снова: <code>моника напоминай свет</code>", parse_mode="HTML")
    else:
        await message.reply("Я и так ничего не напоминала..")
