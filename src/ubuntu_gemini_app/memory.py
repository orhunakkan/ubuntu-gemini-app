"""Local SQLite persistent personal memory store and Gemini tool plugin."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    value TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_updated ON memories(updated_at DESC);
"""


def _normalize_key(key: str) -> str:
    return key.strip().lower()


def _normalize_category(category: str | None) -> str:
    cleaned = (category or "general").strip().lower()
    return cleaned or "general"


class MemoryStore:
    """SQLite-backed personal memory persistence with strict 0700/0600 permissions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser()
        self._init_db()

    def _init_db(self) -> None:
        parent = self.db_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
        os.chmod(self.db_path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "key": str(row["key"]),
            "value": str(row["value"]),
            "category": str(row["category"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def remember(
        self,
        key: str,
        value: str,
        category: str = "general",
    ) -> dict[str, Any]:
        """Insert or update a memory keyed by normalized lowercase stripped key."""
        norm_key = _normalize_key(key)
        if not norm_key:
            raise ValueError("Memory key cannot be empty.")
        clean_value = value.strip()
        if not clean_value:
            raise ValueError("Memory value cannot be empty.")
        norm_category = _normalize_category(category)
        now = time.time()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories (key, value, category, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    category = excluded.category,
                    updated_at = excluded.updated_at
                """,
                (norm_key, clean_value, norm_category, now, now),
            )
            row = conn.execute(
                "SELECT id, key, value, category, created_at, updated_at FROM memories WHERE key = ?",
                (norm_key,),
            ).fetchone()
        os.chmod(self.db_path, 0o600)
        assert row is not None
        return self._row_to_dict(row)

    def recall(
        self,
        query: str = "",
        category: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search memories by case-insensitive substring across key, value, and category."""
        clauses: list[str] = []
        params: list[Any] = []

        cleaned_query = (query or "").strip().lower()
        if cleaned_query:
            like_pattern = f"%{cleaned_query}%"
            clauses.append(
                "(LOWER(key) LIKE ? OR LOWER(value) LIKE ? OR LOWER(category) LIKE ?)"
            )
            params.extend([like_pattern, like_pattern, like_pattern])

        if category is not None and category.strip():
            clauses.append("LOWER(category) = ?")
            params.append(category.strip().lower())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, int(limit))
        params.append(lim)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, key, value, category, created_at, updated_at
                FROM memories
                {where_sql}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def forget(self, key: str) -> bool:
        """Delete a memory by exact normalized key (fallback case-insensitive key match)."""
        norm_key = _normalize_key(key)
        if not norm_key:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE key = ?", (norm_key,))
            if cur.rowcount == 0:
                cur = conn.execute("DELETE FROM memories WHERE LOWER(key) = LOWER(?)", (key.strip(),))
            return cur.rowcount > 0

    def clear(self) -> int:
        """Delete all stored memories and return the number of rows removed."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories")
            return int(cur.rowcount)

    def count(self) -> int:
        """Return total number of stored memories."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM memories").fetchone()
            return int(row["cnt"]) if row is not None else 0

    def format_for_prompt(self, max_items: int = 25, max_chars: int = 1500) -> str:
        """Format most recently updated memories as a concise bullet list capped to `max_chars`."""
        items = self.recall(limit=max_items)
        if not items or max_chars <= 0:
            return ""
        lines: list[str] = []
        total_len = 0
        for item in items:
            line = f"- [{item['category']}] {item['key']}: {item['value']}"
            sep_len = 1 if lines else 0
            if total_len + sep_len + len(line) <= max_chars:
                lines.append(line)
                total_len += sep_len + len(line)
            else:
                remaining = max_chars - total_len - sep_len
                if remaining >= 16:
                    lines.append(line[: remaining - 3].rstrip() + "...")
                break
        return "\n".join(lines)


class MemoryPlugin(ToolPlugin):
    """Exposes persistent personal memory CRUD tools to the voice agent."""

    name = "memory"

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def _remember_fact(
        self,
        key: str,
        value: str,
        category: str = "general",
    ) -> dict[str, Any]:
        record = self.store.remember(key=key, value=value, category=category)
        return {"status": "ok", "memory": record}

    def _recall_memories(
        self,
        query: str = "",
        category: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        items = self.store.recall(query=query, category=category, limit=limit)
        return {"status": "ok", "count": len(items), "memories": items}

    def _forget_memory(self, key: str) -> dict[str, Any]:
        deleted = self.store.forget(key)
        return {"status": "ok", "deleted": deleted, "key": _normalize_key(key)}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="remember_fact",
                description=(
                    "Save or update a personal preference, fact, or reminder in local persistent "
                    "memory across voice sessions."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Short unique identifier for the fact (e.g. 'favorite_coffee', 'home_city').",
                        },
                        "value": {
                            "type": "string",
                            "description": "The fact or preference value to remember.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Optional category (e.g. 'preference', 'work', 'personal', 'general').",
                        },
                    },
                    "required": ["key", "value"],
                },
                handler=self._remember_fact,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="recall_memories",
                description=(
                    "Search saved personal memories and preferences by keyword or category."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Optional substring filter matching key, value, or category.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Optional category filter.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "Maximum number of memories to return (default 20).",
                        },
                    },
                },
                handler=self._recall_memories,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="forget_memory",
                description="Delete a saved personal memory by its key when asked to forget it.",
                parameters={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Key of the memory to delete.",
                        }
                    },
                    "required": ["key"],
                },
                handler=self._forget_memory,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
