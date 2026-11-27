"""Хранение разговоров пользователей с ИИ (/ask_AI).

Общий модуль для всех частей проекта:
- бот пользователей сохраняет разговоры;
- бот юристов (run2.py) показывает их по /aichats и сохраняет исправления юриста;
- main.py доставляет исправления пользователю.
"""
from pathlib import Path

import aiosqlite

DB_PATH = Path(__file__).parent / "telegram_data_base.db"

CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS ai_conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_telegram_id BIGINT NOT NULL,
        telegram_username VARCHAR(100),
        account_username VARCHAR(100),
        question TEXT NOT NULL,
        verdict TEXT,
        risks TEXT,
        sources TEXT,
        created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
    )
"""

# Колонки, добавленные позже: в уже созданную таблицу дописываются через ALTER TABLE
EXTRA_COLUMNS = {
    "lawyer_correction": "TEXT",
    "corrected_by": "BIGINT",
    "corrected_at": "TIMESTAMP",
    # 0 — ждёт отправки пользователю, 1 — доставлено, 2 — доставить невозможно
    "correction_delivered": "INT NOT NULL DEFAULT 0",
}

# Доставка исправлений
PENDING, DELIVERED, UNDELIVERABLE = 0, 1, 2


async def _ensure(db: aiosqlite.Connection) -> None:
    await db.execute(CREATE_TABLE_SQL)
    cursor = await db.execute("PRAGMA table_info(ai_conversations)")
    existing = {row[1] for row in await cursor.fetchall()}
    for name, column_type in EXTRA_COLUMNS.items():
        if name not in existing:
            await db.execute(f"ALTER TABLE ai_conversations ADD COLUMN {name} {column_type}")


async def ensure_table() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        await db.commit()


async def save_conversation(
    user_telegram_id: int,
    telegram_username: str | None,
    account_username: str | None,
    question: str,
    verdict: str,
    risks: str,
    sources: str,
) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        cursor = await db.execute(
            """
            INSERT INTO ai_conversations
                (user_telegram_id, telegram_username, account_username, question, verdict, risks, sources,
                 created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
            """,
            (user_telegram_id, telegram_username, account_username, question, verdict, risks, sources),
        )
        await db.commit()
        return cursor.lastrowid


_LIST_COLUMNS = "id, telegram_username, account_username, question, created_at, lawyer_correction"


async def list_conversations(limit: int = 10, offset: int = 0) -> tuple[list[dict], bool]:
    """Последние разговоры (новые сверху). Второе значение — есть ли ещё более старые."""
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_LIST_COLUMNS} FROM ai_conversations ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit + 1, offset),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
    return rows[:limit], len(rows) > limit


async def list_user_conversations(user_telegram_id: int, limit: int = 10) -> list[dict]:
    """Последние разговоры конкретного пользователя (новые сверху)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_LIST_COLUMNS} FROM ai_conversations "
            "WHERE user_telegram_id = ? ORDER BY id DESC LIMIT ?",
            (user_telegram_id, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def get_conversation(conversation_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM ai_conversations WHERE id = ?", (conversation_id,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def save_correction(conversation_id: int, lawyer_id: int, text: str) -> None:
    """Сохраняет исправление юриста; оно (заново) уходит пользователю."""
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        await db.execute(
            """
            UPDATE ai_conversations
            SET lawyer_correction = ?, corrected_by = ?,
                corrected_at = datetime('now', 'localtime'), correction_delivered = ?
            WHERE id = ?
            """,
            (text, lawyer_id, PENDING, conversation_id),
        )
        await db.commit()


async def list_pending_corrections() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, user_telegram_id, question, lawyer_correction FROM ai_conversations
            WHERE lawyer_correction IS NOT NULL AND correction_delivered = ?
            """,
            (PENDING,),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def mark_correction(conversation_id: int, status: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure(db)
        await db.execute(
            "UPDATE ai_conversations SET correction_delivered = ? WHERE id = ?", (status, conversation_id)
        )
        await db.commit()
