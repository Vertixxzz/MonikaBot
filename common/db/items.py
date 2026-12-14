"""Инвентарь предметов из сундуков (общий для всех ботов — БД одна).

Предметы хранятся по (chat_id, user_id, item_id), как сундуки и ключи в lootbox_inventory.
Сам каталог предметов (названия, шансы, эффекты) живёт в коде: yuri/items/.
"""
from __future__ import annotations

from asyncpg import Pool

_table_ready = False


async def ensure_items_table(pool: Pool) -> None:
    """Создаёт таблицу при первом обращении (один раз за жизнь процесса)."""
    global _table_ready
    if _table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_items (
                chat_id     BIGINT NOT NULL,
                user_id     BIGINT NOT NULL,
                item_id     TEXT   NOT NULL,
                qty         INT    NOT NULL DEFAULT 0 CHECK (qty >= 0),
                obtained_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (chat_id, user_id, item_id)
            )
            """
        )
    _table_ready = True


async def get_items(pool: Pool, chat_id: int, user_id: int) -> dict[str, int]:
    """{item_id: qty} — только то, что есть (qty > 0)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT item_id, qty FROM user_items
            WHERE chat_id = $1 AND user_id = $2 AND qty > 0
            """,
            chat_id, user_id,
        )
    return {r["item_id"]: int(r["qty"]) for r in rows}


async def has_item(pool_or_conn, chat_id: int, user_id: int, item_id: str) -> bool:
    """Для пассивок: лежит ли предмет в инвентаре. Принимает pool или conn (внутри транзакции)."""
    sql = """
        SELECT 1 FROM user_items
        WHERE chat_id = $1 AND user_id = $2 AND item_id = $3 AND qty > 0
    """
    if isinstance(pool_or_conn, Pool):
        async with pool_or_conn.acquire() as conn:
            return await conn.fetchval(sql, chat_id, user_id, item_id) is not None
    return await pool_or_conn.fetchval(sql, chat_id, user_id, item_id) is not None


async def add_item_conn(conn, chat_id: int, user_id: int, item_id: str, amount: int = 1) -> int:
    """Выдаёт предмет внутри уже открытой транзакции. Возвращает новое количество."""
    qty = await conn.fetchval(
        """
        INSERT INTO user_items (chat_id, user_id, item_id, qty)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (chat_id, user_id, item_id)
        DO UPDATE SET qty = user_items.qty + EXCLUDED.qty, obtained_at = NOW()
        RETURNING qty
        """,
        chat_id, user_id, item_id, amount,
    )
    return int(qty)


async def add_item(pool: Pool, chat_id: int, user_id: int, item_id: str, amount: int = 1) -> int:
    async with pool.acquire() as conn:
        return await add_item_conn(conn, chat_id, user_id, item_id, amount)


async def take_item(pool: Pool, chat_id: int, user_id: int, item_id: str) -> int | None:
    """Списывает 1 предмет. Возвращает остаток или None, если предмета не было.

    Проверка и списание — один UPDATE, так что двойное «использовать» не потратит лишнего.
    """
    async with pool.acquire() as conn:
        left = await conn.fetchval(
            """
            UPDATE user_items SET qty = qty - 1
            WHERE chat_id = $1 AND user_id = $2 AND item_id = $3 AND qty > 0
            RETURNING qty
            """,
            chat_id, user_id, item_id,
        )
    return None if left is None else int(left)
