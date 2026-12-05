"""Small persistent aiogram FSM storage backed by the bot's SQLite database."""
from __future__ import annotations

import json
from aiogram.fsm.storage.base import BaseStorage, StorageKey


class SQLiteFSMStorage(BaseStorage):
    def __init__(self, connection):
        self.db = connection
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS fsm_storage (
                storage_key TEXT PRIMARY KEY,
                state TEXT,
                data TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        self.db.commit()

    @staticmethod
    def _key(key: StorageKey) -> str:
        return json.dumps({
            "bot_id": key.bot_id,
            "chat_id": key.chat_id,
            "user_id": key.user_id,
            "thread_id": getattr(key, "thread_id", None),
            "business_connection_id": getattr(key, "business_connection_id", None),
            "is_guest": getattr(key, "is_guest", False),
            "destiny": getattr(key, "destiny", "default"),
        }, sort_keys=True, separators=(",", ":"))

    async def set_state(self, key: StorageKey, state=None) -> None:
        value = state.state if hasattr(state, "state") else state
        self.db.execute(
            "INSERT INTO fsm_storage(storage_key,state,data,updated_at) VALUES(?,?, '{}',CURRENT_TIMESTAMP) "
            "ON CONFLICT(storage_key) DO UPDATE SET state=excluded.state,updated_at=CURRENT_TIMESTAMP",
            (self._key(key), value),
        )
        self.db.commit()

    async def get_state(self, key: StorageKey):
        row = self.db.execute("SELECT state FROM fsm_storage WHERE storage_key=?", (self._key(key),)).fetchone()
        return row[0] if row else None

    async def set_data(self, key: StorageKey, data: dict) -> None:
        payload = json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"), default=str)
        self.db.execute(
            "INSERT INTO fsm_storage(storage_key,state,data,updated_at) VALUES(?,NULL,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(storage_key) DO UPDATE SET data=excluded.data,updated_at=CURRENT_TIMESTAMP",
            (self._key(key), payload),
        )
        self.db.commit()

    async def get_data(self, key: StorageKey) -> dict:
        row = self.db.execute("SELECT data FROM fsm_storage WHERE storage_key=?", (self._key(key),)).fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row[0] or "{}")
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    async def close(self) -> None:
        # The SQLite connection is shared with the app and closed by main.py.
        return None
