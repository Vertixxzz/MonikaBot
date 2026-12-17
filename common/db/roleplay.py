from __future__ import annotations

_filter_table_ready = False


async def get_all_rp_commands(pool):
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT chat_id, trigger, user_order, action FROM rp_commands"
        )


async def add_rp_command(pool, *, chat_id: int, trigger: str, user_order: str,
                         action: str, created_by: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO rp_commands (chat_id, trigger, user_order, action, created_by)
            VALUES ($1, $2, $3, $4, $5)
        """, chat_id, trigger, user_order, action, created_by)


async def delete_rp_command(pool, chat_id: int, trigger: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM rp_commands WHERE chat_id = $1 AND trigger = $2",
            chat_id, trigger,
        )


# ===================== РП-ФИЛЬТР =====================
# Кто в таблице — на того РП-действия не работают, и сам он их делать не может. Одна строка на человека, во всех чатах.

async def ensure_rp_filter_table(pool) -> None:
    global _filter_table_ready
    if _filter_table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS rp_filter (
                user_id    BIGINT PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
    _filter_table_ready = True


async def add_to_rp_filter(pool, user_id: int) -> bool:
    """True — добавлен, False — уже был в фильтре."""
    await ensure_rp_filter_table(pool)
    async with pool.acquire() as conn:
        status = await conn.execute(
            "INSERT INTO rp_filter (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
            user_id,
        )
    return status == "INSERT 0 1"


async def remove_from_rp_filter(pool, user_id: int) -> bool:
    """True — удалён, False — его и не было в фильтре."""
    await ensure_rp_filter_table(pool)
    async with pool.acquire() as conn:
        status = await conn.execute("DELETE FROM rp_filter WHERE user_id = $1", user_id)
    return status == "DELETE 1"


async def is_in_rp_filter(pool, user_id: int) -> bool:
    await ensure_rp_filter_table(pool)
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM rp_filter WHERE user_id = $1)", user_id
        )
