"""Настройки уборки спавнов гаремников по чатам (включают админы чата командой «моника чистка»)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from asyncpg import Pool

SpawnKind = Literal["text", "picture"]
_COLUMNS: dict[SpawnKind, str] = {"text": "text_enabled", "picture": "picture_enabled"}

_table_ready = False


@dataclass
class SpawnSettings:
    text: bool = False
    picture: bool = False

    def enabled(self, kind: SpawnKind) -> bool:
        return self.text if kind == "text" else self.picture


async def ensure_spawn_settings_table(pool: Pool) -> None:
    global _table_ready
    if _table_ready:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spawn_cleanup_settings (
                chat_id         BIGINT PRIMARY KEY,
                text_enabled    BOOLEAN NOT NULL DEFAULT FALSE,
                picture_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_by      BIGINT,
                updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    _table_ready = True


async def load_settings(pool: Pool, chat_id: int) -> SpawnSettings:
    await ensure_spawn_settings_table(pool)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT text_enabled, picture_enabled FROM spawn_cleanup_settings WHERE chat_id = $1",
            chat_id,
        )
    if not row:
        return SpawnSettings()
    return SpawnSettings(text=row["text_enabled"], picture=row["picture_enabled"])


async def save_setting(pool: Pool, chat_id: int, kind: SpawnKind, value: bool, user_id: int) -> SpawnSettings:
    """Включает/выключает один вид уборки в чате и возвращает актуальные настройки."""
    await ensure_spawn_settings_table(pool)
    col = _COLUMNS[kind]  # имя колонки только из whitelist
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO spawn_cleanup_settings (chat_id, {col}, updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (chat_id) DO UPDATE SET
                {col} = EXCLUDED.{col},
                updated_by = EXCLUDED.updated_by,
                updated_at = NOW()
            RETURNING text_enabled, picture_enabled
            """,
            chat_id, value, user_id,
        )
    return SpawnSettings(text=row["text_enabled"], picture=row["picture_enabled"])
