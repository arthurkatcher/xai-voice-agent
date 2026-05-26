"""SQLite history store — async-native via aiosqlite.

One long-lived connection per `HistoryStore` instance. WAL journal,
NORMAL sync, memory temp store, 64 MB cache. Schema versions are tracked
with `PRAGMA user_version`; migrations are idempotent.

Use::

    store = await HistoryStore.create(db_path)
"""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Optional

import aiosqlite

from .utils import estimate_tokens, extract_usage_details, now_iso, short_id


SCHEMA_VERSION = 4

_PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA temp_store = MEMORY;
PRAGMA mmap_size = 268435456;
PRAGMA cache_size = -65536;
PRAGMA auto_vacuum = INCREMENTAL;
PRAGMA foreign_keys = ON;
"""


async def open_connection(db_path: Path) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(db_path, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await conn.executescript(_PRAGMAS)
    return conn


class HistoryStore:
    """Conversation + message persistence (async)."""

    def __init__(self, db_path, legacy_path=None) -> None:
        self.db_path = Path(db_path)
        self.legacy_path = Path(legacy_path) if legacy_path else None
        self.lock = asyncio.Lock()
        self._conn: Optional[aiosqlite.Connection] = None

    @classmethod
    async def create(cls, db_path, legacy_path=None) -> "HistoryStore":
        store = cls(db_path, legacy_path)
        await store.setup()
        return store

    async def setup(self) -> None:
        if self._conn is not None:
            return
        self._conn = await open_connection(self.db_path)
        await self._init_schema()

    async def close(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.close()
            finally:
                self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("HistoryStore not initialized — call await store.setup()")
        return self._conn

    # ------------------------------------------------------------------
    # schema / migrations
    # ------------------------------------------------------------------
    async def _init_schema(self) -> None:
        conn = self.conn
        version = (await (await conn.execute("PRAGMA user_version")).fetchone())[0]

        if version < 1:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    title_status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_output_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_total_tokens INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    input_tokens_estimated INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    position INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS counted_response_ids (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    response_id TEXT NOT NULL,
                    PRIMARY KEY (conversation_id, response_id)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conversation_position
                    ON messages(conversation_id, position);
                CREATE INDEX IF NOT EXISTS idx_messages_conversation_updated
                    ON messages(conversation_id, updated_at);
                """
            )

        if version < 2:
            existing = await (await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='messages_fts'"
            )).fetchone()
            if not existing:
                try:
                    await conn.executescript(
                        """
                        CREATE VIRTUAL TABLE messages_fts USING fts5(
                            text,
                            content='messages',
                            content_rowid='rowid',
                            tokenize='unicode61'
                        );
                        INSERT INTO messages_fts(rowid, text)
                            SELECT rowid, text FROM messages;
                        CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
                            INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
                        END;
                        CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
                            INSERT INTO messages_fts(messages_fts, rowid, text)
                                VALUES('delete', old.rowid, old.text);
                        END;
                        CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
                            INSERT INTO messages_fts(messages_fts, rowid, text)
                                VALUES('delete', old.rowid, old.text);
                            INSERT INTO messages_fts(rowid, text)
                                VALUES (new.rowid, new.text);
                        END;
                        """
                    )
                except sqlite3.OperationalError:
                    pass  # FTS5 not compiled in

        if version < 3:
            # Drop the legacy debug-event tables; logs live in JSONL now.
            await conn.executescript(
                """
                DROP TABLE IF EXISTS message_debug_events;
                DROP TABLE IF EXISTS debug_events;
                """
            )

        if version < 4:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings_versions (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    voice TEXT NOT NULL,
                    instructions TEXT NOT NULL,
                    temperature REAL NOT NULL,
                    max_response_output_tokens INTEGER NOT NULL,
                    vad_threshold REAL NOT NULL,
                    vad_silence_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings_current (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    settings_version_id TEXT NOT NULL REFERENCES settings_versions(id)
                );
                """
            )
            mcols = {r["name"] for r in await (await conn.execute("PRAGMA table_info(messages)")).fetchall()}
            if "settings_version_id" not in mcols:
                await conn.execute(
                    "ALTER TABLE messages ADD COLUMN settings_version_id TEXT REFERENCES settings_versions(id)"
                )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_settings "
                "ON messages(settings_version_id)"
            )

        await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

        # Legacy ALTER fixups for DBs that pre-date this code.
        cols = {r["name"] for r in await (await conn.execute("PRAGMA table_info(conversations)")).fetchall()}
        if "title_status" not in cols:
            await conn.execute(
                "ALTER TABLE conversations ADD COLUMN title_status TEXT NOT NULL DEFAULT 'draft'"
            )
        mcols = {r["name"] for r in await (await conn.execute("PRAGMA table_info(messages)")).fetchall()}
        for col in ("input_tokens", "input_tokens_estimated", "output_tokens", "total_tokens"):
            if col not in mcols:
                await conn.execute(
                    f"ALTER TABLE messages ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
                )
                if col == "input_tokens_estimated":
                    await conn.execute(
                        "UPDATE messages SET input_tokens_estimated = 1 "
                        "WHERE role = 'user' AND input_tokens > 0"
                    )

        await conn.execute(
            """
            UPDATE conversations
            SET estimated_output_tokens = 0,
                estimated_total_tokens = total_tokens
            WHERE estimated_output_tokens != 0
               OR estimated_total_tokens != total_tokens
            """
        )
        await self._backfill_unassigned_message_input_tokens()

    async def _backfill_unassigned_message_input_tokens(self) -> None:
        conn = self.conn
        conversations = await (await conn.execute(
            "SELECT id, input_tokens FROM conversations WHERE input_tokens > 0"
        )).fetchall()
        for conversation in conversations:
            assigned = (await (await conn.execute(
                "SELECT COALESCE(SUM(input_tokens), 0) AS s FROM messages WHERE conversation_id = ?",
                (conversation["id"],),
            )).fetchone())["s"]
            unassigned = int(conversation["input_tokens"] or 0) - int(assigned or 0)
            if unassigned <= 0:
                continue

            user_messages = await (await conn.execute(
                "SELECT id, text FROM messages WHERE conversation_id = ? "
                "AND role = 'user' AND input_tokens = 0 ORDER BY position ASC",
                (conversation["id"],),
            )).fetchall()
            if not user_messages:
                continue

            weights = [max(1, estimate_tokens(m["text"])) for m in user_messages]
            total = sum(weights)
            allocated = 0
            for i, message in enumerate(user_messages):
                if i == len(user_messages) - 1:
                    amount = unassigned - allocated
                else:
                    amount = (unassigned * weights[i]) // total
                    allocated += amount
                if amount <= 0:
                    continue
                await conn.execute(
                    "UPDATE messages SET input_tokens = ?, input_tokens_estimated = 1, "
                    "total_tokens = total_tokens + ? WHERE id = ?",
                    (amount, amount, message["id"]),
                )

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------
    def _new_conversation(self) -> dict:
        from datetime import datetime
        now = datetime.now()
        return {
            "id": now.strftime("%Y%m%d-%H%M%S-%f"),
            "title": "New dialogue",
            "title_status": "draft",
            "created_at": now.isoformat(timespec="seconds"),
            "updated_at": now.isoformat(timespec="seconds"),
            "messages": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "counted_response_ids": [],
        }

    async def _save_conversation(self, conversation: dict) -> None:
        usage = conversation.get("usage", {})
        estimate = conversation.get("usage_estimate", {})
        await self.conn.execute(
            """
            INSERT OR REPLACE INTO conversations
            (id, title, title_status, created_at, updated_at, input_tokens, output_tokens, total_tokens,
             estimated_output_tokens, estimated_total_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation["id"],
                conversation.get("title") or "New dialogue",
                conversation.get("title_status") or "draft",
                conversation.get("created_at") or now_iso(),
                conversation.get("updated_at") or now_iso(),
                int(usage.get("input_tokens") or 0),
                int(usage.get("output_tokens") or 0),
                int(usage.get("total_tokens") or 0),
                int(estimate.get("output_tokens") or 0),
                int(estimate.get("total_tokens") or usage.get("total_tokens") or 0),
            ),
        )

    async def _row_to_conversation(self, row, include_messages: bool = True) -> dict:
        conn = self.conn
        counted = await (await conn.execute(
            "SELECT response_id FROM counted_response_ids WHERE conversation_id = ?",
            (row["id"],),
        )).fetchall()
        conversation = {
            "id": row["id"],
            "title": row["title"],
            "title_status": row["title_status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "messages": [],
            "usage": {
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "total_tokens": row["total_tokens"],
            },
            "counted_response_ids": [r["response_id"] for r in counted],
        }
        if include_messages:
            message_rows = await (await conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY position ASC",
                (row["id"],),
            )).fetchall()
            for m in message_rows:
                conversation["messages"].append({
                    "id": m["id"],
                    "role": m["role"],
                    "text": m["text"],
                    "input_tokens": m["input_tokens"],
                    "input_tokens_estimated": m["input_tokens_estimated"],
                    "output_tokens": m["output_tokens"],
                    "total_tokens": m["total_tokens"],
                    "settings_version_id": m["settings_version_id"] if "settings_version_id" in m.keys() else None,
                })
        return conversation

    def _summary_row(self, row) -> dict:
        return {
            "id": row["id"],
            "title": row["title"] or "New dialogue",
            "title_status": row["title_status"],
            "updated_at": row["updated_at"],
            "total_tokens": row["total_tokens"],
        }

    async def _message_usage_row(self, message_id: str) -> Optional[dict]:
        if not message_id:
            return None
        row = await (await self.conn.execute(
            "SELECT id, input_tokens, input_tokens_estimated, output_tokens, total_tokens "
            "FROM messages WHERE id = ?",
            (message_id,),
        )).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "input_tokens": row["input_tokens"],
            "input_tokens_estimated": row["input_tokens_estimated"],
            "output_tokens": row["output_tokens"],
            "total_tokens": row["total_tokens"],
        }

    # ------------------------------------------------------------------
    # public async API
    # ------------------------------------------------------------------
    async def ensure_one(self) -> dict:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT 1"
            )).fetchone()
            if not row:
                return self._new_conversation()
            return await self._row_to_conversation(row, include_messages=True)

    async def new(self) -> dict:
        async with self.lock:
            return self._new_conversation()

    async def list(self) -> list[dict]:
        async with self.lock:
            rows = await (await self.conn.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC"
            )).fetchall()
            return [self._summary_row(r) for r in rows]

    async def get(self, conversation_id: str) -> Optional[dict]:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (conversation_id,),
            )).fetchone()
            if not row:
                return None
            return await self._row_to_conversation(row, include_messages=True)

    async def ensure_saved(self, conversation_id: str) -> dict:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (conversation_id,),
            )).fetchone()
            if row:
                return await self._row_to_conversation(row, include_messages=True)
            conversation = self._new_conversation()
            conversation["id"] = conversation_id
            await self._save_conversation(conversation)
            return conversation

    async def delete(self, conversation_id: str) -> bool:
        async with self.lock:
            cur = await self.conn.execute(
                "DELETE FROM conversations WHERE id = ?", (conversation_id,)
            )
            return cur.rowcount > 0

    async def upsert_message(
        self,
        conversation_id: str,
        role: str,
        text: str,
        replace_same_role: bool = True,
        settings_version_id: Optional[str] = None,
    ) -> dict:
        async with self.lock:
            conn = self.conn
            row = await (await conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            )).fetchone()
            if not row:
                conversation = self._new_conversation()
                conversation["id"] = conversation_id
                await self._save_conversation(conversation)

            last = await (await conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY position DESC LIMIT 1",
                (conversation_id,),
            )).fetchone()

            timestamp = now_iso()
            if replace_same_role and last and last["role"] == role:
                message_id = last["id"]
                if settings_version_id:
                    await conn.execute(
                        "UPDATE messages SET text = ?, updated_at = ?, "
                        "settings_version_id = ? WHERE id = ?",
                        (text, timestamp, settings_version_id, message_id),
                    )
                else:
                    await conn.execute(
                        "UPDATE messages SET text = ?, updated_at = ? WHERE id = ?",
                        (text, timestamp, message_id),
                    )
            else:
                message_id = short_id("msg")
                row_max = await (await conn.execute(
                    "SELECT COALESCE(MAX(position), -1) AS m FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                )).fetchone()
                position = row_max["m"] + 1
                await conn.execute(
                    """
                    INSERT INTO messages
                    (id, conversation_id, role, text, input_tokens, input_tokens_estimated,
                     output_tokens, total_tokens, position, created_at, updated_at,
                     settings_version_id)
                    VALUES (?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?)
                    """,
                    (message_id, conversation_id, role, text, position, timestamp, timestamp,
                     settings_version_id),
                )

            await conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (timestamp, conversation_id),
            )

            token_row = await (await conn.execute(
                "SELECT input_tokens, input_tokens_estimated, output_tokens, total_tokens, "
                "settings_version_id FROM messages WHERE id = ?",
                (message_id,),
            )).fetchone()
            return {
                "id": message_id,
                "role": role,
                "text": text,
                "input_tokens": token_row["input_tokens"] if token_row else 0,
                "input_tokens_estimated": token_row["input_tokens_estimated"] if token_row else 0,
                "output_tokens": token_row["output_tokens"] if token_row else 0,
                "total_tokens": token_row["total_tokens"] if token_row else 0,
                "settings_version_id": token_row["settings_version_id"] if token_row else None,
            }

    async def mark_title_loading(self, conversation_id: str) -> None:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT title_status FROM conversations WHERE id = ?",
                (conversation_id,),
            )).fetchone()
            if not row:
                conversation = self._new_conversation()
                conversation["id"] = conversation_id
                conversation["title_status"] = "loading"
                await self._save_conversation(conversation)
            elif row["title_status"] in ("draft", "error"):
                await self.conn.execute(
                    "UPDATE conversations SET title_status = ?, updated_at = ? WHERE id = ?",
                    ("loading", now_iso(), conversation_id),
                )

    async def set_title(self, conversation_id: str, title: str, status: str = "ready") -> dict:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT id FROM conversations WHERE id = ?", (conversation_id,)
            )).fetchone()
            if not row:
                conversation = self._new_conversation()
                conversation["id"] = conversation_id
                conversation["title"] = title
                conversation["title_status"] = status
                await self._save_conversation(conversation)
            else:
                await self.conn.execute(
                    "UPDATE conversations SET title = ?, title_status = ?, updated_at = ? WHERE id = ?",
                    (title, status, now_iso(), conversation_id),
                )
        return {"id": conversation_id, "title": title, "title_status": status}

    async def add_usage(
        self,
        conversation_id: str,
        usage: dict,
        response_id: str = "",
        user_message_id: str = "",
        assistant_message_id: str = "",
    ) -> Optional[dict]:
        async with self.lock:
            conn = self.conn
            row = await (await conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            )).fetchone()
            if not row:
                conversation = self._new_conversation()
                conversation["id"] = conversation_id
                await self._save_conversation(conversation)
                row = await (await conn.execute(
                    "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
                )).fetchone()
            if response_id:
                try:
                    await conn.execute(
                        "INSERT INTO counted_response_ids (conversation_id, response_id) VALUES (?, ?)",
                        (conversation_id, response_id),
                    )
                except sqlite3.IntegrityError:
                    return None

            input_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            total_tokens = int(usage.get("total_tokens") or input_tokens + output_tokens)
            current = {
                "input_tokens": row["input_tokens"] + input_tokens,
                "output_tokens": row["output_tokens"] + output_tokens,
                "total_tokens": row["total_tokens"] + total_tokens,
            }
            await conn.execute(
                """
                UPDATE conversations
                SET input_tokens = ?, output_tokens = ?, total_tokens = ?,
                    estimated_output_tokens = 0, estimated_total_tokens = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    current["input_tokens"],
                    current["output_tokens"],
                    current["total_tokens"],
                    current["total_tokens"],
                    now_iso(),
                    conversation_id,
                ),
            )
            timestamp = now_iso()
            assistant_usage = {}
            if user_message_id and input_tokens:
                await conn.execute(
                    """
                    UPDATE messages
                    SET input_tokens = input_tokens + ?,
                        input_tokens_estimated = 0,
                        total_tokens = total_tokens + ?,
                        updated_at = ?
                    WHERE conversation_id = ? AND id = ?
                    """,
                    (input_tokens, input_tokens, timestamp, conversation_id, user_message_id),
                )
            if assistant_message_id and output_tokens:
                await conn.execute(
                    """
                    UPDATE messages
                    SET input_tokens = input_tokens + ?,
                        input_tokens_estimated = 0,
                        output_tokens = output_tokens + ?,
                        total_tokens = total_tokens + ?,
                        updated_at = ?
                    WHERE conversation_id = ? AND id = ?
                    """,
                    (
                        input_tokens,
                        output_tokens,
                        input_tokens + output_tokens,
                        timestamp,
                        conversation_id,
                        assistant_message_id,
                    ),
                )
                r = await self._message_usage_row(assistant_message_id)
                if r:
                    assistant_usage[assistant_message_id] = r
            return {
                "usage": current,
                "message_usage": assistant_usage,
                "usage_details": extract_usage_details(usage),
            }

    # ------------------------------------------------------------------
    # versioned settings
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_settings(row) -> dict:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "voice": row["voice"],
            "instructions": row["instructions"],
            "temperature": row["temperature"],
            "max_response_output_tokens": row["max_response_output_tokens"],
            "vad_threshold": row["vad_threshold"],
            "vad_silence_ms": row["vad_silence_ms"],
        }

    async def ensure_settings_seed(self, defaults: dict) -> dict:
        """Insert a default settings version if the table is empty.

        Returns the current settings record.
        """
        async with self.lock:
            current = await (await self.conn.execute(
                "SELECT settings_version_id FROM settings_current WHERE singleton = 1"
            )).fetchone()
            if current:
                row = await (await self.conn.execute(
                    "SELECT * FROM settings_versions WHERE id = ?",
                    (current["settings_version_id"],),
                )).fetchone()
                if row:
                    return self._row_to_settings(row)

            version_id = short_id("set")
            await self.conn.execute(
                """
                INSERT INTO settings_versions
                (id, created_at, voice, instructions, temperature,
                 max_response_output_tokens, vad_threshold, vad_silence_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    now_iso(),
                    defaults["voice"],
                    defaults["instructions"],
                    float(defaults["temperature"]),
                    int(defaults["max_response_output_tokens"]),
                    float(defaults["vad_threshold"]),
                    int(defaults["vad_silence_ms"]),
                ),
            )
            await self.conn.execute(
                "INSERT OR REPLACE INTO settings_current (singleton, settings_version_id) "
                "VALUES (1, ?)",
                (version_id,),
            )
            row = await (await self.conn.execute(
                "SELECT * FROM settings_versions WHERE id = ?", (version_id,)
            )).fetchone()
            return self._row_to_settings(row)

    async def get_current_settings(self) -> Optional[dict]:
        async with self.lock:
            current = await (await self.conn.execute(
                "SELECT settings_version_id FROM settings_current WHERE singleton = 1"
            )).fetchone()
            if not current:
                return None
            row = await (await self.conn.execute(
                "SELECT * FROM settings_versions WHERE id = ?",
                (current["settings_version_id"],),
            )).fetchone()
            return self._row_to_settings(row) if row else None

    async def get_settings(self, settings_version_id: str) -> Optional[dict]:
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT * FROM settings_versions WHERE id = ?",
                (settings_version_id,),
            )).fetchone()
            return self._row_to_settings(row) if row else None

    async def list_settings_versions(self) -> list[dict]:
        async with self.lock:
            current = await (await self.conn.execute(
                "SELECT settings_version_id FROM settings_current WHERE singleton = 1"
            )).fetchone()
            current_id = current["settings_version_id"] if current else None
            rows = await (await self.conn.execute(
                "SELECT * FROM settings_versions ORDER BY created_at DESC"
            )).fetchall()
            out = []
            for row in rows:
                record = self._row_to_settings(row)
                record["is_current"] = record["id"] == current_id
                out.append(record)
            return out

    async def create_settings_version(self, fields: dict) -> dict:
        """Insert a new settings version and mark it current."""
        version_id = short_id("set")
        async with self.lock:
            await self.conn.execute(
                """
                INSERT INTO settings_versions
                (id, created_at, voice, instructions, temperature,
                 max_response_output_tokens, vad_threshold, vad_silence_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    now_iso(),
                    fields["voice"],
                    fields["instructions"],
                    float(fields["temperature"]),
                    int(fields["max_response_output_tokens"]),
                    float(fields["vad_threshold"]),
                    int(fields["vad_silence_ms"]),
                ),
            )
            await self.conn.execute(
                "INSERT OR REPLACE INTO settings_current (singleton, settings_version_id) "
                "VALUES (1, ?)",
                (version_id,),
            )
            row = await (await self.conn.execute(
                "SELECT * FROM settings_versions WHERE id = ?", (version_id,)
            )).fetchone()
            return self._row_to_settings(row)

    async def set_current_settings(self, settings_version_id: str) -> Optional[dict]:
        """Mark an existing settings version as the current one."""
        async with self.lock:
            row = await (await self.conn.execute(
                "SELECT * FROM settings_versions WHERE id = ?",
                (settings_version_id,),
            )).fetchone()
            if not row:
                return None
            await self.conn.execute(
                "INSERT OR REPLACE INTO settings_current (singleton, settings_version_id) "
                "VALUES (1, ?)",
                (settings_version_id,),
            )
            return self._row_to_settings(row)

    async def get_settings_for_message(self, message_id: str) -> Optional[dict]:
        async with self.lock:
            row = await (await self.conn.execute(
                """
                SELECT sv.* FROM messages m
                JOIN settings_versions sv ON sv.id = m.settings_version_id
                WHERE m.id = ?
                """,
                (message_id,),
            )).fetchone()
            return self._row_to_settings(row) if row else None

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        """Full-text search across message text (FTS5). Falls back to LIKE."""
        async with self.lock:
            try:
                rows = await (await self.conn.execute(
                    """
                    SELECT m.id, m.conversation_id, m.role, m.text, m.position,
                           c.title AS conversation_title
                    FROM messages_fts f
                    JOIN messages m ON m.rowid = f.rowid
                    JOIN conversations c ON c.id = m.conversation_id
                    WHERE messages_fts MATCH ?
                    ORDER BY rank LIMIT ?
                    """,
                    (query, limit),
                )).fetchall()
            except sqlite3.OperationalError:
                like = f"%{query}%"
                rows = await (await self.conn.execute(
                    """
                    SELECT m.id, m.conversation_id, m.role, m.text, m.position,
                           c.title AS conversation_title
                    FROM messages m
                    JOIN conversations c ON c.id = m.conversation_id
                    WHERE m.text LIKE ?
                    ORDER BY m.updated_at DESC LIMIT ?
                    """,
                    (like, limit),
                )).fetchall()
            return [dict(r) for r in rows]
