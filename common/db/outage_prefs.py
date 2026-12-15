"""Сохранённые город и очередь для «свет» — по одной строке на человека (не на чат)."""
from __future__ import annotations

from asyncpg import Pool

_table_ready = False


async def ensure_outage_prefs_table(pool: Pool) -> None:
    global _table_ready
    if _table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outage_prefs (
                user_id    BIGINT PRIMARY KEY,
                place      TEXT NOT NULL,      -- название места из outage_places.py («Днепр»)
                queue      TEXT,               -- «3.1», «3» или NULL (тогда — сводка по месту)
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    _table_ready = True


async def get_pref(pool: Pool, user_id: int) -> tuple[str, str | None] | None:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT place, queue FROM outage_prefs WHERE user_id = $1", user_id)
    return (row["place"], row["queue"]) if row else None


async def set_pref(pool: Pool, user_id: int, place: str, queue: str | None) -> None:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO outage_prefs (user_id, place, queue, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                place = EXCLUDED.place, queue = EXCLUDED.queue, updated_at = NOW()
            """,
            user_id, place, queue,
        )


async def delete_pref(pool: Pool, user_id: int) -> bool:
    await ensure_outage_prefs_table(pool)
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM outage_prefs WHERE user_id = $1", user_id)
    return res.endswith(" 1")
