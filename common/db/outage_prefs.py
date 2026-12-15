"""Сохранённые город, очередь и поставщик для «свет» — по одной строке на человека (не на чат)."""
from __future__ import annotations

from dataclasses import dataclass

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
        cute=bool(row["cute"]),
    )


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
                provider = EXCLUDED.provider, updated_at = NOW()
            """,
            user_id, place, queue, provider,
        )


async def delete_pref(pool: Pool, user_id: int) -> bool:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM outage_prefs WHERE user_id = $1", user_id)
    return res.endswith(" 1")
