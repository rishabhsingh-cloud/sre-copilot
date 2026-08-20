"""Durable conversation store for the chat endpoint (SQLite).

Persists two things so they survive a backend restart:
  * the `session_id -> Claude Agent SDK session id` map (for `resume` memory), and
  * the full transcript (user turns + assistant text/diagnosis) so past chats can be
    listed and re-opened from any browser.

The DB lives OUTSIDE the repo tree (default `~/.sre-copilot/sessions.db`, override with
`SRE_SESSIONS_DB`) so the CI rsync/`--delete` never wipes it. One SQLite file, no extra
infra. A connection is opened per call (WAL + busy_timeout) — fine for this low volume.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DB_PATH = Path(os.getenv("SRE_SESSIONS_DB", os.path.expanduser("~/.sre-copilot/sessions.db")))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(_DB_PATH, timeout=10, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def _init() -> None:
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS sessions (
            session_id     TEXT PRIMARY KEY,
            sdk_session_id TEXT,
            title          TEXT,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role       TEXT NOT NULL,            -- 'user' | 'assistant'
            kind       TEXT NOT NULL,            -- 'text' | 'diagnosis'
            content    TEXT NOT NULL,            -- text, or JSON for a diagnosis
            created_at TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, id)")


_init()


def new_id() -> str:
    return uuid.uuid4().hex


def ensure_session(session_id: str, title: str = "") -> None:
    """Create the session row if new (first turn sets the title from the question)."""
    now = _now()
    t = (title.strip()[:120] or "New chat")
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO sessions(session_id,title,created_at,updated_at) VALUES(?,?,?,?)",
            (session_id, t, now, now))


def sdk_session(session_id: str) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT sdk_session_id FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        return row["sdk_session_id"] if row else None


def set_sdk_session(session_id: str, sdk_id: str) -> None:
    with _conn() as c:
        c.execute("UPDATE sessions SET sdk_session_id=?, updated_at=? WHERE session_id=?",
                  (sdk_id, _now(), session_id))


def record_message(session_id: str, role: str, kind: str, content: Any) -> None:
    payload = content if isinstance(content, str) else json.dumps(content, default=str)
    with _conn() as c:
        c.execute("INSERT INTO messages(session_id,role,kind,content,created_at) VALUES(?,?,?,?,?)",
                  (session_id, role, kind, payload, _now()))
        c.execute("UPDATE sessions SET updated_at=? WHERE session_id=?", (_now(), session_id))


def list_sessions(limit: int = 200) -> list[dict[str, Any]]:
    """Past conversations, most-recent first, with a message count (for a chat list)."""
    with _conn() as c:
        rows = c.execute(
            """SELECT s.session_id, s.title, s.created_at, s.updated_at,
                      (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.session_id) AS messages
               FROM sessions s ORDER BY s.updated_at DESC LIMIT ?""", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_transcript(session_id: str) -> list[dict[str, Any]]:
    """Re-openable transcript in the frontend's message shape."""
    with _conn() as c:
        rows = c.execute(
            "SELECT role, kind, content FROM messages WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        if r["role"] == "user":
            out.append({"role": "user", "text": r["content"]})
        elif r["kind"] == "diagnosis":
            out.append({"role": "assistant", "kind": "diagnosis", "diagnosis": json.loads(r["content"])})
        elif r["kind"] == "report":
            out.append({"role": "assistant", "kind": "report", "report": json.loads(r["content"])})
        else:
            out.append({"role": "assistant", "kind": "text", "text": r["content"]})
    return out


def reset(session_id: str) -> None:
    """Drop a conversation entirely (removes it from history)."""
    with _conn() as c:
        c.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
        c.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
