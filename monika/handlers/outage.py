"""Графики отключений света: «свет <город>» / «график <город>».

  свет днепр        — сводка по всем очередям города на сегодня
  свет днепр 3.1    — одна очередь + что сейчас и когда изменится
  график київ       — то же (можно по-украински)
  моника свет <...> — то же, но если город незнаком, Моника честно скажет
  моника мой свет днепр 3.1 / моника мой свет / моника забудь мой свет — сохранённая очередь
  свет              — по сохранённой очереди (если не сохранял — Моника молчит)
  /helplight        — памятка

Без «моника» на незнакомое слово Моника молчит — иначе отвечала бы на «свет выключили».
Данные — common/utils/outages.py (неофициальный проект outage-data).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from html import escape

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Message

from common.db.outage_prefs import delete_pref, get_pref, set_pref
from common.utils.outages import (
    KYIV_TZ,
    OutageFetchError,
    QueueSchedule,
    RegionSchedule,
    get_region,
)
from .outage_places import PLACES

logger = logging.getLogger(__name__)
router = Router()

MSG_LIMIT = 3800


# ---------- города ----------

@dataclass(frozen=True)
class City:
    name: str
    regions: tuple[str, ...]  # файлы outage-data; пусто — в источнике нет данных


def _norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    s = re.sub(r"['’ʼ`]", "", s)          # кам'янське = камянське
    s = s.replace("-", " ")                # ивано-франковск = ивано франковск
    s = re.sub(r"^(г\.|м\.|город|місто)\s*", "", s.strip())
    s = re.sub(r"[?!.,]+$", "", s).strip()
    s = re.sub(r"\s+(сегодня|сьогодні|на сегодня|на сьогодні)$", "", s)  # «свет днепр сегодня»
    return re.sub(r"\s+", " ", s)


CITIES: dict[str, City] = {}
for _name, _regions, _aliases in PLACES:
    _city = City(_name, _regions)
    for _alias in _aliases.split("|"):
        _key = _norm(_alias)
        if _key in CITIES and CITIES[_key] != _city:
            logger.warning("Outages: алиас «%s» есть и у %s, и у %s", _alias, CITIES[_key].name, _name)
        CITIES.setdefault(_key, _city)

TRIGGER_RE = re.compile(
    r"^\s*(моника\s+)?(свет|світло|график|графік)[?!.]*(?:\s+(.+?))?\s*$", re.IGNORECASE | re.DOTALL
)


# «днепр 3.1», «днепр 3,1», «днепр очередь 3.1», «днепр 3» (все подочереди 3.x)
QUEUE_TAIL_RE = re.compile(r"^(.+?)\s+(?:очередь|черга|группа|група)?\s*(\d{1,2}(?:[.,]\d{1,2})?)$")


@dataclass(frozen=True)
class Query:
    with_name: bool         # написали «моника свет …»
    raw: str | None         # что написали после «свет»
    city: City | None
    queue: str | None       # «3.1» или «3» (тогда — все 3.x)


def _resolve(raw: str | None) -> tuple[City | None, str | None]:
    """«днепр» → (Днепр, None); «днепр 3.1» → (Днепр, «3.1»); незнакомое → (None, None)."""
    if not raw:
        return None, None
    q = _norm(raw)
    city = CITIES.get(q)
    if city is not None:
        return city, None
    qm = QUEUE_TAIL_RE.match(q)
    if qm and qm.group(1) in CITIES:
        return CITIES[qm.group(1)], qm.group(2).replace(",", ".")
    return None, None


def _parse(text: str | None) -> Query | None:
    m = TRIGGER_RE.match(text or "")
    if not m:
        return None
    raw = (m.group(3) or "").strip() or None
    city, queue = _resolve(raw)
    return Query(bool(m.group(1)), raw, city, queue)


def _should_handle(text: str | None) -> bool:
    parsed = _parse(text)
    if parsed is None:
        return False
    # Голое «свет» — смотрим сохранённую очередь (если её нет — хендлер пропустит сообщение дальше).
    # С текстом без «моника» реагируем только на известный город — иначе молчим и не «съедаем» сообщение
    return parsed.raw is None or parsed.city is not None or parsed.with_name


CITIES_BY_NAME: dict[str, City] = {c.name: c for c in CITIES.values()}

SAVE_RE = re.compile(r"^\s*моника\s+мой\s+(?:свет|світло)(?:\s+(.+?))?\s*$", re.IGNORECASE | re.DOTALL)
FORGET_RE = re.compile(r"^\s*моника\s+забудь\s+мой\s+(?:свет|світло)\s*$", re.IGNORECASE)
HELP_RE = re.compile(r"^\s*/helplight(?:@\w+)?\s*$", re.IGNORECASE)


def _match_queues(queues: dict[str, QueueSchedule], wanted: str) -> list[str]:
    if wanted in queues:
        return [wanted]
    if "." not in wanted:  # «3» → 3.1, 3.2
        return [name for name in queues if name.split(".")[0] == wanted]
    return []


# ---------- вывод ----------

def _queue_line(q: QueueSchedule) -> str:
    parts = []
    if q.off:
        parts.append("🔴 " + ", ".join(i.fmt() for i in q.off))
    if q.maybe:
        parts.append("🟡 возможно " + ", ".join(i.fmt() for i in q.maybe))
    if not parts:
        parts.append("✅ без отключений")
    return " · ".join(parts)


def _hm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _now_minute(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _status_text(q: QueueSchedule, minute: int) -> str:
    """«✅ свет есть, отключат в 18:30» / «🔴 света нет, дадут в 11:30» и т.п."""
    cur, change_at, nxt = q.status_at(minute)
    if cur == "off":
        text = "🔴 света нет"
        if change_at is None:
            return text + " до конца дня"
        return text + (f", дадут в {_hm(change_at)}" if nxt == "on" else f" до {_hm(change_at)}, дальше возможно")
    if cur == "maybe":
        text = "🟡 возможно отключение"
        return text + (f" до {_hm(change_at)}" if change_at is not None else " до конца дня")
    if cur == "on":
        if change_at is None:
            return "✅ свет есть, до конца дня без отключений"
        if nxt == "off":
            return f"✅ свет есть, отключат в {_hm(change_at)}"
        return f"✅ свет есть, с {_hm(change_at)} возможно отключение"
    return "❔ по графику непонятно"


def _footer_lines(s: RegionSchedule) -> list[str]:
    lines = []
    if s.attention:
        lines.append(f"⚠️ {escape(s.attention)}")
    if s.updated:
        lines.append(f"<i>обновлено {escape(str(s.updated))}</i>")
    return lines


def _header(s: RegionSchedule, now: datetime, extra: str = "") -> list[str]:
    lines = [f"💡 <b>{escape(s.affiliation)}</b>{extra} — сегодня, {now:%d.%m}"]
    if s.stale:
        lines.append("<i>Не смогла обновить данные — показываю последние, что есть</i>")
    elif s.source_failed:
        lines.append("<i>Источник не смог обновить этот регион — график может быть устаревшим, сверься с сайтом поставщика</i>")
    return lines


NO_SCHEDULE = "На сегодня графика нет — либо отключений не планируют, либо его ещё не опубликовали"


def render_region(s: RegionSchedule, now: datetime | None = None) -> str:
    now = now or datetime.now(KYIV_TZ)
    minute = _now_minute(now)
    lines = _header(s, now)

    if not s.is_today or not s.queues:
        lines.append(NO_SCHEDULE)
    else:
        # Очереди с одинаковым графиком — в одну строку (у Киева их около 60)
        groups: dict[tuple, list[str]] = {}
        for name, q in s.queues.items():
            groups.setdefault((q.off, q.maybe), []).append(name)
        for names in groups.values():
            q = s.queues[names[0]]
            off_now = " · <b>сейчас нет света</b>" if q.status_at(minute)[0] == "off" else ""
            lines.append(f"<code>{escape(', '.join(names))}</code> {_queue_line(q)}{off_now}")
        if any(q.unknown_slots for q in s.queues.values()):
            lines.append("<i>Часть графика не получилось разобрать — сверьтесь с сайтом поставщика</i>")

    return "\n".join(lines + _footer_lines(s))


def render_queue(s: RegionSchedule, wanted: str, now: datetime | None = None) -> str:
    """Одна очередь (или все её подочереди) — с тем, что происходит прямо сейчас."""
    now = now or datetime.now(KYIV_TZ)
    minute = _now_minute(now)

    if not s.is_today or not s.queues:
        return "\n".join(_header(s, now) + [NO_SCHEDULE] + _footer_lines(s))

    names = _match_queues(s.queues, wanted)
    if not names:
        known = ", ".join(s.queues)
        return "\n".join(
            _header(s, now) + [f"Очереди {escape(wanted)} тут нет. Есть: <code>{escape(known)}</code>"]
        )

    lines = _header(s, now)
    lines.append(f"Сейчас {now:%H:%M}")
    for name in names:
        q = s.queues[name]
        lines.append(f"\n<b>Очередь {escape(name)}</b>: {_status_text(q, minute)}")
        lines.append(_queue_line(q))
    if any(s.queues[n].unknown_slots for n in names):
        lines.append("<i>Часть графика не получилось разобрать — сверьтесь с сайтом поставщика</i>")
    return "\n".join(lines + _footer_lines(s))


async def _send_long(message: Message, text: str) -> None:
    chunk = ""
    for line in text.split("\n"):
        if chunk and len(chunk) + len(line) + 1 > MSG_LIMIT:
            await message.reply(chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await message.reply(chunk, parse_mode="HTML", disable_web_page_preview=True)


UNKNOWN_PLACE_HINT = (
    "Его просто нет в моём списке. Попробуй ближайший областной центр или область: "
    "<code>свет днепр</code>, <code>свет львівщина</code>, <code>свет киевская область</code>"
)

HELP_TEXT = (
    "💡 <b>Графики отключений света</b>\n\n"
    "<b>Посмотреть</b>\n"
    "<code>свет днепр</code> — все очереди города на сегодня\n"
    "<code>свет днепр 3.1</code> — одна очередь: есть ли свет сейчас и когда изменится\n"
    "<code>свет днепр 3</code> — все подочереди 3.x\n"
    "Можно по-украински (<code>світло дніпро</code>, <code>графік київ</code>), "
    "по области (<code>свет львівщина</code>) и по крупным городам (<code>свет кривой рог</code>)\n\n"
    "<b>Запомнить свою очередь</b> — лучше в личке со мной\n"
    "<code>моника мой свет днепр 3.1</code> — запомнить\n"
    "<code>свет</code> — дальше хватит одного слова\n"
    "<code>моника мой свет</code> — что я запомнила\n"
    "<code>моника забудь мой свет</code> — забыть\n\n"
    "<i>Свою очередь можно узнать на сайте или в боте вашего поставщика (ДТЭК, облэнерго). "
    "Данные неофициальные, время киевское.\n"
    "Если я не реагирую на какой-то город — значит, его просто нет в моём списке. "
    "Попробуй ближайший областной центр или область</i>"
)


# ---------- хендлеры ----------

@router.message(F.text.func(lambda t: bool(t and HELP_RE.match(t))))
async def outage_help(message: Message):
    await message.reply(HELP_TEXT, parse_mode="HTML")


@router.message(F.text.func(lambda t: bool(t and FORGET_RE.match(t))))
async def outage_forget(message: Message, pool):
    if await delete_pref(pool, message.from_user.id):
        await message.reply("Забыла 🌸 Если что — <code>моника мой свет &lt;город&gt; &lt;очередь&gt;</code>", parse_mode="HTML")
    else:
        await message.reply("А я ничего и не запоминала..")


@router.message(F.text.func(lambda t: bool(t and SAVE_RE.match(t))))
async def outage_save(message: Message, pool):
    raw = (SAVE_RE.match(message.text).group(1) or "").strip()
    user_id = message.from_user.id

    if not raw:  # «моника мой свет» — показать, что сохранено
        pref = await get_pref(pool, user_id)
        if pref is None:
            await message.reply(
                "Я пока ничего не запомнила. Напиши мне в личку: <code>моника мой свет днепр 3.1</code>",
                parse_mode="HTML",
            )
        else:
            place, queue = pref
            what = f"{escape(place)}, очередь {escape(queue)}" if queue else escape(place)
            await message.reply(f"Я помню: <b>{what}</b>. Посмотреть — просто <code>свет</code>", parse_mode="HTML")
        return

    city, queue = _resolve(raw)
    if city is None:
        await message.reply(f"Я не знаю место «{escape(raw)}».. " + UNKNOWN_PLACE_HINT, parse_mode="HTML")
        return
    await set_pref(pool, user_id, city.name, queue)

    if message.chat.type == "private":
        what = f"{escape(city.name)}, очередь {escape(queue)}" if queue else escape(city.name)
        tail = "" if queue else "\nОчередь не указана — буду показывать все. Лучше добавь свою: <code>моника мой свет днепр 3.1</code>"
        await message.reply(f"Запомнила: <b>{what}</b> 🌸\nТеперь хватит просто <code>свет</code>{tail}", parse_mode="HTML")
        return

    # В группе: не светим город и очередь человека — коротко отвечаем и убираем его команду
    name = escape(message.from_user.first_name or "")
    await message.answer(
        f"{name}, запомнила 🌸 Теперь хватит просто <code>свет</code>\n"
        "<i>В следующий раз лучше в личке — так никто не увидит твой район</i>",
        parse_mode="HTML",
    )
    try:
        await message.delete()
    except Exception:
        logger.info("Outages: не удалось удалить команду сохранения в чате %s", message.chat.id)


@router.message(F.text.func(_should_handle))
async def outage_schedule(message: Message, pool):
    parsed = _parse(message.text)
    query, city, queue = parsed.raw, parsed.city, parsed.queue

    if query is None:  # голое «свет» / «моника свет» — по сохранённой очереди
        pref = await get_pref(pool, message.from_user.id)
        if pref is not None:
            city = CITIES_BY_NAME.get(pref[0])
            queue = pref[1]
            if city is None:  # место переименовали или убрали из словаря
                await message.reply(
                    f"Я помню «{escape(pref[0])}», но больше не знаю такого места.. "
                    "Сохрани заново: <code>моника мой свет &lt;город&gt; &lt;очередь&gt;</code>",
                    parse_mode="HTML",
                )
                return
        if city is None:
            if not parsed.with_name:
                raise SkipHandler()  # обычное «свет» в разговоре — не наше дело
            await message.reply(
                "Напиши город: <code>свет днепр</code>\n"
                "Или запомни свою очередь, и дальше хватит одного слова: <code>моника мой свет днепр 3.1</code>\n"
                "Подробнее — /helplight",
                parse_mode="HTML",
            )
            return

    if city is None:
        await message.reply(f"Я не знаю место «{escape(query)}».. " + UNKNOWN_PLACE_HINT, parse_mode="HTML")
        return

    if queue:
        blocks: list[str] = [f"📍 <b>{escape(city.name)}</b>, очередь {escape(queue)}"]
    else:
        # Файл региона общий на всю область — подсказываем, что ищем свою очередь в графике области
        blocks = [f"📍 <b>{escape(city.name)}</b> — график по очередям, найди свою"]
    for region_id in city.regions:
        try:
            sched = await get_region(region_id)
            blocks.append(render_queue(sched, queue) if queue else render_region(sched))
        except OutageFetchError:
            blocks.append(f"💡 <b>{escape(city.name)}</b> ({region_id})\nНе смогла достать график.. попробуй чуть позже")
        except Exception:
            logger.exception("Outages: ошибка при показе %s", region_id)
            blocks.append(f"💡 <b>{escape(city.name)}</b> ({region_id})\nЧто-то пошло не так при разборе графика")

    footer = "<i>Данные неофициальные (outage-data), точный график — у вашего поставщика. Время киевское</i>"
    if not queue:
        example = escape(_norm(query or city.name))
        footer = f"Своя очередь подробно: <code>свет {example} 3.1</code>\n" + footer
    if len(city.regions) > 1:
        footer = "<i>В городе несколько поставщиков — смотри свой (написан в квитанции)</i>\n" + footer

    await _send_long(message, "\n\n".join(blocks) + "\n\n" + footer)
