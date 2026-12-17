"""Local SQLite session usage meter tracking Live API duration and token counts."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS usage_sessions (
    id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    duration_seconds REAL NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    response_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_started ON usage_sessions(started_at DESC);
"""


def format_token_count(tokens: int) -> str:
    """Format an integer token count compactly (e.g., 850, 14.2k, 1.3M)."""
    count = max(0, int(tokens))
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def format_usage_today_label(today: dict[str, Any] | None) -> str:
    """Format a compact Top Bar usage summary line (e.g. 'Usage today: 3.4 min · 14.2k tok')."""
    if not isinstance(today, dict):
        return "Usage today: 0.0 min · 0 tok"
    duration_sec = float(today.get("duration_seconds") or 0.0)
    total_tokens = int(today.get("total_tokens") or 0)
    minutes = duration_sec / 60.0
    return f"Usage today: {minutes:.1f} min · {format_token_count(total_tokens)} tok"


class UsageTracker:
    """SQLite-backed Gemini Live session usage tracker with 0700/0600 permissions."""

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

    def record_session(
        self,
        *,
        session_id: str,
        model: str,
        started_at: float,
        ended_at: float,
        duration_seconds: float,
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        response_tokens: int = 0,
        thought_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        """Persist or update usage counters for a completed Gemini Live session."""
        dur = max(0.0, float(duration_seconds))
        p_tok = max(0, int(prompt_tokens))
        c_tok = max(0, int(cached_tokens))
        r_tok = max(0, int(response_tokens))
        t_tok = max(0, int(thought_tokens))
        tot_tok = max(0, int(total_tokens))
        if tot_tok == 0 and (p_tok or r_tok or t_tok):
            tot_tok = p_tok + r_tok + t_tok

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO usage_sessions (
                    id, model, started_at, ended_at, duration_seconds,
                    prompt_tokens, cached_tokens, response_tokens, thought_tokens, total_tokens
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(session_id),
                    str(model),
                    float(started_at),
                    float(ended_at),
                    dur,
                    p_tok,
                    c_tok,
                    r_tok,
                    t_tok,
                    tot_tok,
                ),
            )
        os.chmod(self.db_path, 0o600)

    @staticmethod
    def _aggregate_row(row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return {
                "sessions": 0,
                "duration_seconds": 0.0,
                "minutes": 0.0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "response_tokens": 0,
                "thought_tokens": 0,
                "total_tokens": 0,
            }
        duration_sec = float(row["duration_seconds"] or 0.0)
        return {
            "sessions": int(row["sessions"] or 0),
            "duration_seconds": round(duration_sec, 3),
            "minutes": round(duration_sec / 60.0, 2),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "cached_tokens": int(row["cached_tokens"] or 0),
            "response_tokens": int(row["response_tokens"] or 0),
            "thought_tokens": int(row["thought_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
        }

    @staticmethod
    def _session_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "model": str(row["model"]),
            "started_at": float(row["started_at"]),
            "ended_at": float(row["ended_at"]),
            "duration_seconds": round(float(row["duration_seconds"]), 3),
            "prompt_tokens": int(row["prompt_tokens"]),
            "cached_tokens": int(row["cached_tokens"]),
            "response_tokens": int(row["response_tokens"]),
            "thought_tokens": int(row["thought_tokens"]),
            "total_tokens": int(row["total_tokens"]),
        }

    def get_summary(
        self,
        days: int = 30,
        *,
        recent_limit: int = 20,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Aggregate usage for local 'today' and the trailing `days` window plus recent sessions."""
        window_days = max(1, int(days))
        rec_lim = max(1, min(200, int(recent_limit)))
        now_ts = float(time.time() if now is None else now)

        today_start = (
            datetime.fromtimestamp(now_ts)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        period_start = now_ts - (window_days * 86400.0)

        agg_sql = """
            SELECT
                COUNT(*) AS sessions,
                COALESCE(SUM(duration_seconds), 0.0) AS duration_seconds,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(response_tokens), 0) AS response_tokens,
                COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM usage_sessions
            WHERE started_at >= ?
        """

        with self._connect() as conn:
            today_row = conn.execute(agg_sql, (today_start,)).fetchone()
            period_row = conn.execute(agg_sql, (period_start,)).fetchone()
            recent_rows = conn.execute(
                """
                SELECT
                    id, model, started_at, ended_at, duration_seconds,
                    prompt_tokens, cached_tokens, response_tokens, thought_tokens, total_tokens
                FROM usage_sessions
                ORDER BY started_at DESC, rowid DESC
                LIMIT ?
                """,
                (rec_lim,),
            ).fetchall()

        return {
            "today": self._aggregate_row(today_row),
            "period": self._aggregate_row(period_row),
            "days": window_days,
            "recent_sessions": [self._session_row_to_dict(r) for r in recent_rows],
        }

    def clear(self) -> int:
        """Delete all recorded usage rows and return count removed."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM usage_sessions")
            return int(cur.rowcount)
