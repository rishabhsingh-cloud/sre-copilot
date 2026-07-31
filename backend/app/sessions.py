"""In-memory conversation store for the chat endpoint.

Keyed by session_id -> the full Anthropic `messages` list (user/assistant/tool
turns). In-memory only: sessions are lost on a backend restart. The frontend keeps
its own display transcript in localStorage, so the chat still renders after a
restart — the agent just starts fresh (no prior context) on the next turn. Swap
this module for Redis/DynamoDB to make agent memory survive restarts too.
"""
from __future__ import annotations

import threading
import uuid
from typing import Any

_LOCK = threading.Lock()
_SESSIONS: dict[str, list[dict[str, Any]]] = {}
# our frontend session id -> Claude Agent SDK session id (for `resume` memory)
_SDK: dict[str, str] = {}


def sdk_session(session_id: str) -> str | None:
    with _LOCK:
        return _SDK.get(session_id)


def set_sdk_session(session_id: str, sdk_id: str) -> None:
    with _LOCK:
        _SDK[session_id] = sdk_id

# Cap stored messages so a long-lived session can't grow unbounded.
_MAX_MESSAGES = 40


def new_id() -> str:
    return uuid.uuid4().hex


def history(session_id: str) -> list[dict[str, Any]]:
    with _LOCK:
        return list(_SESSIONS.get(session_id, []))


def _trim(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the tail under the cap WITHOUT splitting a tool_use/tool_result pair.

    A naive slice can start the list on an orphaned tool_result (assistant's
    tool_use scrolled off) or a dangling assistant tool_use, which the Messages
    API rejects. So we cut only at a clean boundary: a user turn whose content is
    a plain string (a real question, not tool_result blocks)."""
    if len(messages) <= _MAX_MESSAGES:
        return messages
    tail = messages[-_MAX_MESSAGES:]
    for i, m in enumerate(tail):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            return tail[i:]
    return messages  # no clean cut found — keep full rather than corrupt the list


def save(session_id: str, messages: list[dict[str, Any]]) -> None:
    with _LOCK:
        _SESSIONS[session_id] = _trim(messages)


def reset(session_id: str) -> None:
    with _LOCK:
        _SESSIONS.pop(session_id, None)
        _SDK.pop(session_id, None)
