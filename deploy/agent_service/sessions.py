"""Session index and checkpoint archive (W04-B backend).

The provider CLI already persists its native sessions; this module keeps the
project-scoped index that survives context compression, quota exhaustion,
restarts and cross-agent takeover. Records carry only sanitized public
metadata (session id, task/PR/SHA evidence, bounded checkpoint summaries) —
never credentials, private messages or provider internals.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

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
    summary TEXT NOT NULL,
    event_id TEXT,
    head TEXT, pull INTEGER, receipt TEXT,
    project TEXT, environment TEXT, task TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS session_messages_event_unique
    ON session_messages(execution, event_id) WHERE event_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS session_checkpoints (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    execution INTEGER NOT NULL REFERENCES executions(id),
    at INTEGER NOT NULL, stage TEXT NOT NULL, summary TEXT NOT NULL,
    head TEXT, workspace TEXT, next_action TEXT, external_wait TEXT,
    side_effects TEXT, acceptance TEXT
);
"""
STAGES = ("claimed", "turn_started", "self_check", "repair", "ready", "finished")
HEAD = re.compile(r"[0-9a-f]{40}\Z")
MAX_EVENTS_PER_EXECUTION = 5000
EVENT_RETENTION_SECONDS = 30 * 24 * 3600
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


def message(db, execution, role, kind, summary, *, event_id=None, head=None, pull=None, receipt=None):
    """One append-only public event with a monotonic cursor.

    ``event_id`` makes retries idempotent: a duplicate key inserts nothing and
    the current cursor is returned."""
    if not isinstance(execution, int) or execution <= 0:
        raise SessionsError("invalid execution id")
    if role not in MESSAGE_ROLES or kind not in MESSAGE_KINDS:
        raise SessionsError("unknown message role or kind")
    if event_id is not None and (not isinstance(event_id, str) or not event_id or len(event_id) > 120):
        raise SessionsError("invalid event id")
    if head is not None and (not isinstance(head, str) or not HEAD.fullmatch(head)):
        raise SessionsError("invalid event head")
    if pull is not None and (type(pull) is not int or pull <= 0):
        raise SessionsError("invalid event pull")
    if receipt is not None and (not isinstance(receipt, str) or len(receipt) > 120):
        raise SessionsError("invalid event receipt")
    owner = db.execute("SELECT project, environment, task FROM executions WHERE id=?",
                       (execution,)).fetchone()
    project, environment, task = ((owner["project"], owner["environment"], owner["task"])
                                  if owner else (None, None, None))
    db.execute(
        "INSERT OR IGNORE INTO session_messages"
        " (execution, at, role, kind, summary, event_id, head, pull, receipt,"
        " project, environment, task) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (execution, int(time.time()), role, kind, redact(summary),
         event_id, head, pull, receipt, project, environment, task),
    )
    row = db.execute("SELECT MAX(sequence) AS cursor FROM session_messages WHERE execution=?",
                     (execution,)).fetchone()
    return {"execution": execution, "cursor": int(row["cursor"] or 0)}


def messages(db, execution, after=0, limit=50):
    after = int(after or 0)
    limit = max(1, min(int(limit or 50), 200))
    rows = db.execute(
        """SELECT sequence, at, role, kind, summary, event_id, head, pull, receipt,
                  project, environment, task
           FROM session_messages
           WHERE execution=? AND sequence>? ORDER BY sequence LIMIT ?""",
        (execution, after, limit)).fetchall()
    return {"messages": [dict(row) for row in rows],
            "cursor": max((row["sequence"] for row in rows), default=after)}


MESSAGE_ALTERS = (
    "ALTER TABLE session_messages ADD COLUMN project TEXT",
    "ALTER TABLE session_messages ADD COLUMN environment TEXT",
    "ALTER TABLE session_messages ADD COLUMN task TEXT",
)
CHECKPOINT_ALTERS = (
    "ALTER TABLE session_checkpoints ADD COLUMN workspace TEXT",
    "ALTER TABLE session_checkpoints ADD COLUMN next_action TEXT",
    "ALTER TABLE session_checkpoints ADD COLUMN external_wait TEXT",
    "ALTER TABLE session_checkpoints ADD COLUMN side_effects TEXT",
    "ALTER TABLE session_checkpoints ADD COLUMN acceptance TEXT",
)
_SCHEMA_READY = False


def ensure_schema(db):
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    for statement in MESSAGE_ALTERS + CHECKPOINT_ALTERS:
        try:
            db.execute(statement)
        except Exception:
            pass
    db.commit()
    _SCHEMA_READY = True


def checkpoint(db, execution, stage, summary, head=None, *, workspace=None,
               next_action=None, external_wait=None, side_effects=None, acceptance=None):
    if stage not in STAGES:
        raise SessionsError("unknown checkpoint stage")
    ensure_schema(db)
    summary = str(summary or "")[:MAX_SUMMARY]
    bounded = lambda value, limit=MAX_SUMMARY: (None if value is None else str(value)[:limit])
    db.execute(
        "INSERT INTO session_checkpoints"
        " (execution, at, stage, summary, head, workspace, next_action, external_wait,"
        " side_effects, acceptance) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (execution, int(time.time()), stage, summary, head,
         bounded(workspace), bounded(next_action), bounded(external_wait),
         bounded(side_effects), bounded(acceptance)),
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
            """SELECT at, stage, summary, head, workspace, next_action, external_wait,
                      side_effects, acceptance FROM session_checkpoints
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
        """SELECT at, stage, summary, head, workspace, next_action, external_wait,
                  side_effects, acceptance FROM session_checkpoints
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


def checkpoint_remote(db, principal, job, generation, lease, stage, summary,
                      workspace=None, next_action=None, external_wait=None,
                      side_effects=None, acceptance=None):
    _active()(db, principal, job, generation, lease)
    return checkpoint(db, job, stage, summary, workspace=workspace,
                      next_action=next_action, external_wait=external_wait,
                      side_effects=side_effects, acceptance=acceptance)


def message_remote(db, principal, job, generation, lease, role, kind, summary):
    _active()(db, principal, job, generation, lease)
    return message(db, job, role, kind, summary)


def messages_remote(db, principal, execution, after, limit):
    return messages(db, execution, after=after, limit=limit)


def takeover_verify_remote(db, principal, execution, current_head):
    return takeover_verify(db, principal, execution, current_head=current_head or None)


def finish_remote(db, principal, job, generation, lease, outcome, summary):
    _active()(db, principal, job, generation, lease)
    return finish_session(db, job, outcome if outcome in ("completed", "failed", "stopped", "stop_loss") else "failed", summary)


def purge_events(db, *, now=None, retention=EVENT_RETENTION_SECONDS, per_execution=MAX_EVENTS_PER_EXECUTION):
    """Bound event capacity: age-based retention plus a per-execution cap."""
    now = int(now if now is not None else time.time())
    db.execute("DELETE FROM session_messages WHERE at < ?", (now - retention,))
    db.execute(
        """DELETE FROM session_messages WHERE sequence IN (
             SELECT sequence FROM session_messages m2
             WHERE m2.execution = session_messages.execution
             ORDER BY sequence DESC LIMIT -1 OFFSET ?)""",
        (per_execution,))
    db.commit()
    return {"purged": True}


def event_spool_path(directory, execution):
    """Persistent buffer for events that could not reach the service."""
    safe = "".join(ch for ch in str(execution) if ch.isdigit()) or "0"
    return Path(directory) / f"session-events-{safe}.spool"


def spool_event(directory, execution, payload, *, limit=200):
    """Append one failed event to a bounded local spool (never grows forever)."""
    path = event_spool_path(directory, execution)
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    except OSError:
        lines = []
    lines.append(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    path.write_text("\n".join(lines[-limit:]) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def take_spooled_events(directory, execution):
    """Read and clear the spool atomically enough for one retry pass."""
    path = event_spool_path(directory, execution)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        path.unlink()
    except OSError:
        pass
    events = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def takeover_verify(db, principal, execution, current_head=None):
    """Pre-takeover checks: old lease state, recorded head drift and the
    receipt state. A takeover proceeds only on verified facts; anything
    unknown is reported as not ready, never assumed."""
    row = db.execute(
        """SELECT s.execution, s.session, s.checkpoint, s.head AS recorded_head,
                  e.state, e.task, e.project, e.environment, e.generation
           FROM session_index s JOIN executions e ON e.id = s.execution
           WHERE s.execution=? AND e.project=? AND e.environment=?""",
        (execution, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise SessionsError("session not found in this project")
    now = int(time.time())
    lease = db.execute(
        "SELECT state, expires, generation FROM executions WHERE id=?", (execution,),
    ).fetchone()
    lease_active = bool(lease and lease["state"] == "leased" and (lease["expires"] or 0) > now)
    head = row["recorded_head"]
    drift = None
    if current_head is not None:
        if not HEAD.fullmatch(str(current_head)):
            raise SessionsError("invalid current head")
        drift = head is not None and current_head != head
    candidate = db.execute(
        """SELECT c.head, c.base, c.merge FROM macci_candidates c
           JOIN executions e ON e.candidate = c.sequence WHERE e.id=?""",
        (execution,),
    ).fetchone()
    receipt_state = None
    if candidate is not None:
        document = db.execute(
            """SELECT document FROM macci_results WHERE candidate=?
               ORDER BY sequence DESC LIMIT 1""", (candidate and db.execute(
                   "SELECT candidate FROM executions WHERE id=?", (execution,)).fetchone()["candidate"],)).fetchone()
        state = None
        if document is not None:
            try:
                state = json.loads(document["document"]).get("state")
            except (ValueError, TypeError):
                state = None
        receipt_state = {"head": candidate["head"], "base": candidate["base"],
                         "merge": candidate["merge"], "state": state}
    ready = not lease_active and drift is not True
    reason = ""
    if lease_active:
        reason = "an active lease must be stopped before takeover"
    elif drift is True:
        reason = "recorded head differs from the current checkout"
    return {"execution": execution, "ready": ready, "reason": reason,
            "session": row["session"], "recorded_head": head,
            "current_head": current_head, "drift": drift,
            "lease": {"state": lease["state"] if lease else None,
                      "expires": lease["expires"] if lease else None,
                      "active": lease_active},
            "receipt": receipt_state, "checkpoint": row["checkpoint"]}
