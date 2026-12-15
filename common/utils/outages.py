"""Графики отключений света в Украине из открытого проекта outage-data.

Источник: https://github.com/AlexSoft132/outage-data — неофициальные данные, собранные
из открытых источников облэнерго/ДТЭК. Один JSON на регион, обновляется ~каждые 10 минут:
  data/<region_id>.json → fact.data[<полночь по Киеву, unix>][GPV<очередь>][<час 1..24>]

Значения слота (час N = с N-1:00 до N:00):
  yes — свет есть, no — света нет,
  first — нет света первые полчаса, second — нет света вторые полчаса,
  maybe / mfirst / msecond — то же, но «возможно».
(Проверено на реальных данных: блоки «no» окаймлены «second» перед и «first» после.
 Полтава и Тернополь ставят mfirst/msecond не так симметрично — смысл не сверен с сайтами
 облэнерго, но это «возможно», и Моника так и показывает — 🟡.)
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo

import aiohttp

logger = logging.getLogger(__name__)

BASE_URL = "https://raw.githubusercontent.com/AlexSoft132/outage-data/main/data/{rid}.json"
CACHE_TTL_SEC = 10 * 60  # источник обновляется примерно с той же частотой
HTTP_TIMEOUT_SEC = 10
def _kyiv_tz() -> tzinfo:
    # «Europe/Kyiv» — новое имя (tzdata 2022b+), «Europe/Kiev» — старое. Без базы поясов
    # (например, Windows без пакета tzdata) — фиксированный UTC+2, летом будет сдвиг на час.
    for key in ("Europe/Kyiv", "Europe/Kiev"):
        try:
            return ZoneInfo(key)
        except Exception:
            continue
    logger.warning("Outages: нет базы часовых поясов, использую фиксированный UTC+2")
    return timezone(timedelta(hours=2))


KYIV_TZ = _kyiv_tz()

HalfState = Literal["on", "off", "maybe"]

# слот (час) → состояние двух его половин
_HALVES: dict[str, tuple[HalfState, HalfState]] = {
    "yes": ("on", "on"),
    "no": ("off", "off"),
    "first": ("off", "on"),
    "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"),
    "msecond": ("on", "maybe"),
}


@dataclass(frozen=True)
class Interval:
    start_min: int  # минуты от полуночи
    end_min: int

    def fmt(self) -> str:
        def hm(m: int) -> str:
            return f"{m // 60:02d}:{m % 60:02d}"
        return f"{hm(self.start_min)}–{hm(self.end_min)}"


@dataclass(frozen=True)
class QueueSchedule:
    off: tuple[Interval, ...]
    maybe: tuple[Interval, ...]
    unknown_slots: int = 0  # значения, которых мы не знаем (формат источника поменялся?)
    halves: tuple[HalfState | None, ...] = ()  # 48 получасов дня: on / off / maybe / None
    on: tuple[Interval, ...] = ()  # когда свет есть (для режимов «показывай свет / всё»)

    def status_at(self, minute: int) -> tuple[HalfState | None, int | None, HalfState | None]:
        """(что сейчас, когда изменится в минутах от полуночи или None, на что изменится)."""
        if not self.halves:
            return None, None, None
        idx = max(0, min(minute // 30, len(self.halves) - 1))
        cur = self.halves[idx]
        for j in range(idx + 1, len(self.halves)):
            if self.halves[j] != cur:
                return cur, j * 30, self.halves[j]
        return cur, None, None


@dataclass
class RegionSchedule:
    region_id: str
    affiliation: str          # «Дніпро та область (ДТЕК)»
    attention: str | None     # объявление оператора
    updated: str | None       # «15.12.2026 13:47» — время обновления графика у источника
    is_today: bool            # False — в файле нет графика на сегодня (устарел)
    queues: dict[str, QueueSchedule]  # «1.1» → график
    stale: bool = False       # мы не смогли скачать файл — показываем свой кеш
    source_failed: bool = False  # сам outage-data не смог обновить регион (lastUpdateStatus.ok = false)


class OutageFetchError(Exception):
    pass


# ---------- разбор ----------

def parse_slots(slots: dict[str, str]) -> QueueSchedule:
    halves: list[HalfState | None] = []
    unknown = 0
    for hour in range(1, 25):
        pair = _HALVES.get(str(slots.get(str(hour), "")).lower())
        if pair is None:
            unknown += 1
            halves += [None, None]
        else:
            halves += list(pair)

    def intervals(state: HalfState) -> tuple[Interval, ...]:
        out: list[Interval] = []
        start = None
        for i, h in enumerate(halves + [None]):
            if h == state and start is None:
                start = i
            elif h != state and start is not None:
                out.append(Interval(start * 30, i * 30))
                start = None
        return tuple(out)

    return QueueSchedule(
        off=intervals("off"), maybe=intervals("maybe"), unknown_slots=unknown, halves=tuple(halves),
        on=intervals("on"),
    )


def _queue_sort_key(name: str) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in name.split("."))


def kyiv_midnight_ts(now: datetime | None = None) -> int:
    now = now or datetime.now(KYIV_TZ)
    local = now.astimezone(KYIV_TZ)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def _find_today(data: dict, now: datetime | None = None) -> dict | None:
    """День «сегодня» в fact.data.

    Большинство регионов пишут ключ как полночь по Киеву, но некоторые (Ивано-Франковск,
    Закарпатье) — как полночь по UTC (= 02:00 по Киеву). Поэтому сравниваем календарную дату по Киеву.
    """
    exact = data.get(str(kyiv_midnight_ts(now)))
    if isinstance(exact, dict):
        return exact
    today = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ).date()
    for key, day in data.items():
        try:
            key_date = datetime.fromtimestamp(int(key), KYIV_TZ).date()
        except (ValueError, OverflowError, OSError):
            continue
        if key_date == today and isinstance(day, dict):
            return day
    return None


def parse_region(region_id: str, raw: dict, now: datetime | None = None) -> RegionSchedule:
    fact = raw.get("fact") or {}
    data = fact.get("data") or {}
    day = _find_today(data, now)

    queues: dict[str, QueueSchedule] = {}
    if isinstance(day, dict):
        for gname, slots in day.items():
            if isinstance(slots, dict):
                queues[gname.removeprefix("GPV")] = parse_slots(slots)
    queues = dict(sorted(queues.items(), key=lambda kv: _queue_sort_key(kv[0])))

    attention = (raw.get("attention") or {}).get("text") if isinstance(raw.get("attention"), dict) else None
    if attention:
        attention = attention.replace("​", "").strip() or None

    return RegionSchedule(
        region_id=region_id,
        affiliation=str(raw.get("regionAffiliation") or region_id),
        attention=attention,
        updated=fact.get("update"),
        is_today=day is not None,
        queues=queues,
        source_failed=(raw.get("lastUpdateStatus") or {}).get("ok") is False,
    )


# ---------- загрузка с кешем ----------

_CACHE: dict[str, tuple[float, dict]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


async def _download(region_id: str) -> dict:
    url = BASE_URL.format(rid=region_id)
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SEC)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise OutageFetchError(f"HTTP {resp.status} for {region_id}")
            # raw.githubusercontent отдаёт text/plain — не проверяем content-type
            return await resp.json(content_type=None)


async def get_region(region_id: str) -> RegionSchedule:
    """График региона на сегодня. Свежие данные — из кеша (10 мин), иначе качаем.

    Если скачать не вышло, но есть старый кеш — отдаём его с stale=True.
    Если нет ничего — OutageFetchError.
    """
    lock = _LOCKS.setdefault(region_id, asyncio.Lock())
    async with lock:  # один запрос на регион одновременно, остальные ждут кеш
        cached = _CACHE.get(region_id)
        if cached and time.monotonic() - cached[0] < CACHE_TTL_SEC:
            return parse_region(region_id, cached[1])

        try:
            raw = await _download(region_id)
            _CACHE[region_id] = (time.monotonic(), raw)
            return parse_region(region_id, raw)
        except Exception as e:
            logger.warning("Outages: не удалось скачать %s: %r", region_id, e)
            if cached:
                sched = parse_region(region_id, cached[1])
                sched.stale = True
                return sched
            raise OutageFetchError(str(e)) from e
