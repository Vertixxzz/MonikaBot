"""Сохранённые город, очередь и поставщик для «свет» — по одной строке на человека (не на чат)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from asyncpg import Pool

_table_ready = False


@dataclass(frozen=True)
class OutagePref:
    place: str             # название места из outage_places.py («Днепр»)
    queue: str | None      # «3.1», «3» или None (тогда — сводка по месту)
    provider: str | None   # «dtek» / «cek» или None (показываем всех поставщиков места)
    notify: bool = False   # присылать напоминания в личку
    lead_min: int = 30     # за сколько минут предупреждать
    user_id: int = 0
    cute: bool = False     # милая фраза Моники в напоминании (по умолчанию — сухая карточка)
    digest: bool = False   # присылать график на день и его изменения
    sent_date: date | None = None  # за какой день последний раз присылали график
    sent_text: str | None = None   # какой график тогда прислали (строка очереди) — для «было → стало»
    view: str = "off"      # что показывать: «off» — отключения, «on» — когда свет есть, «both» — всё


async def ensure_outage_prefs_table(pool: Pool) -> None:
    global _table_ready
    if _table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outage_prefs (
                user_id    BIGINT PRIMARY KEY,
                place      TEXT NOT NULL,
                queue      TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            -- добавлено позже: на проде таблица уже могла быть создана без этих колонок
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS provider TEXT;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS notify   BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS lead_min SMALLINT NOT NULL DEFAULT 30;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS cute     BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS digest    BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS sent_date DATE;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS sent_text TEXT;
            ALTER TABLE outage_prefs ADD COLUMN IF NOT EXISTS view_mode TEXT NOT NULL DEFAULT 'off';

            -- какие напоминания уже отправлены: не дублировать после перезапуска бота
            CREATE TABLE IF NOT EXISTS outage_notify_log (
                user_id   BIGINT NOT NULL,
                event_key TEXT   NOT NULL,   -- «2026-12-15:off:960» — дата, тип, минута события
                sent_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, event_key)
            );
            """
        )
    _table_ready = True


async def get_pref(pool: Pool, user_id: int) -> OutagePref | None:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM outage_prefs WHERE user_id = $1", user_id)
    return _row_to_pref(row) if row else None


def _row_to_pref(row) -> OutagePref:
    return OutagePref(
        place=row["place"], queue=row["queue"], provider=row["provider"],
        notify=row["notify"], lead_min=int(row["lead_min"]), user_id=int(row["user_id"]),
        cute=bool(row["cute"]), digest=bool(row["digest"]),
        sent_date=row["sent_date"], sent_text=row["sent_text"], view=row["view_mode"] or "off",
    )


VIEWS = ("off", "on", "both")


async def set_view(pool: Pool, user_id: int, view: str) -> bool:
    """Режим показа графика. False — у человека нет сохранённой очереди."""
    if view not in VIEWS:
        raise ValueError(view)
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE outage_prefs SET view_mode = $2, updated_at = NOW() WHERE user_id = $1", user_id, view
        )
    return res.endswith(" 1")


async def set_digest(pool: Pool, user_id: int, on: bool) -> bool:
    """Вкл/выкл ежедневный график и изменения. При выключении забываем снимок."""
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute(
            """
            UPDATE outage_prefs
            SET digest = $2,
                sent_date = CASE WHEN $2 THEN sent_date ELSE NULL END,
                sent_text = CASE WHEN $2 THEN sent_text ELSE NULL END,
                updated_at = NOW()
            WHERE user_id = $1
            """,
            user_id, on,
        )
    return res.endswith(" 1")


async def get_digest_subscribers(pool: Pool) -> list[OutagePref]:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM outage_prefs WHERE digest AND queue IS NOT NULL")
    return [_row_to_pref(r) for r in rows]


async def save_sent_schedule(pool: Pool, user_id: int, day: date, text: str) -> None:
    """Запоминаем, какой график человеку уже отправили — следующее отличие будет «изменением»."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE outage_prefs SET sent_date = $2, sent_text = $3 WHERE user_id = $1", user_id, day, text
        )


async def set_provider(pool: Pool, user_id: int, provider: str | None) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE outage_prefs SET provider = $2 WHERE user_id = $1", user_id, provider)


async def set_cute(pool: Pool, user_id: int, on: bool) -> bool:
    """Вкл/выкл милые фразы в напоминаниях. False — у человека нет сохранённой очереди."""
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE outage_prefs SET cute = $2, updated_at = NOW() WHERE user_id = $1", user_id, on
        )
    return res.endswith(" 1")


async def set_notify(pool: Pool, user_id: int, on: bool, lead_min: int | None = None) -> bool:
    """Вкл/выкл напоминания (и, если передано, время). False — у человека нет сохранённой очереди."""
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute(
            """
            UPDATE outage_prefs
            SET notify = $2, lead_min = COALESCE($3, lead_min), updated_at = NOW()
            WHERE user_id = $1
            """,
            user_id, on, lead_min,
        )
    return res.endswith(" 1")


async def get_notify_subscribers(pool: Pool) -> list[OutagePref]:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM outage_prefs WHERE notify AND queue IS NOT NULL")
    return [_row_to_pref(r) for r in rows]


async def claim_event(pool: Pool, user_id: int, event_key: str) -> bool:
    """Атомарно «забирает» напоминание: True — его ещё не отправляли, можно слать."""
    async with pool.acquire() as conn:
        inserted = await conn.fetchval(
            """
            INSERT INTO outage_notify_log (user_id, event_key) VALUES ($1, $2)
            ON CONFLICT DO NOTHING
            RETURNING 1
            """,
            user_id, event_key,
        )
    return inserted is not None


async def unclaim_event(pool: Pool, user_id: int, event_key: str) -> None:
    """Отправка не удалась по временной причине — разрешаем попробовать на следующем круге."""
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM outage_notify_log WHERE user_id = $1 AND event_key = $2", user_id, event_key
        )


async def cleanup_notify_log(pool: Pool, keep_days: int = 3) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM outage_notify_log WHERE sent_at < NOW() - ($1::int * INTERVAL '1 day')", keep_days
        )


async def set_pref(pool: Pool, user_id: int, place: str, queue: str | None, provider: str | None) -> None:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO outage_prefs (user_id, place, queue, provider, updated_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                place = EXCLUDED.place, queue = EXCLUDED.queue,
                provider = EXCLUDED.provider, updated_at = NOW(),
                -- сменили очередь — прошлый отправленный график к ней не относится
                sent_date = NULL, sent_text = NULL
            """,
            user_id, place, queue, provider,
        )


async def delete_pref(pool: Pool, user_id: int) -> bool:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM outage_prefs WHERE user_id = $1", user_id)
    return res.endswith(" 1")
