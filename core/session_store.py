"""
Keeps each browser session's live DB engine, discovered schema, chat history
and last query result in memory server-side (Section 12: Conversational
Follow-Up Queries needs the AI to remember what was asked before).

This is intentionally simple (a process-wide dict keyed by session id) which
is correct for a single local user running this on localhost, as requested.
It is NOT safe as-is for a multi-user public deployment -- see README.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from sqlalchemy.engine import Engine

from core import db_connector
from core.db_connector import SchemaInfo

_lock = threading.Lock()
_sessions: dict[str, "SessionState"] = {}


@dataclass
class SessionState:
    engine: Engine | None = None
    schema: SchemaInfo | None = None
    conversation_id: int | None = None
    connection_id: int | None = None
    last_sql: str = ""
    last_result: dict | None = None
    last_question: str = ""
    connection_key: str | None = None
    connection_label: str = ""
    db_type: str = ""
    user_id: int | None = None
    sqlite_path: str = ""          # an ad-hoc SQLite connection's file (so it can be saved and shared later)


def get(session_id: str) -> SessionState:
    with _lock:
        if session_id not in _sessions:
            _sessions[session_id] = SessionState()
        return _sessions[session_id]


def peek(session_id: str) -> SessionState | None:
    """The session's state if it exists (never creates one)."""
    with _lock:
        return _sessions.get(session_id)


def replace_engine(state: SessionState, engine: Engine | None) -> Engine | None:
    with _lock:
        old = state.engine
        state.engine = engine
    if old is not None and old is not engine:
        db_connector.dispose_engine(old)
    return old


def reset(session_id: str):
    with _lock:
        state = _sessions.pop(session_id, None)
    if state is not None and state.engine is not None:
        db_connector.dispose_engine(state.engine)


def release_connection(user_id: int, connection_id: int) -> int:
    released = []
    with _lock:
        for state in _sessions.values():
            if state.user_id == user_id and state.connection_id == connection_id and state.engine is not None:
                released.append(state.engine)
                state.engine = None
                state.schema = None
                state.connection_id = None
                state.connection_key = None
                state.connection_label = ""
                state.db_type = ""
                state.conversation_id = None
                state.last_sql = ""
                state.last_result = None
                state.last_question = ""
    for engine in released:
        db_connector.dispose_engine(engine)
    return len(released)
