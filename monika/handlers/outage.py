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
from .outage_places import PLACES, PROVIDER_ALIASES, PROVIDER_LABELS, REGION_PROVIDER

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
    provider: str | None = None  # «dtek» / «cek», если указали явно


def _resolve(raw: str | None) -> tuple[City | None, str | None, str | None]:
    """«днепр» → (Днепр, None, None); «днепр 3.1 цэк» → (Днепр, «3.1», «cek»); незнакомое → (None, None, None).

    Поставщик — отдельное слово в любом месте фразы: «днепр цэк 3.1» тоже работает.
    """
    if not raw:
        return None, None, None
    words, provider = [], None
    for w in _norm(raw).split():
        if w in PROVIDER_ALIASES and provider is None:
            provider = PROVIDER_ALIASES[w]
        else:
            words.append(w)
    q = " ".join(words)
    city = CITIES.get(q)
    if city is not None:
        return city, None, provider
    qm = QUEUE_TAIL_RE.match(q)
    if qm and qm.group(1) in CITIES:
        return CITIES[qm.group(1)], qm.group(2).replace(",", "."), provider
    return None, None, None


def _parse(text: str | None) -> Query | None:
    m = TRIGGER_RE.match(text or "")
    if not m:
        return None
    raw = (m.group(3) or "").strip() or None
    city, queue, provider = _resolve(raw)
    return Query(bool(m.group(1)), raw, city, queue, provider)


def _provider_label(provider: str | None) -> str:
    return PROVIDER_LABELS.get(provider or "", "")


def _regions_for(city: City, provider: str | None) -> list[str]:
    """Файлы регионов места с учётом выбранного поставщика (пусто — у места нет такого поставщика)."""
    if provider is None:
        return list(city.regions)
    return [r for r in city.regions if REGION_PROVIDER.get(r) == provider]


async def _detect_provider(city: City, queue: str) -> str | None:
    """Если номер очереди есть только у одного поставщика места — это он (15.1 в Днепре — только ДТЭК)."""
    if len(city.regions) < 2:
        return None
    having = []
    for region_id in city.regions:
        try:
            sched = await get_region(region_id)
        except Exception:
            return None  # не можем проверить всех — не угадываем
        if _match_queues(sched.queues, queue):
            having.append(region_id)
    if len(having) == 1:
        return REGION_PROVIDER.get(having[0])
    return None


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


SEGMENT_ICON = {"on": "🟢", "off": "🔴", "maybe": "🟡"}
VIEW_KINDS = {"off": ("off", "maybe"), "on": ("on",), "both": ("on", "off", "maybe")}


def segments(q: QueueSchedule, view: str = "off") -> list[tuple[str, "Interval"]]:
    """Отрезки дня для режима показа, по порядку: [("on", 00:00–06:00), ("off", 06:00–08:30), …]."""
    kinds = VIEW_KINDS.get(view, VIEW_KINDS["off"])
    segs = [("off", iv) for iv in q.off] + [("maybe", iv) for iv in q.maybe] + [("on", iv) for iv in q.on]
    return sorted((s for s in segs if s[0] in kinds), key=lambda s: s[1].start_min)


def _queue_line_view(q: QueueSchedule, view: str = "off") -> str:
    """Строка очереди в выбранном режиме. «off» — как раньше (🔴 …, 🟡 возможно …)."""
    if view not in ("on", "both"):
        return _queue_line(q)
    segs = segments(q, view)
    if not segs:
        return "🔴 сегодня света не будет" if view == "on" else "❔ по графику непонятно"
    if view == "on" and len(segs) == 1 and segs[0][1].start_min == 0 and segs[0][1].end_min >= 1440:
        return "🟢 свет весь день"
    return ", ".join(f"{SEGMENT_ICON[kind]} {iv.fmt()}" for kind, iv in segs)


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


# ---------- карточка очереди (общая для «свет» и графика на день) ----------

def hm(minute: int) -> str:
    return "24:00" if minute >= 1440 else f"{minute // 60:02d}:{minute % 60:02d}"


def duration(minutes: int) -> str:
    h, m = divmod(max(0, minutes), 60)
    if h and m:
        return f"{h} ч {m} мин"
    return f"{h} ч" if h else f"{m} мин"


def provider_label(region_id: str, sched: RegionSchedule) -> str:
    """«ДТЭК» / «ЦЭК», а для облэнерго — как их называет источник («Львівська область»)."""
    return PROVIDER_LABELS.get(REGION_PROVIDER.get(region_id, ""), "") or sched.affiliation


def schedule_lines(q: QueueSchedule, view: str = "off") -> list[str]:
    """Отрезки дня столбиком с длительностью + итоги — по режиму показа."""
    lines: list[str] = []
    segs = segments(q, view)
    if segs:
        for kind, iv in segs:
            maybe = "возможно " if kind == "maybe" else ""
            lines.append(
                f"{SEGMENT_ICON[kind]} {maybe}{hm(iv.start_min)} – {hm(iv.end_min)} · {duration(iv.end_min - iv.start_min)}"
            )
    else:
        lines.append("🔴 Сегодня света не будет" if view == "on" else "✅ Сегодня без отключений")

    total_off = sum(iv.end_min - iv.start_min for iv in q.off)
    total_on = sum(iv.end_min - iv.start_min for iv in q.on)
    if view in ("off", "both") and total_off:
        lines.append(f"Без света за день: <b>{duration(total_off)}</b>")
    if view in ("on", "both") and total_on:
        lines.append(f"Со светом за день: <b>{duration(total_on)}</b>")
    return lines


def _short_updated(updated: str | None, now: datetime) -> str | None:
    """«15.12.2026 13:47» → «13:47», если это сегодня."""
    if not updated:
        return None
    today = f"{now:%d.%m.%Y}"
    return updated[len(today):].strip() if updated.startswith(today) else updated


def render_queue(
    s: RegionSchedule, wanted: str, now: datetime | None = None, view: str = "off",
    place: str | None = None, region_id: str | None = None,
) -> str:
    """Карточка одной очереди (или всех её подочередей) — в том же стиле, что и график на день."""
    now = now or datetime.now(KYIV_TZ)
    minute = _now_minute(now)
    label = provider_label(region_id, s) if region_id else s.affiliation
    where = " · ".join(escape(x) for x in (place, label) if x)

    notes: list[str] = []
    if s.stale:
        notes.append("<i>Не смогла обновить данные — показываю последние, что есть</i>")
    elif s.source_failed:
        notes.append("<i>Источник не смог обновить этот регион — график может быть устаревшим</i>")

    if not s.is_today or not s.queues:
        return "\n".join([f"💡 <b>Очередь {escape(wanted)}</b> · {where}"] + notes + [NO_SCHEDULE])

    names = _match_queues(s.queues, wanted)
    if not names:
        known = ", ".join(s.queues)
        return "\n".join(
            [f"💡 <b>{where}</b>", f"Очереди {escape(wanted)} тут нет. Есть: <code>{escape(known)}</code>"]
        )

    cards: list[str] = []
    for name in names:
        q = s.queues[name]
        card = [
            f"💡 <b>Очередь {escape(name)}</b> · {where}",
            f"Сейчас {now:%H:%M} · {_status_text(q, minute)}",
            "",
            *schedule_lines(q, view),
        ]
        if q.unknown_slots:
            card.append("<i>Часть графика не получилось разобрать — сверься с сайтом поставщика</i>")
        cards.append("\n".join(card))

    tail: list[str] = []
    if s.attention:
        tail.append(f"⚠️ <i>{escape(s.attention)}</i>")
    upd = _short_updated(s.updated, now)
    if upd:
        tail.append(f"<i>обновлено {escape(upd)}</i>")

    parts = ["\n".join(notes)] if notes else []
    parts += cards
    if tail:
        parts.append("\n".join(tail))
    return "\n\n".join(parts)


async def _send_long(message: Message, text: str) -> None:
    chunk = ""
    for line in text.split("\n"):
        if chunk and len(chunk) + len(line) + 1 > MSG_LIMIT:
            await message.reply(chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await message.reply(chunk, parse_mode="HTML", disable_web_page_preview=True)


def _pref_text(place: str, queue: str | None, provider: str | None) -> str:
    text = escape(place)
    if queue:
        text += f", очередь {escape(queue)}"
    city = CITIES_BY_NAME.get(place)
    if provider and city and len(city.regions) > 1:  # поставщика пишем, только где есть выбор
        text += f" ({_provider_label(provider)})"
    return text


def _no_provider_text(city: City, provider: str | None) -> str:
    have = sorted({_provider_label(REGION_PROVIDER.get(r)) for r in city.regions if REGION_PROVIDER.get(r)})
    if len(city.regions) > 1 and have:
        return (
            f"В {escape(city.name)} нет поставщика {_provider_label(provider)} в моих данных. "
            f"Есть: {escape(', '.join(have))}"
        )
    return (
        f"Для «{escape(city.name)}» у меня один график на всё место — поставщика указывать не нужно: "
        f"<code>свет {escape(_norm(city.name))}</code>"
    )


UNKNOWN_PLACE_HINT = (
    "Его просто нет в моём списке. Попробуй ближайший областной центр или область: "
    "<code>свет днепр</code>, <code>свет львівщина</code>, <code>свет киевская область</code>"
)

HELP_TEXT = (
    "💡 <b>Графики отключений света</b>\n"
    "Показываю графики отключений по Украине и могу сама о них напоминать.\n\n"

    "🧭 <b>С чего начать</b>\n"
    "1. Узнай свою очередь (подгруппу) — она вида «3.1» и указана на сайте, в приложении "
    "или боте твоего поставщика (ДТЭК, облэнерго) по твоему адресу.\n"
    "2. Скажи её мне в личке: <code>моника мой свет днепр 3.1</code>\n"
    "3. Дальше хватит одного слова <code>свет</code>. А ещё можно включить напоминания и график на день — ниже.\n\n"

    "🔎 <b>Посмотреть график</b>\n"
    "<code>свет днепр</code> — все очереди города на сегодня. Очереди с одинаковым графиком — "
    "в одной строке, а где света нет прямо сейчас, я помечаю.\n"
    "<code>свет днепр 3.1</code> — одна очередь: есть ли свет сейчас и когда это изменится.\n"
    "<code>свет днепр 3</code> — все подочереди сразу (3.1, 3.2…).\n"
    "Понимаю по-украински (<code>світло дніпро</code>, <code>графік київ</code>), области "
    "(<code>свет львівщина</code>) и крупные города (<code>свет кривой рог</code>) — "
    "у города показываю график его области.\n"
    "🔴 света нет · 🟡 возможное отключение (может и не случиться) · 🟢 свет есть\n\n"

    "🏢 <b>Если в городе два поставщика</b> (пока это Днепр: ДТЭК и ЦЭК)\n"
    "Твой поставщик написан в квитанции. Допиши его в конце: <code>свет днепр 3.1 цэк</code> "
    "(или <code>дтэк</code>). Если номер очереди есть только у одного из них — например, 15.1 "
    "бывает только у ДТЭК, — я пойму сама.\n\n"

    "📌 <b>Моя очередь</b>\n"
    "<code>моника мой свет днепр 3.1</code> — запомнить (с поставщиком: <code>… 3.1 цэк</code>)\n"
    "<code>свет</code> — показать твою очередь\n"
    "<code>моника мой свет</code> — что я помню и что у тебя включено\n"
    "<code>моника забудь мой свет</code> — забыть всё\n"
    "Лучше сохранять в личке: если напишешь в общем чате, я удалю команду, чтобы никто не видел твой район.\n\n"

    "🔔 <b>Напоминания</b> (приходят в личку)\n"
    "<code>моника напоминай свет</code> — за 30 минут до отключения и до того, как дадут свет\n"
    "<code>моника напоминай свет за 15</code> — своё время, от 5 до 180 минут\n"
    "<code>моника не напоминай свет</code> — выключить\n"
    "Отключение ровно в 00:00 заранее не предупрежу: график на новый день появляется только после полуночи.\n\n"

    "📋 <b>График на день</b> (приходит в личку)\n"
    "<code>моника присылай график</code> — каждое утро в 07:00 (или позже, если график ещё не опубликовали), "
    "и сразу, если он поменяется: пришлю, что было и что стало\n"
    "<code>моника не присылай график</code> — выключить\n\n"

    "🎨 <b>Настройки</b>\n"
    "<code>моника показывай отключения</code> / <code>свет</code> / <code>всё</code> — что показывать "
    "в твоём графике: только 🔴, только 🟢 или весь день по порядку\n"
    "<code>моника комментируй свет</code> / <code>моника не комментируй свет</code> — добавлять ли "
    "пару слов от меня (по умолчанию нет)\n"
    "С 23:00 до 07:00 всё приходит беззвучно.\n\n"

    "ℹ️ <i>Данные неофициальные: я беру их из открытого проекта, который собирает графики поставщиков. "
    "Они обновляются примерно раз в 10 минут, поэтому об изменениях я могу узнать чуть позже канала "
    "вашего облэнерго. Точный график — у поставщика. Время киевское.\n"
    "Если я не реагирую на какой-то город — его просто нет в моём списке. "
    "Попробуй ближайший областной центр или область.</i>"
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
            what = _pref_text(pref.place, pref.queue, pref.provider)
            bell = (
                f"🔔 Напоминаю за {pref.lead_min} мин{' с комментариями' if pref.cute else ''} · "
                "выключить: <code>моника не напоминай свет</code>"
                if pref.notify
                else "🔕 Напоминания выключены · включить: <code>моника напоминай свет</code>"
            )
            digest = (
                "📋 Присылаю график утром и при изменениях · выключить: <code>моника не присылай график</code>"
                if pref.digest
                else "📋 График сам не присылаю · включить: <code>моника присылай график</code>"
            )
            view_name = {"off": "🔴 отключения", "on": "🟢 когда свет есть", "both": "🟢🔴 весь день"}.get(pref.view, "🔴 отключения")
            view_line = f"👁 Показываю: {view_name} · поменять: <code>моника показывай отключения / свет / всё</code>"
            await message.reply(
                f"Я помню: <b>{what}</b>. Посмотреть — просто <code>свет</code>\n{bell}\n{digest}\n{view_line}",
                parse_mode="HTML",
            )
        return

    city, queue, provider = _resolve(raw)
    if city is None:
        await message.reply(f"Я не знаю место «{escape(raw)}».. " + UNKNOWN_PLACE_HINT, parse_mode="HTML")
        return
    if provider and not _regions_for(city, provider):
        await message.reply(_no_provider_text(city, provider), parse_mode="HTML")
        return

    auto_detected = False
    if provider is None and queue and len(city.regions) > 1:
        provider = await _detect_provider(city, queue)
        auto_detected = provider is not None
    if len(_regions_for(city, provider)) == 1 and provider is None:
        provider = REGION_PROVIDER.get(city.regions[0])  # у места один поставщик — запомним, если он известен

    # «днепр 15» при единственной подочереди 15.1 — сохраняем точную, иначе напоминания её не примут
    regions = _regions_for(city, provider)
    if queue and "." not in queue and len(regions) == 1:
        try:
            names = _match_queues((await get_region(regions[0])).queues, queue)
            if len(names) == 1:
                queue = names[0]
        except Exception:
            logger.info("Outages: не удалось уточнить очередь %s для %s", queue, city.name)

    await set_pref(pool, user_id, city.name, queue, provider)

    if message.chat.type == "private":
        what = _pref_text(city.name, queue, provider)
        tail = ""
        if not queue:
            tail = "\nОчередь не указана — буду показывать все. Лучше добавь свою: <code>моника мой свет днепр 3.1</code>"
        elif auto_detected:
            tail = f"\n<i>Очередь {escape(queue)} есть только у {_provider_label(provider)} — запомнила его</i>"
        elif len(_regions_for(city, provider)) > 1:
            tail = (
                "\nВ этом городе два поставщика, и очередь с таким номером есть у обоих — "
                "буду показывать оба. Уточни своего (написан в квитанции): "
                f"<code>моника мой свет {escape(_norm(raw))} дтэк</code> или <code>… цэк</code>"
            )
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
    query, city, queue, provider = parsed.raw, parsed.city, parsed.queue, parsed.provider

    # Режим показа («показывай свет / всё») — личная настройка, если человек её сохранял
    pref = await get_pref(pool, message.from_user.id) if (query is None or queue) else None
    view = pref.view if pref else "off"

    if query is None:  # голое «свет» / «моника свет» — по сохранённой очереди
        if pref is not None:
            city = CITIES_BY_NAME.get(pref.place)
            queue, provider = pref.queue, pref.provider
            if city is None:  # место переименовали или убрали из словаря
                await message.reply(
                    f"Я помню «{escape(pref.place)}», но больше не знаю такого места.. "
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

    regions = _regions_for(city, provider)
    if not regions:
        await message.reply(_no_provider_text(city, provider), parse_mode="HTML")
        return

    # Поставщик не указан, а очередь есть только у одного из них — показываем только его
    detected = None
    if provider is None and queue and len(regions) > 1:
        detected = await _detect_provider(city, queue)
        if detected:
            regions = _regions_for(city, detected)

    shown_provider = provider or detected
    label = f" · {_provider_label(shown_provider)}" if shown_provider and len(city.regions) > 1 else ""
    # Очередь — сразу карточка(и), без шапки; сводка по городу — с подсказкой «найди свою»
    blocks: list[str] = [] if queue else [f"📍 <b>{escape(city.name)}</b>{label} — график по очередям, найди свою"]
    for region_id in regions:
        try:
            sched = await get_region(region_id)
            blocks.append(
                render_queue(sched, queue, view=view, place=city.name, region_id=region_id)
                if queue else render_region(sched)
            )
        except OutageFetchError:
            blocks.append(f"💡 <b>{escape(city.name)}</b> ({region_id})\nНе смогла достать график.. попробуй чуть позже")
        except Exception:
            logger.exception("Outages: ошибка при показе %s", region_id)
            blocks.append(f"💡 <b>{escape(city.name)}</b> ({region_id})\nЧто-то пошло не так при разборе графика")

    if queue:
        footer = "<i>Данные неофициальные · время киевское</i>"
    else:
        example = escape(_norm(query or city.name))
        footer = (
            f"Своя очередь подробно: <code>свет {example} 3.1</code>\n"
            "<i>Данные неофициальные (outage-data), точный график — у вашего поставщика. Время киевское</i>"
        )
    if len(regions) > 1:
        footer = (
            "<i>В городе несколько поставщиков — смотри свой (написан в квитанции) "
            "или добавь его в конце: «… дтэк» / «… цэк»</i>\n" + footer
        )

    await _send_long(message, "\n\n".join(blocks) + "\n\n" + footer)
