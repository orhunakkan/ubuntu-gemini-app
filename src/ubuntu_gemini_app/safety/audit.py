"""Structured SQLite tool audit log with automatic secret redaction."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|cookie|credential)"
)
_MAX_STRING_LEN = 500

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tool_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    tool_name TEXT NOT NULL,
    risk_tier TEXT NOT NULL,
    args_json TEXT NOT NULL,
    outcome TEXT NOT NULL, -- 'ok' | 'error' | 'confirmation_required' | 'confirmed' | 'cancelled'
    duration_ms INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON tool_audit(timestamp DESC);
"""


def redact_args(args: Any) -> Any:
    """Recursively redact sensitive keys and truncate oversized string values."""
    if isinstance(args, dict):
        redacted: dict[str, Any] = {}
        for key, value in args.items():
            key_str = str(key)
            if _SENSITIVE_KEY_RE.search(key_str):
                redacted[key_str] = "[REDACTED]"
            else:
                redacted[key_str] = redact_args(value)
        return redacted
    if isinstance(args, (list, tuple)):
        return [redact_args(item) for item in args]
    if isinstance(args, str):
        if len(args) > _MAX_STRING_LEN:
            return args[:_MAX_STRING_LEN] + "…[truncated]"
        return args
    if isinstance(args, (int, float, bool)) or args is None:
        return args
    text = str(args)
    if len(text) > _MAX_STRING_LEN:
        return text[:_MAX_STRING_LEN] + "…[truncated]"
    return text


class AuditLogger:
    """SQLite-backed tool invocation audit logger with 0700/0600 permissions."""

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

    def record(
        self,
        *,
        tool_name: str,
        risk_tier: str | RiskTier,
        args: Any,
        outcome: str,
        duration_ms: int = 0,
        summary: str = "",
        timestamp: float | None = None,
    ) -> int:
        """Persist one redacted tool audit entry and return its row ID."""
        ts = float(time.time() if timestamp is None else timestamp)
        tier_str = risk_tier.value if isinstance(risk_tier, RiskTier) else str(risk_tier)
        redacted = redact_args(args)
        args_json = json.dumps(redacted, default=str, ensure_ascii=False)
        clean_summary = str(summary or "")
        if len(clean_summary) > _MAX_STRING_LEN:
            clean_summary = clean_summary[:_MAX_STRING_LEN] + "…[truncated]"
        dur = max(0, int(duration_ms))

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tool_audit (
                    timestamp, tool_name, risk_tier, args_json, outcome, duration_ms, summary
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, str(tool_name), tier_str, args_json, str(outcome), dur, clean_summary),
            )
            row_id = int(cur.lastrowid or 0)
        os.chmod(self.db_path, 0o600)
        return row_id

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_args = str(row["args_json"] or "{}")
        try:
            parsed_args = json.loads(raw_args)
        except json.JSONDecodeError:
            parsed_args = {}
        return {
            "id": int(row["id"]),
            "timestamp": float(row["timestamp"]),
            "tool_name": str(row["tool_name"]),
            "risk_tier": str(row["risk_tier"]),
            "args": parsed_args,
            "args_json": raw_args,
            "outcome": str(row["outcome"]),
            "duration_ms": int(row["duration_ms"]),
            "summary": str(row["summary"] or ""),
        }

    def query(
        self,
        *,
        limit: int = 50,
        tool_name: str | None = None,
        risk_tier: str | None = None,
        outcome: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query audit records newest-first with optional filters."""
        lim = max(1, min(1000, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if tool_name:
            clauses.append("tool_name = ?")
            params.append(str(tool_name).strip())
        if risk_tier:
            clauses.append("UPPER(risk_tier) = UPPER(?)")
            params.append(str(risk_tier).strip())
        if outcome:
            clauses.append("LOWER(outcome) = LOWER(?)")
            params.append(str(outcome).strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, timestamp, tool_name, risk_tier, args_json, outcome, duration_ms, summary
                FROM tool_audit
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def clear(self) -> int:
        """Delete all audit log rows and return how many were removed."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM tool_audit")
            return int(cur.rowcount)
