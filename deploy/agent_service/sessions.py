"""Session index and checkpoint archive (W04-B backend).

The provider CLI already persists its native sessions; this module keeps the
project-scoped index that survives context compression, quota exhaustion,
restarts and cross-agent takeover. Records carry only sanitized public
metadata (session id, task/PR/SHA evidence, bounded checkpoint summaries) —
never credentials, private messages or provider internals.
"""
from __future__ import annotations

import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_index (
    execution INTEGER PRIMARY KEY REFERENCES executions(id),
    session TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER,
    outcome TEXT, checkpoint TEXT, summary TEXT,
    agent TEXT, head TEXT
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
    return {**dict(row), "recent_checkpoints": [dict(item) for item in checkpoints]}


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


def finish_remote(db, principal, job, generation, lease, outcome, summary):
    _active()(db, principal, job, generation, lease)
    return finish_session(db, job, outcome if outcome in ("completed", "failed", "stopped", "stop_loss") else "failed", summary)
