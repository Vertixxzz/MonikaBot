"""Продажа карточек Юри. Продаются только дубликаты: последняя копия всегда остаётся."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

from asyncpg import Pool

from common.db.gacha import RARITY_PRICE

# Продажа за полцены: при 100% крутка (350) почти полностью окупается продажей выпавшего
SELL_RATE = 0.5

SellFail = Literal["NO_CARD", "NO_DUPLICATES", "NOT_ENOUGH_COPIES"]


def sell_price(rarity: str) -> int:
    return int(RARITY_PRICE.get(str(rarity).upper(), 0) * SELL_RATE)


@dataclass(frozen=True)
class SellResult:
    ok: bool
    reason: Optional[SellFail] = None
    sold: int = 0
    earned: int = 0
    copies_left: int = 0
    duplicates: int = 0  # сколько лишних копий было (для текста ошибки)
    balance_after: int = 0
    rarity: str = ""


async def get_inventory_item(pool: Pool, chat_id: int, owner_id: int, card_user_id: int):
    """(copies, rarity) карточки в коллекции владельца или None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT gi.copies, uc.rarity
            FROM gacha_inventory gi
            JOIN user_cards uc
              ON uc.chat_id = gi.chat_id AND uc.user_id = gi.card_user_id
            WHERE gi.chat_id = $1 AND gi.owner_id = $2 AND gi.card_user_id = $3
            """,
            chat_id, owner_id, card_user_id,
        )
    if not row:
        return None
    return int(row["copies"] or 0), str(row["rarity"])


async def sell_duplicates(
    pool: Pool,
    chat_id: int,
    owner_id: int,
    username: str,
    card_user_id: int,
    amount: int | None,
) -> SellResult:
    """Продаёт amount копий (None — все дубликаты). Одна транзакция с блокировкой строки."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT gi.copies, uc.rarity
                FROM gacha_inventory gi
                JOIN user_cards uc
                  ON uc.chat_id = gi.chat_id AND uc.user_id = gi.card_user_id
                WHERE gi.chat_id = $1 AND gi.owner_id = $2 AND gi.card_user_id = $3
                FOR UPDATE OF gi
                """,
                chat_id, owner_id, card_user_id,
            )
            if not row:
                return SellResult(ok=False, reason="NO_CARD")

            copies = int(row["copies"] or 0)
            rarity = str(row["rarity"])
            duplicates = max(0, copies - 1)

            if duplicates == 0:
                return SellResult(ok=False, reason="NO_DUPLICATES", copies_left=copies, rarity=rarity)

            to_sell = duplicates if amount is None else amount
            if to_sell > duplicates:
                return SellResult(
                    ok=False, reason="NOT_ENOUGH_COPIES",
                    copies_left=copies, duplicates=duplicates, rarity=rarity,
                )

            earned = sell_price(rarity) * to_sell

            copies_left = await conn.fetchval(
                """
                UPDATE gacha_inventory
                SET copies = copies - $4
                WHERE chat_id = $1 AND owner_id = $2 AND card_user_id = $3
                RETURNING copies
                """,
                chat_id, owner_id, card_user_id, to_sell,
            )

            balance_after = await conn.fetchval(
                """
                INSERT INTO wallets (user_id, username, balance, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    balance = wallets.balance + EXCLUDED.balance,
                    updated_at = NOW()
                RETURNING balance
                """,
                owner_id, username, earned,
            )

            return SellResult(
                ok=True,
                sold=to_sell,
                earned=earned,
                copies_left=int(copies_left),
                duplicates=duplicates,
                balance_after=int(balance_after or 0),
                rarity=rarity,
            )
