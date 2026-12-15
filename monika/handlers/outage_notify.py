"""Напоминания об отключениях света в личку.

  моника напоминай свет         — включить (за 30 минут или за сколько было)
  моника напоминай свет за 15   — включить и предупреждать за 15 минут (5–180)
  моника не напоминай свет      — выключить
  моника комментируй свет / моника не комментируй свет — фраза Моники в карточке (по умолчанию выключена)
  моника присылай график / моника не присылай график — график на день (утром в 07:00) и его изменения
  моника показывай отключения / свет / всё — что показывать в графике: 🔴, 🟢 или весь день

Нужна сохранённая точная очередь («моника мой свет днепр 3.1») и понятный поставщик.
Раз в минуту фоновая задача смотрит графики подписчиков и шлёт карточку, если через N минут:
  • начинается отключение,  • дадут свет,  • начинается «возможное» отключение.
Ночью (23:00–07:00 по Киеву) — беззвучно (disable_notification).
Отправленное пишется в outage_notify_log, поэтому после перезапуска бота дублей нет.
Если человек заблокировал Монику — напоминания ему выключаются.
"""
from __future__ import annotations

import asyncio
import dataclasses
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
    get_digest_subscribers,
    get_notify_subscribers,
    get_pref,
    save_sent_schedule,
    set_cute,
    set_digest,
    set_view,
    set_notify,
    set_provider,
    unclaim_event,
)
from common.utils.outages import KYIV_TZ, QueueSchedule, RegionSchedule, get_region
from .outage import (
    CITIES_BY_NAME,
    SEGMENT_ICON,
    _detect_provider,
    _match_queues,
    _norm,
    _queue_line,
    _queue_line_view,
    _regions_for,
    _status_text,
    segments,
)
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


async def _load_regions(subs: list[OutagePref]) -> dict[str, RegionSchedule]:
    """Скачиваем каждый нужный регион один раз (там же 10-минутный кеш)."""
    sched_by_region: dict[str, RegionSchedule] = {}
    for pref in subs:
        city = CITIES_BY_NAME.get(pref.place)
        for rid in (_regions_for(city, pref.provider) if city else []):
            if rid not in sched_by_region:
                try:
                    sched_by_region[rid] = await get_region(rid)
                except Exception:
                    logger.warning("Outage notify: не удалось получить %s", rid)
    return sched_by_region


async def check_once(bot: Bot, pool, now: datetime | None = None) -> int:
    """Один проход по подписчикам напоминаний. Возвращает, сколько напоминаний отправлено."""
    now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    now_min = now.hour * 60 + now.minute
    subs = await get_notify_subscribers(pool)
    if not subs:
        return 0
    sched_by_region = await _load_regions(subs)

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


# ---------- график на день и его изменения ----------

DIGEST_HOUR = 7  # утренний график — не раньше 07:00 по Киеву (когда заканчивается «тихая ночь»)

DIGEST_PHRASES = [
    "Доброе утро! Вот что нас сегодня ждёт",
    "Планируем день заранее 🌸",
    "Сводка на сегодня — держи",
    "Утро начинается не с кофе, а с графика",
    "Чтобы ничего не застало врасплох",
    "Я уже всё посмотрела, вот",
]
CHANGE_PHRASES = [
    "Эй, у тебя поменялся график!",
    "Они опять всё переиграли..",
    "Срочные новости по твоей очереди",
    "Обновлённый план на сегодня",
    "Пересматриваем планы",
]


def render_schedule(
    pref: OutagePref, region_id: str, sched: RegionSchedule, q: QueueSchedule, now: datetime,
    *, changed_from: str | None = None,
) -> str:
    """«☀️ График на сегодня» или (если передано, что было) «📋 График изменился»."""
    if changed_from is None:
        lines = [f"☀️ <b>График на сегодня</b> · {now:%d.%m}"]
        phrases = DIGEST_PHRASES
    else:
        lines = ["📋 <b>График изменился</b>"]
        phrases = CHANGE_PHRASES
    if pref.cute:
        lines.append(f"🌸 <i>{random.choice(phrases)}</i>")
    lines += ["", f"▸ Очередь <b>{escape(pref.queue or '')}</b> · {escape(pref.place)}"]

    if changed_from is not None:
        lines.append(f"<s>Было: {escape(changed_from)}</s>")
        lines.append("Стало:")

    view = pref.view
    segs = segments(q, view)
    if segs:
        for kind, iv in segs:
            maybe = "возможно " if kind == "maybe" else ""
            lines.append(
                f"{SEGMENT_ICON[kind]} {maybe}{_hm(iv.start_min)} – {_hm(iv.end_min)} · {_duration(iv.end_min - iv.start_min)}"
            )
    else:
        lines.append("🔴 Сегодня света не будет" if view == "on" else "✅ Сегодня без отключений")

    total_off = sum(iv.end_min - iv.start_min for iv in q.off)
    total_on = sum(iv.end_min - iv.start_min for iv in q.on)
    if view in ("off", "both") and total_off:
        lines.append(f"Без света за день: <b>{_duration(total_off)}</b>")
    if view in ("on", "both") and total_on:
        lines.append(f"Со светом за день: <b>{_duration(total_on)}</b>")

    lines.append(f"Сейчас: {_status_text(q, now.hour * 60 + now.minute)}")
    lines.append(f"📋 {_provider_line(region_id, sched)}")
    return "\n".join(lines)


async def check_digest_once(bot: Bot, pool, now: datetime | None = None) -> int:
    """Утренний график и «график изменился». Возвращает, сколько сообщений отправлено.

    Для каждого подписчика помним, какой график (строку его очереди) и за какой день уже прислали:
      • за сегодня ещё не присылали и уже 07:00+ → «График на сегодня»;
      • присылали, но строка отличается → «График изменился» (было → стало).
    Пока источник не опубликовал новый день, is_today = False — просто ждём.
    """
    now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    subs = await get_digest_subscribers(pool)
    if not subs:
        return 0
    sched_by_region = await _load_regions(subs)

    sent = 0
    today = now.date()
    for pref in subs:
        target = _target_for(pref, sched_by_region)
        if target is None:
            continue
        sched = sched_by_region[target.region_id]
        q = sched.queues[target.queue_name]
        current = _queue_line(q)

        if pref.sent_date != today:
            if now.hour < DIGEST_HOUR:
                continue
            text = render_schedule(pref, target.region_id, sched, q, now)
        elif pref.sent_text != current:
            text = render_schedule(pref, target.region_id, sched, q, now, changed_from=pref.sent_text or "—")
        else:
            continue

        try:
            await bot.send_message(pref.user_id, text, parse_mode="HTML", disable_notification=_is_quiet(now))
        except TelegramForbiddenError:
            logger.info("Outage digest: %s заблокировал бота — выключаю график", pref.user_id)
            await set_digest(pool, pref.user_id, False)
            continue
        except Exception:
            logger.exception("Outage digest: не удалось отправить %s", pref.user_id)
            continue  # снимок не обновляем — попробуем на следующем круге
        await save_sent_schedule(pool, pref.user_id, today, current)
        sent += 1
    return sent


_task: asyncio.Task | None = None


async def _loop(bot: Bot, pool) -> None:
    rounds = 0
    while True:
        try:
            await check_once(bot, pool)
            await check_digest_once(bot, pool)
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


async def _ensure_provider(pool, pref: OutagePref | None) -> OutagePref | None:
    """Старые сохранения (до выбора поставщика) без provider: если по номеру очереди поставщик
    однозначен (15.1 в Днепре — только ДТЭК), определяем и дописываем, а не заставляем пересохранять."""
    if pref is None or pref.provider or not pref.queue:
        return pref
    city = CITIES_BY_NAME.get(pref.place)
    if city is None or len(city.regions) < 2:
        return pref
    detected = await _detect_provider(city, pref.queue)
    if detected is None:
        return pref
    await set_provider(pool, pref.user_id, detected)
    return dataclasses.replace(pref, provider=detected)


async def _can_dm(message: Message, text: str) -> bool:
    """Команда из группы: пробуем написать в личку (бот не может первым начать диалог)."""
    try:
        await message.bot.send_message(message.from_user.id, text, parse_mode="HTML")
        return True
    except Exception:
        return False


@router.message(F.text.func(lambda t: bool(t and NOTIFY_ON_RE.match(t))))
async def notify_on(message: Message, pool):
    user_id = message.from_user.id
    m = NOTIFY_ON_RE.match(message.text)
    lead = int(m.group(1)) if m.group(1) else None
    if lead is not None and not LEAD_RANGE[0] <= lead <= LEAD_RANGE[1]:
        await message.reply(f"Могу предупреждать за {LEAD_RANGE[0]}–{LEAD_RANGE[1]} минут")
        return

    pref = await _ensure_provider(pool, await get_pref(pool, user_id))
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

    if await _can_dm(message, text):
        await message.reply("Включила 🌸 Подробности — в личке")
    else:
        await set_notify(pool, user_id, False)
        await message.reply("Я не могу писать тебе в личку.. Напиши мне туда любое сообщение и повтори команду")


VIEW_RE = re.compile(r"^\s*моника\s+показывай\s+(отключения|свет|світло|всё|все)\s*$", re.IGNORECASE)
VIEW_BY_WORD = {"отключения": "off", "свет": "on", "світло": "on", "всё": "both", "все": "both"}
VIEW_TITLE = {
    "off": "только отключения 🔴",
    "on": "только когда свет есть 🟢",
    "both": "весь день: 🟢 свет есть, 🔴 нет",
}


@router.message(F.text.func(lambda t: bool(t and VIEW_RE.match(t))))
async def view_set(message: Message, pool):
    view = VIEW_BY_WORD[VIEW_RE.match(message.text).group(1).lower()]
    user_id = message.from_user.id
    if not await set_view(pool, user_id, view):
        await message.reply("Сначала скажи мне свою очередь: <code>моника мой свет днепр 3.1</code>", parse_mode="HTML")
        return

    text = f"Поняла, показываю {VIEW_TITLE[view]}"
    # Пример на сегодняшнем графике человека, чтобы сразу было видно, как это выглядит
    pref = await get_pref(pool, user_id)
    if pref and pref.queue:
        sched_by_region = await _load_regions([pref])
        target = _target_for(pref, sched_by_region)
        if target is not None:
            q = sched_by_region[target.region_id].queues[target.queue_name]
            text += f"\n\nСегодня, очередь {escape(target.queue_name)}:\n{_queue_line_view(q, view)}"
    text += "\n\n<i>Другие варианты: <code>моника показывай отключения</code> · <code>свет</code> · <code>всё</code></i>"
    await message.reply(text, parse_mode="HTML")


DIGEST_ON_RE = re.compile(r"^\s*моника\s+присылай\s+график\s*$", re.IGNORECASE)
DIGEST_OFF_RE = re.compile(r"^\s*моника\s+не\s+присылай\s+график\s*$", re.IGNORECASE)


@router.message(F.text.func(lambda t: bool(t and DIGEST_ON_RE.match(t))))
async def digest_on(message: Message, pool):
    user_id = message.from_user.id
    pref = await _ensure_provider(pool, await get_pref(pool, user_id))
    reason = _why_cannot_notify(pref)
    if reason:
        await message.reply(reason, parse_mode="HTML")
        return

    await set_digest(pool, user_id, True)
    intro = (
        f"📋 Буду присылать график очереди {escape(pref.queue)} · {escape(pref.place)}:\n"
        f"• каждое утро в {DIGEST_HOUR:02d}:00 (или позже, когда график опубликуют);\n"
        "• сразу, если график на сегодня поменяется.\n"
        "Ночью — беззвучно. Выключить: <code>моника не присылай график</code>"
    )

    # Сразу показываем сегодняшний — и запоминаем его, чтобы утром/при изменении не повторяться
    now = datetime.now(KYIV_TZ)
    sched_by_region = await _load_regions([pref])
    target = _target_for(pref, sched_by_region)
    if target is not None:
        sched = sched_by_region[target.region_id]
        q = sched.queues[target.queue_name]
        intro += "\n\n" + render_schedule(pref, target.region_id, sched, q, now)
        await save_sent_schedule(pool, user_id, now.date(), _queue_line(q))
    else:
        intro += "\n\nГрафика на сегодня пока нет — пришлю, как только появится"

    if message.chat.type == "private":
        await message.reply(intro, parse_mode="HTML")
        return
    if await _can_dm(message, intro):
        await message.reply("Включила 🌸 Подробности — в личке")
    else:
        await set_digest(pool, user_id, False)
        await message.reply("Я не могу писать тебе в личку.. Напиши мне туда любое сообщение и повтори команду")


@router.message(F.text.func(lambda t: bool(t and DIGEST_OFF_RE.match(t))))
async def digest_off(message: Message, pool):
    if await set_digest(pool, message.from_user.id, False):
        await message.reply("Больше не присылаю график. Включить снова: <code>моника присылай график</code>", parse_mode="HTML")
    else:
        await message.reply("Я и так ничего не присылала..")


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
