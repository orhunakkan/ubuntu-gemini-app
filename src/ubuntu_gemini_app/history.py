"""Local SQLite transcript & activity history, copyables parser, and Gemini tool plugin."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
import uuid

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    ended_at REAL,
    summary TEXT NOT NULL DEFAULT '',
    turn_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL, -- 'user' | 'model' | 'tool'
    text TEXT NOT NULL,
    tool_name TEXT,
    tool_summary TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id);
"""

_VALID_ROLES = frozenset({"user", "model", "tool"})

_FENCED_CODE_RE = re.compile(r"```(?:[A-Za-z0-9_.+-]+)?\s*\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_URL_RE = re.compile(r"https?://[^\s<>'\"`\]\)]+")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])(?:~/[^\s'\"`<>),;!?]+|/home/[A-Za-z0-9._-]+(?:/[^\s'\"`<>),;!?]+)*)"
)


def _strip_trailing_punct(value: str) -> str:
    """Trim sentence-ending punctuation from extracted URLs/paths while preserving valid syntax."""
    cleaned = value
    while cleaned and cleaned[-1] in ".,;:!?":
        cleaned = cleaned[:-1]
    while cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1]
    while cleaned.endswith("]") and cleaned.count("]") > cleaned.count("["):
        cleaned = cleaned[:-1]
    return cleaned


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def extract_copyables(text: str) -> dict[str, list[str]]:
    """Extract clickable URLs, code snippets, and local home file paths from text."""
    if not text:
        return {"urls": [], "code": [], "paths": []}

    code_snippets: list[str] = []

    def _collect_fenced(match: re.Match[str]) -> str:
        body = match.group(1).strip()
        if body:
            code_snippets.append(body)
        return " "

    without_fenced = _FENCED_CODE_RE.sub(_collect_fenced, text)

    for m in _INLINE_CODE_RE.finditer(without_fenced):
        snippet = m.group(1).strip()
        if snippet:
            code_snippets.append(snippet)

    urls: list[str] = []
    for m in _URL_RE.finditer(text):
        url = _strip_trailing_punct(m.group(0))
        if url and len(url) > len("http://"):
            urls.append(url)

    # Mask URLs before extracting local paths so URL segments like example.com/home/user don't match
    text_without_urls = _URL_RE.sub(" ", text)
    paths: list[str] = []
    for m in _PATH_RE.finditer(text_without_urls):
        candidate = _strip_trailing_punct(m.group(0))
        if candidate and candidate not in ("~/", "/home"):
            paths.append(candidate)

    return {
        "urls": _dedupe(urls),
        "code": _dedupe(code_snippets),
        "paths": _dedupe(paths),
    }


def _summarize_text(text: str, max_len: int = 80) -> str:
    compact = " ".join((text or "").split())
    if not compact:
        return ""
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3].rstrip() + "..."


class TranscriptStore:
    """SQLite-backed conversation transcript persistence with strict 0700/0600 permissions."""

    def __init__(self, db_path: Path, max_sessions: int = 100) -> None:
        self.db_path = Path(db_path).expanduser()
        self.max_sessions = max(1, int(max_sessions))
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
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @staticmethod
    def _session_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "started_at": float(row["started_at"]),
            "ended_at": float(row["ended_at"]) if row["ended_at"] is not None else None,
            "summary": str(row["summary"] or ""),
            "turn_count": int(row["turn_count"]),
        }

    @staticmethod
    def _turn_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "session_id": str(row["session_id"]),
            "role": str(row["role"]),
            "text": str(row["text"]),
            "tool_name": str(row["tool_name"]) if row["tool_name"] is not None else None,
            "tool_summary": str(row["tool_summary"]) if row["tool_summary"] is not None else None,
            "created_at": float(row["created_at"]),
        }

    def start_session(self) -> str:
        """Create a new transcript session, pruning oldest sessions beyond max_sessions."""
        session_id = uuid.uuid4().hex[:16]
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, started_at, ended_at, summary, turn_count)
                VALUES (?, ?, NULL, '', 0)
                """,
                (session_id, now),
            )
            self._prune_old_sessions(conn)
        os.chmod(self.db_path, 0o600)
        return session_id

    def _prune_old_sessions(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            """
            SELECT id FROM sessions
            ORDER BY started_at DESC, rowid DESC
            LIMIT -1 OFFSET ?
            """,
            (self.max_sessions,),
        ).fetchall()
        if not rows:
            return
        ids = [(str(r["id"]),) for r in rows]
        conn.executemany("DELETE FROM sessions WHERE id = ?", ids)

    def append_turn(
        self,
        session_id: str,
        role: str,
        text: str,
        *,
        tool_name: str | None = None,
        tool_summary: str | None = None,
    ) -> None:
        """Record a user, model, or tool turn inside an existing session."""
        norm_role = role.strip().lower()
        if norm_role not in _VALID_ROLES:
            raise ValueError(f"Invalid turn role '{role}'. Expected one of: user, model, tool.")
        cleaned_text = (text or "").strip()
        if not cleaned_text and norm_role != "tool":
            return
        if not cleaned_text and norm_role == "tool":
            cleaned_text = (tool_summary or tool_name or "tool call").strip()

        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO turns (session_id, role, text, tool_name, tool_summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, norm_role, cleaned_text, tool_name, tool_summary, now),
            )
            conn.execute(
                "UPDATE sessions SET turn_count = turn_count + 1 WHERE id = ?",
                (session_id,),
            )

    def end_session(self, session_id: str, summary: str | None = None) -> None:
        """Finalize a session and auto-generate a summary from its first user turn if omitted."""
        now = time.time()
        with self._connect() as conn:
            final_summary = (summary or "").strip()
            if not final_summary:
                row = conn.execute(
                    """
                    SELECT text FROM turns
                    WHERE session_id = ? AND role = 'user'
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT text FROM turns
                        WHERE session_id = ? AND role = 'model'
                        ORDER BY id ASC
                        LIMIT 1
                        """,
                        (session_id,),
                    ).fetchone()
                if row is not None:
                    final_summary = _summarize_text(str(row["text"]))
                else:
                    final_summary = "Voice session"

            conn.execute(
                """
                UPDATE sessions
                SET ended_at = ?, summary = CASE WHEN ? != '' THEN ? ELSE summary END
                WHERE id = ?
                """,
                (now, final_summary, final_summary, session_id),
            )

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent sessions ordered newest-first."""
        lim = max(1, int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, started_at, ended_at, summary, turn_count
                FROM sessions
                ORDER BY started_at DESC, rowid DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        return [self._session_row_to_dict(r) for r in rows]

    def get_session_turns(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to `limit` most recent turns for `session_id` in chronological order."""
        lim = max(1, int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, role, text, tool_name, tool_summary, created_at
                FROM turns
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, lim),
            ).fetchall()
        return [self._turn_row_to_dict(r) for r in reversed(rows)]

    def get_latest_session_turns(
        self,
        max_turns: int = 12,
        max_chars: int = 4000,
        *,
        session_id: str | None = None,
        include_tools: bool = False,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Load the latest turns from the most recent completed session (or a specific session).

        Returns `(session_id, turns)` ordered chronologically, capped to `max_turns` and `max_chars`.
        """
        lim_turns = max(1, int(max_turns))
        lim_chars = max(1, int(max_chars))
        role_clause = "" if include_tools else "AND role IN ('user', 'model')"

        with self._connect() as conn:
            target_id = session_id
            if not target_id:
                row = conn.execute(
                    """
                    SELECT id FROM sessions
                    WHERE ended_at IS NOT NULL AND turn_count > 0
                    ORDER BY ended_at DESC, started_at DESC, rowid DESC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT id FROM sessions
                        WHERE turn_count > 0
                        ORDER BY started_at DESC, rowid DESC
                        LIMIT 1
                        """
                    ).fetchone()
                if row is None:
                    return None, []
                target_id = str(row["id"])

            rows = conn.execute(
                f"""
                SELECT id, session_id, role, text, tool_name, tool_summary, created_at
                FROM turns
                WHERE session_id = ? {role_clause}
                ORDER BY id DESC
                LIMIT ?
                """,
                (target_id, lim_turns),
            ).fetchall()

        if not rows:
            return target_id, []

        selected_rev: list[dict[str, Any]] = []
        used_chars = 0
        for r in rows:
            turn = self._turn_row_to_dict(r)
            txt = turn["text"]
            remaining = lim_chars - used_chars
            if remaining <= 0:
                break
            if len(txt) <= remaining:
                selected_rev.append(turn)
                used_chars += len(txt)
            else:
                # Include a truncated tail/head if this is the only turn or enough room remains
                if not selected_rev or remaining >= 32:
                    if remaining > 3:
                        turn["text"] = txt[: remaining - 3].rstrip() + "..."
                    else:
                        turn["text"] = txt[:remaining]
                    selected_rev.append(turn)
                    used_chars += len(turn["text"])
                break

        selected_rev.reverse()
        return target_id, selected_rev

    def count_sessions(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM sessions").fetchone()
            return int(row["cnt"]) if row is not None else 0

    def clear(self) -> int:
        """Delete all stored sessions and turns; returns the number of sessions removed."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM turns")
            return int(cur.rowcount)


class HistoryPlugin(ToolPlugin):
    """Exposes recent conversation transcript lookup to the voice agent."""

    name = "history"

    def __init__(self, store: TranscriptStore) -> None:
        self.store = store

    def _get_recent_transcript(
        self,
        sessions: int = 1,
        max_turns: int = 15,
    ) -> dict[str, Any]:
        sess_limit = max(1, min(10, int(sessions)))
        turns_limit = max(1, min(50, int(max_turns)))
        recent = self.store.list_sessions(limit=sess_limit)
        payload_sessions: list[dict[str, Any]] = []
        for sess in recent:
            turns = self.store.get_session_turns(sess["id"], limit=turns_limit)
            payload_sessions.append({**sess, "turns": turns})
        return {
            "status": "ok",
            "count": len(payload_sessions),
            "sessions": payload_sessions,
        }

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="get_recent_transcript",
                description=(
                    "Retrieve recent voice conversation transcripts and tool activity so you can "
                    "answer questions like 'What did we just talk about?' or 'Repeat that link from earlier.'"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "sessions": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 10,
                            "description": "Number of recent sessions to fetch (default 1).",
                        },
                        "max_turns": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "Maximum turns per session to return (default 15).",
                        },
                    },
                },
                handler=self._get_recent_transcript,
                risk_tier=RiskTier.READ,
            )
        ]
