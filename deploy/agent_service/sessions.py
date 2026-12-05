"""Session index and checkpoint archive (W04-B backend).

The provider CLI already persists its native sessions; this module keeps the
project-scoped index that survives context compression, quota exhaustion,
restarts and cross-agent takeover. Records carry only sanitized public
metadata (session id, task/PR/SHA evidence, bounded checkpoint summaries) —
never credentials, private messages or provider internals.
"""
from __future__ import annotations

import json
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_index (
    execution INTEGER PRIMARY KEY REFERENCES executions(id),
    session TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER,
    outcome TEXT, checkpoint TEXT, summary TEXT,
    agent TEXT, head TEXT
);
CREATE TABLE IF NOT EXISTS session_messages (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    execution INTEGER NOT NULL REFERENCES executions(id),
    at INTEGER NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL,
    summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_checkpoints (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    execution INTEGER NOT NULL REFERENCES executions(id),
    at INTEGER NOT NULL, stage TEXT NOT NULL, summary TEXT NOT NULL,
    head TEXT
);
"""
STAGES = ("claimed", "turn_started", "self_check", "repair", "ready", "finished")
MAX_SUMMARY = 2000
MESSAGE_ROLES = ("agent", "system", "tool")
MESSAGE_KINDS = ("reply", "prompt", "action", "result", "note")
MAX_MESSAGE = 400
SECRET_PATTERNS = (
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?i)(password|secret|token)\s*[=:]\s*\S{8,}"),
)


def redact(text):
    """Public summaries never carry credential-shaped values."""
    cleaned = str(text or "")
    for pattern in SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    return cleaned[:MAX_MESSAGE]


class SessionsError(RuntimeError):
    pass


def upsert_session(db, execution, session, agent, head=None):
    if not isinstance(execution, int) or execution <= 0:
        raise SessionsError("invalid execution id")
    if not isinstance(session, str):
        raise SessionsError("invalid session id")
    # An empty session is the pre-CLI state; the provider session id arrives
    # with the first heartbeat and replaces it.
    session = session.strip()[:200]
    now = int(time.time())
    db.execute(
        """INSERT INTO session_index (execution, session, started, outcome, agent, head)
           VALUES (?, ?, ?, NULL, ?, ?)
           ON CONFLICT(execution) DO UPDATE SET session=excluded.session,
           agent=excluded.agent, head=excluded.head,
           ended=NULL, outcome=NULL, summary=NULL, checkpoint=NULL""",
        (execution, session, now, agent, head),
    )
    return {"execution": execution, "session": session}


def message(db, execution, role, kind, summary):
    """One public message/reply/tool-action summary with a monotonic cursor."""
    if not isinstance(execution, int) or execution <= 0:
        raise SessionsError("invalid execution id")
    if role not in MESSAGE_ROLES or kind not in MESSAGE_KINDS:
        raise SessionsError("unknown message role or kind")
    db.execute(
        "INSERT INTO session_messages (execution, at, role, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (execution, int(time.time()), role, kind, redact(summary)),
    )
    row = db.execute("SELECT MAX(sequence) AS cursor FROM session_messages WHERE execution=?",
                     (execution,)).fetchone()
    return {"execution": execution, "cursor": int(row["cursor"] or 0)}


def messages(db, execution, after=0, limit=50):
    after = int(after or 0)
    limit = max(1, min(int(limit or 50), 200))
    rows = db.execute(
        """SELECT sequence, at, role, kind, summary FROM session_messages
           WHERE execution=? AND sequence>? ORDER BY sequence LIMIT ?""",
        (execution, after, limit)).fetchall()
    return {"messages": [dict(row) for row in rows],
            "cursor": max((row["sequence"] for row in rows), default=after)}


def checkpoint(db, execution, stage, summary, head=None):
    if stage not in STAGES:
        raise SessionsError("unknown checkpoint stage")
    summary = str(summary or "")[:MAX_SUMMARY]
    db.execute(
        "INSERT INTO session_checkpoints (execution, at, stage, summary, head) VALUES (?, ?, ?, ?, ?)",
        (execution, int(time.time()), stage, summary, head),
    )
    db.execute("UPDATE session_index SET checkpoint=? WHERE execution=?", (stage, execution))
    return {"execution": execution, "stage": stage, "at": int(time.time())}


def finish_session(db, execution, outcome, summary=""):
    if outcome not in ("completed", "failed", "stopped", "stop_loss"):
        raise SessionsError("unknown session outcome")
    db.execute(
        "UPDATE session_index SET ended=?, outcome=?, summary=? WHERE execution=?",
        (int(time.time()), outcome, str(summary or "")[:MAX_SUMMARY], execution),
    )
    return {"execution": execution, "outcome": outcome}


def activity(db, principal):
    rows = db.execute(
        """SELECT s.execution, s.session, s.started, s.ended, s.outcome, s.checkpoint,
                  s.summary, s.agent, s.head, e.task, e.state
           FROM session_index s JOIN executions e ON e.id = s.execution
           WHERE e.project=? AND e.environment=? ORDER BY s.execution DESC LIMIT 50""",
        (principal.project, principal.environment),
    ).fetchall()
    result = []
    for row in rows:
        checkpoints = db.execute(
            """SELECT at, stage, summary, head FROM session_checkpoints
               WHERE execution=? ORDER BY sequence""", (row["execution"],),
        ).fetchall()
        result.append({**dict(row), "checkpoints": [dict(item) for item in checkpoints]})
    return result


def takeover_summary(db, principal, execution):
    """What a new agent/session needs to resume one execution."""
    row = db.execute(
        """SELECT s.session, s.checkpoint, s.summary, s.head, e.task, e.state
           FROM session_index s JOIN executions e ON e.id = s.execution
           WHERE s.execution=? AND e.project=? AND e.environment=?""",
        (execution, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise SessionsError("session not found in this project")
    checkpoints = db.execute(
        """SELECT at, stage, summary, head FROM session_checkpoints
           WHERE execution=? ORDER BY sequence DESC LIMIT 5""", (execution,),
    ).fetchall()
    recent = messages(db, execution, after=0, limit=8)
    return {**dict(row), "recent_checkpoints": [dict(item) for item in checkpoints],
            "recent_messages": recent["messages"], "cursor": recent["cursor"]}


def _active():
    try:
        from .execution import active
    except ImportError:
        from deploy.agent_service.execution import active
    return active


def record_remote(db, principal, job, generation, lease, session):
    """Executor-scope: fence-validated session index update."""
    _active()(db, principal, job, generation, lease)
    return upsert_session(db, job, session, principal.agent)


def checkpoint_remote(db, principal, job, generation, lease, stage, summary):
    _active()(db, principal, job, generation, lease)
    return checkpoint(db, job, stage, summary)


def message_remote(db, principal, job, generation, lease, role, kind, summary):
    _active()(db, principal, job, generation, lease)
    return message(db, job, role, kind, summary)


def messages_remote(db, principal, execution, after, limit):
    return messages(db, execution, after=after, limit=limit)


def finish_remote(db, principal, job, generation, lease, outcome, summary):
    _active()(db, principal, job, generation, lease)
    return finish_session(db, job, outcome if outcome in ("completed", "failed", "stopped", "stop_loss") else "failed", summary)
