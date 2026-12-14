from __future__ import annotations

from asyncpg import pool


async def get_lootbox_inventory(pool, chat_id: int, user_id: int):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT lootboxes,keys
            FROM lootbox_inventory
            WHERE chat_id = $1 AND user_id = $2
            """, chat_id, user_id
        )
        if not row:
            return 0, 0
        return row["lootboxes"], row["keys"]


async def buy_key(pool, user_id: int, chat_id: int, price: int) -> int | None:
    """Списывает price и выдаёт ключ одной транзакцией.

    Возвращает баланс после покупки или None, если денег не хватило.
    Проверка и списание — один UPDATE, поэтому двойная команда не уведёт баланс в минус.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            balance_after = await conn.fetchval(
                """
                UPDATE wallets
                SET balance = balance - $2, updated_at = NOW()
                WHERE user_id = $1 AND balance >= $2
                RETURNING balance
                """,
                user_id, price,
            )
            if balance_after is None:
                return None

            await conn.execute(
                """
                INSERT INTO lootbox_inventory (user_id, chat_id, keys)
                VALUES ($1, $2, 1)
                ON CONFLICT (user_id, chat_id)
                DO UPDATE SET keys = lootbox_inventory.keys + 1
                """,
                user_id, chat_id,
            )
            return int(balance_after)

async def add_key(pool, user_id:int, chat_id:int, amount:int = 1):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO lootbox_inventory (user_id, chat_id,keys)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, chat_id)
            DO UPDATE SET
                keys = lootbox_inventory.keys + EXCLUDED.keys
            """, user_id, chat_id, amount
        )

async def add_box(pool, user_id:int, chat_id:int, amount:int = 1):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO lootbox_inventory (user_id, chat_id,lootboxes)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, chat_id)
            DO UPDATE SET
                lootboxes = lootbox_inventory.lootboxes + EXCLUDED.lootboxes
            """, user_id, chat_id, amount
        )

async def open_lootbox(pool, user_id:int, chat_id:int):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE lootbox_inventory
            SET 
                lootboxes = lootboxes - 1,
                keys = keys - 1
            WHERE user_id = $1 AND chat_id = $2 AND keys > 0 AND lootboxes > 0
            RETURNING lootboxes, keys
            """, user_id, chat_id
        )
        return row if row else None


async def open_box_with_item(
    pool, user_id: int, chat_id: int, item_id: str, *, keep_key: bool = False
):
    """Открывает сундук и кладёт item_id в инвентарь — одной транзакцией.

    keep_key=True — ключ не тратится (эффект пассивки), но для открытия он всё равно нужен.
    Возвращает (lootboxes_left, keys_left, item_qty) или None, если нет сундука или ключа.
    """
    from common.db.items import add_item_conn  # локально, чтобы не плодить циклы импорта

    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE lootbox_inventory
                SET lootboxes = lootboxes - 1,
                    keys = keys - CASE WHEN $3 THEN 0 ELSE 1 END
                WHERE user_id = $1 AND chat_id = $2 AND keys > 0 AND lootboxes > 0
                RETURNING lootboxes, keys
                """,
                user_id, chat_id, keep_key,
            )
            if not row:
                return None

            qty = await add_item_conn(conn, chat_id, user_id, item_id)
            return int(row["lootboxes"]), int(row["keys"]), qty