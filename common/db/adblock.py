"""Лог адблока: что писали чужие боты и что Моника решила с этим делать."""
from __future__ import annotations

from asyncpg import Pool

KEEP_DAYS = 30

_table_ready = False


async def ensure_adblock_table(pool: Pool) -> None:
    global _table_ready
    if _table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS adblock_log (
                id          BIGSERIAL PRIMARY KEY,
                chat_id     BIGINT  NOT NULL,
                message_id  BIGINT  NOT NULL,
                bot_id      BIGINT  NOT NULL,
                text        TEXT,
                is_reply    BOOLEAN NOT NULL,
                has_link    BOOLEAN NOT NULL,
                has_url_btn BOOLEAN NOT NULL,
                is_ad       BOOLEAN NOT NULL,
                reasons     TEXT,
                deleted     BOOLEAN NOT NULL DEFAULT FALSE,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS adblock_log_created_idx ON adblock_log (created_at);
            """
        )
    _table_ready = True


async def log_bot_message(
    pool: Pool,
    *,
    chat_id: int,
    message_id: int,
    bot_id: int,
    text: str | None,
    is_reply: bool,
    has_link: bool,
    has_url_btn: bool,
    is_ad: bool,
    reasons: str,
) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """
            INSERT INTO adblock_log
                (chat_id, message_id, bot_id, text, is_reply, has_link, has_url_btn, is_ad, reasons)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING id
            """,
            chat_id, message_id, bot_id, text, is_reply, has_link, has_url_btn, is_ad, reasons,
        )


async def mark_deleted(pool: Pool, log_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE adblock_log SET deleted = TRUE WHERE id = $1", log_id)


async def cleanup_old(pool: Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM adblock_log WHERE created_at < NOW() - ($1::int * INTERVAL '1 day')",
            KEEP_DAYS,
        )


async def get_stats(pool: Pool, days: int = 7) -> list:
    """По каждому боту: всего сообщений, сочтено рекламой, удалено — за последние days дней."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT bot_id,
                   COUNT(*)                         AS total,
                   COUNT(*) FILTER (WHERE is_ad)    AS ads,
                   COUNT(*) FILTER (WHERE deleted)  AS deleted
            FROM adblock_log
            WHERE created_at > NOW() - ($1::int * INTERVAL '1 day')
            GROUP BY bot_id
            ORDER BY total DESC
            """,
            days,
        )


async def get_recent(pool: Pool, limit: int, only_ads: bool | None) -> list:
    """Последние записи. only_ads: True — только реклама, False — только «не реклама», None — все."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM adblock_log
            WHERE ($2::boolean IS NULL OR is_ad = $2)
            ORDER BY id DESC
            LIMIT $1
            """,
            limit, only_ads,
        )
