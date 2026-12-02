"""Host execution leases and session routing. Core owns business state."""

import json
import re
import secrets
import sqlite3
import time
from uuid import UUID

from .store import ServiceError, TOKEN, bounded_integer, digest, environment, identifier

SCHEMA = """
CREATE TABLE IF NOT EXISTS executor_credentials (
    agent TEXT PRIMARY KEY REFERENCES agents(id), credential TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS executor_grants (
    agent TEXT NOT NULL REFERENCES agents(id), project TEXT NOT NULL, environment TEXT NOT NULL,
    PRIMARY KEY (agent, project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS executor_autodevelop (
    project TEXT NOT NULL, environment TEXT NOT NULL, PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, environment TEXT NOT NULL, task TEXT NOT NULL,
    source_sequence INTEGER NOT NULL REFERENCES events(sequence), trigger TEXT NOT NULL,
    repair TEXT, candidate INTEGER REFERENCES macci_candidates(sequence), preferred_agent TEXT REFERENCES agents(id), agent TEXT REFERENCES agents(id),
    state TEXT NOT NULL DEFAULT 'pending', generation INTEGER NOT NULL DEFAULT 0,
    lease TEXT, expires INTEGER, session TEXT, reason TEXT,
    UNIQUE(project, environment, task, trigger),
    FOREIGN KEY (project, task) REFERENCES tasks(project, id)
);
CREATE TABLE IF NOT EXISTS executor_project_turns (
    project TEXT NOT NULL, environment TEXT NOT NULL, turn INTEGER NOT NULL,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS execution_owners (
    project TEXT NOT NULL, environment TEXT NOT NULL, owner TEXT NOT NULL,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS execution_checks (
    execution INTEGER PRIMARY KEY REFERENCES executions(id),
    head TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS executor_per_task
    ON executions(project, task) WHERE state = 'leased';
CREATE UNIQUE INDEX IF NOT EXISTS executor_per_agent
    ON executions(agent) WHERE state = 'leased';
"""
LEASE_SECONDS = 60
REPAIRABLE = {"pytest-failed", "compile-failed", "frontend-failed"}


def provision(db, agent, enabled):
    agent = identifier(agent)
    if type(enabled) is not bool:
        raise ServiceError(400, "invalid enabled value")
    if not enabled:
        db.execute("DELETE FROM executor_credentials WHERE agent=?", (agent,))
        return {"token": None}
    token = secrets.token_urlsafe(32)
    try:
        db.execute(
            """INSERT INTO executor_credentials VALUES (?, ?)
               ON CONFLICT(agent) DO UPDATE SET credential=excluded.credential""", (agent, digest(token)),
        )
    except sqlite3.IntegrityError as error:
        raise ServiceError(404, "agent registration missing") from error
    return {"token": token}


def allow(db, agent, project, env, enabled):
    scope = identifier(agent), identifier(project), environment(env)
    if type(enabled) is not bool:
        raise ServiceError(400, "invalid enabled value")
    if enabled:
        try:
            db.execute("INSERT OR IGNORE INTO executor_grants VALUES (?, ?, ?)", scope)
        except sqlite3.IntegrityError as error:
            raise ServiceError(404, "agent or application registration missing") from error
    else:
        db.execute("DELETE FROM executor_grants WHERE agent=? AND project=? AND environment=?", scope)
    return {"enabled": enabled}


def automatic(db, project, env, enabled):
    project, env = identifier(project), environment(env)
    if type(enabled) is not bool:
        raise ServiceError(400, "invalid enabled value")
    if enabled:
        if not db.execute("SELECT 1 FROM applications WHERE project=? AND environment=? AND enrolled=1",
                          (project, env)).fetchone():
            raise ServiceError(409, "application is not enrolled")
        db.execute("INSERT OR IGNORE INTO executor_autodevelop VALUES (?, ?)", (project, env))
    else:
        db.execute("DELETE FROM executor_autodevelop WHERE project=? AND environment=?", (project, env))
    return {"enabled": enabled}


def owner_of(db, project, env):
    row = db.execute("SELECT owner FROM execution_owners WHERE project=? AND environment=?",
                     (project, env)).fetchone()
    return row["owner"] if row else None


def handoff(db, project, env, expected, owner):
    project, env = identifier(project), environment(env)
    if expected not in (None, "source", "project") or owner not in ("source", "project"):
        raise ServiceError(400, "invalid development owner")
    scope = project, env
    enrolled = db.execute("SELECT enrolled FROM applications WHERE project=? AND environment=?", scope).fetchone()
    if not enrolled or not enrolled["enrolled"]:
        raise ServiceError(409, "application is not enrolled")
    actual = owner_of(db, *scope)
    if actual == owner:
        return {"owner": owner}
    if actual != expected:
        raise ServiceError(409, "development owner changed")
    busy = db.execute(
        """SELECT 1 FROM executions e LEFT JOIN execution_checks c ON c.execution=e.id
           WHERE e.project=? AND e.environment=? AND (e.state IN ('pending','leased') OR c.delivered=0)
           LIMIT 1""", scope,
    ).fetchone()
    if busy or db.execute(
        "SELECT 1 FROM macci_delivery_slots WHERE project=? AND environment=?", scope,
    ).fetchone():
        raise ServiceError(409, "drain executions and checked commits before handoff")
    db.execute(
        """INSERT INTO execution_owners VALUES (?, ?, ?)
           ON CONFLICT(project, environment) DO UPDATE SET owner=excluded.owner""", (*scope, owner),
    )
    return {"owner": owner}


def from_source(db, principal, source, sequence):
    if owner_of(db, principal.project, principal.environment) == "project":
        return {}
    enabled = db.execute(
        """SELECT 1 FROM executor_autodevelop a JOIN sources s
           ON a.project=s.project AND a.environment=s.environment
           WHERE a.project=? AND a.environment=? AND s.id=? AND s.kind='github'""",
        (principal.project, principal.environment, source),
    ).fetchone()
    if enabled:
        return admit_development(db, principal, sequence)
    return {}


def request_development(db, principal, source_sequence):
    if owner_of(db, principal.project, principal.environment) == "source":
        raise ServiceError(409, "project consumer does not own development admission")
    return admit_development(db, principal, source_sequence)


def admit_development(db, principal, source_sequence):
    sequence = bounded_integer(source_sequence, 2**63 - 1)
    event = db.execute(
        "SELECT task FROM events WHERE sequence=? AND project=? AND environment=?",
        (sequence, principal.project, principal.environment),
    ).fetchone()
    if event is None:
        raise ServiceError(404, "source event is outside this application")
    owner = db.execute(
        "SELECT environment FROM executions WHERE project=? AND task=? AND trigger='development'",
        (principal.project, event["task"]),
    ).fetchone()
    if owner and owner["environment"] != principal.environment:
        raise ServiceError(409, "task already belongs to another scheduling environment")
    db.execute(
        """INSERT OR IGNORE INTO executions (project, environment, task, source_sequence, trigger)
           VALUES (?, ?, ?, ?, 'development')""",
        (principal.project, principal.environment, event["task"], sequence),
    )
    db.execute(
        """UPDATE executions SET source_sequence=? WHERE project=? AND environment=? AND task=?
           AND trigger='development' AND state='pending' AND source_sequence < ?""",
        (sequence, principal.project, principal.environment, event["task"], sequence),
    )
    job = db.execute(
        """SELECT id FROM executions WHERE project=? AND environment=? AND task=? AND trigger='development'""",
        (principal.project, principal.environment, event["task"]),
    ).fetchone()
    return {"execution": job["id"]}


def request_repair(db, receipt, candidate):
    if receipt["state"] != "failure" or receipt["phase"] not in REPAIRABLE:
        return
    key = receipt["project"], receipt["environment"], receipt["task"]
    previous = db.execute(
        """SELECT source_sequence, agent FROM executions WHERE project=? AND environment=? AND task=?
           AND state='completed' AND session IS NOT NULL ORDER BY id DESC LIMIT 1""", key,
    ).fetchone()
    if previous:
        detail = json.dumps({key: receipt[key] for key in (
            "run_id", "pr", "head", "base", "merge", "tree", "phase", "failures",
        )})
        db.execute(
            """INSERT OR IGNORE INTO executions
               (project, environment, task, source_sequence, trigger, repair, candidate, preferred_agent)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, previous["source_sequence"], "repair-" + receipt["run_id"], detail, candidate, previous["agent"]),
        )


def claim(db, principal):
    agent = principal.agent
    config = db.execute(
        """SELECT a.id, a.vendor, a.account, a.model, a.effort, accounts.concurrency
           FROM agents a JOIN accounts ON accounts.id=a.account WHERE a.id=? AND a.enabled=1""",
        (agent,),
    ).fetchone()
    if config is None:
        raise ServiceError(403, "agent is disabled")
    if db.execute("SELECT 1 FROM executions WHERE agent=? AND state='leased'", (agent,)).fetchone():
        return {"assignment": None, "reason": "agent_has_active_or_unfenced_execution"}
    if (db.execute("SELECT COUNT(*) FROM executions WHERE state='leased'").fetchone()[0]
            >= db.execute("SELECT concurrency FROM host").fetchone()[0]):
        return {"assignment": None, "reason": "host_capacity"}
    active_account = db.execute(
        """SELECT COUNT(*) FROM executions e JOIN agents a ON a.id=e.agent
           WHERE e.state='leased' AND a.account=?""", (config["account"],),
    ).fetchone()[0]
    if active_account >= config["concurrency"]:
        return {"assignment": None, "reason": "account_capacity"}
    row = db.execute(
        """SELECT e.*, p.repository, event.document FROM executions e
           JOIN executor_grants g ON g.agent=? AND g.project=e.project AND g.environment=e.environment
           JOIN projects p ON p.id=e.project JOIN events event ON event.sequence=e.source_sequence
           LEFT JOIN executor_project_turns t ON t.project=e.project AND t.environment=e.environment
           WHERE e.state='pending' AND (e.preferred_agent IS NULL OR e.preferred_agent=?)
             AND (e.candidate IS NULL OR EXISTS (SELECT 1 FROM macci_candidates c WHERE c.sequence=e.candidate AND c.current=1))
             AND NOT EXISTS (SELECT 1 FROM executions a WHERE a.project=e.project AND a.task=e.task AND a.state='leased')
           ORDER BY (e.repair IS NULL), COALESCE(t.turn, 0), e.id LIMIT 1""", (agent, agent),
    ).fetchone()
    if row is None:
        return {"assignment": None, "reason": "empty"}
    token = secrets.token_urlsafe(32)
    expires = int(time.time()) + LEASE_SECONDS
    generation = row["generation"] + 1
    previous = db.execute(
        """SELECT session FROM executions WHERE project=? AND environment=? AND task=? AND agent=?
           AND session IS NOT NULL ORDER BY id DESC LIMIT 1""",
        (row["project"], row["environment"], row["task"], agent),
    ).fetchone()
    session = previous["session"] if previous else None
    db.execute(
        """UPDATE executions SET agent=?, lease=?, expires=?, generation=?, session=?, state='leased' WHERE id=?""",
        (agent, digest(token), expires, generation, session, row["id"]),
    )
    db.execute(
        """INSERT INTO executor_project_turns (project, environment, turn)
           VALUES (?, ?, (SELECT COALESCE(MAX(turn), 0) + 1 FROM executor_project_turns))
           ON CONFLICT(project, environment) DO UPDATE SET turn=excluded.turn""",
        (row["project"], row["environment"]),
    )
    assignment = {name: row[name] for name in ("id", "project", "environment", "task", "repository")}
    assignment.update(event=json.loads(row["document"]), repair=json.loads(row["repair"]) if row["repair"] else None,
                      session=session, lease=token, expires=expires, generation=generation,
                      vendor=config["vendor"], model=config["model"], effort=config["effort"])
    return {"assignment": assignment}


def active(db, principal, job, generation, token):
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
        raise ServiceError(409, "invalid execution fence")
    row = db.execute(
        """SELECT e.*, a.enabled, g.agent AS authorized FROM executions e
           JOIN agents a ON a.id=e.agent
           LEFT JOIN executor_grants g ON g.agent=e.agent AND g.project=e.project AND g.environment=e.environment
           LEFT JOIN macci_candidates c ON c.sequence=e.candidate
           WHERE (e.candidate IS NULL OR c.current=1) AND e.id=? AND e.agent=? AND e.generation=? AND e.state='leased'""",
        (job, principal.agent, generation),
    ).fetchone()
    if (not row or row["expires"] <= int(time.time()) or not row["authorized"] or not row["enabled"]
            or not secrets.compare_digest(row["lease"], digest(token))):
        raise ServiceError(409, "execution lease is expired, revoked or superseded")
    return row


def heartbeat(db, principal, job, generation, token, session):
    row = active(db, principal, job, generation, token)
    existing = row["session"]
    if session is not None:
        try:
            session = str(UUID(session))
        except (ValueError, AttributeError, TypeError):
            raise ServiceError(400, "invalid provider session identity") from None
        if existing is not None and existing != session:
            raise ServiceError(409, "provider session differs from the assignment")
    expires = int(time.time()) + LEASE_SECONDS
    db.execute("UPDATE executions SET expires=?, session=? WHERE id=?", (expires, session or existing, job))
    return {"expires": expires}


def finish(db, principal, job, generation, token, outcome):
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    if outcome not in ("completed", "failed"):
        raise ServiceError(400, "invalid execution outcome")
    stored = db.execute("SELECT agent, generation, lease, state FROM executions WHERE id=?", (job,)).fetchone()
    if (stored and stored["agent"] == principal.agent and stored["generation"] == generation and stored["state"] == outcome
            and isinstance(token, str) and TOKEN.fullmatch(token) and stored["lease"]
            and secrets.compare_digest(stored["lease"], digest(token))):
        return {"state": outcome}
    active(db, principal, job, generation, token)
    db.execute("UPDATE executions SET state=?, expires=NULL WHERE id=?", (outcome, job))
    return {"state": outcome}


def stop(db, principal, job, generation, token):
    """Retire a superseded lease after its executor has stopped the child."""
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
        raise ServiceError(409, "invalid execution fence")
    updated = db.execute(
        """UPDATE executions SET state='stopped', expires=NULL
           WHERE id=? AND generation=? AND agent=? AND lease=? AND state IN ('leased', 'stopped')""",
        (job, generation, principal.agent, digest(token)),
    )
    if updated.rowcount != 1:
        raise ServiceError(409, "execution lease has been superseded")
    return {"state": "stopped"}

def checked(db, principal, job, generation, token, head):
    if not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None:
        raise ServiceError(400, "invalid checked Git HEAD")
    finish(db, principal, job, generation, token, "completed")
    db.execute("INSERT OR IGNORE INTO execution_checks (execution, head) VALUES (?, ?)", (job, head))
    if db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] != head:
        raise ServiceError(409, "execution already checked a different Git HEAD")
    return {"head": head}


def pending_checks(db, principal):
    rows = db.execute(
        """SELECT e.id, e.task, c.head AS checked_head FROM execution_checks c
           JOIN executions e ON e.id=c.execution
           JOIN projects p ON p.id=e.project
           WHERE e.project=? AND e.environment=? AND c.delivered=0 AND NOT EXISTS (
               SELECT 1 FROM macci_delivery_slots d JOIN projects owner ON owner.id=d.project
               WHERE owner.repository=p.repository AND d.environment=e.environment
                 AND (d.project!=e.project OR d.task!=e.task)
           )
           ORDER BY e.id LIMIT 50""", (principal.project, principal.environment),
    ).fetchall()
    return {"jobs": [dict(row) for row in rows]}
