"""Host execution leases and session routing. Core owns business state."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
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
    ownership_generation INTEGER NOT NULL DEFAULT 0,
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
CREATE TABLE IF NOT EXISTS execution_guards (
    execution INTEGER PRIMARY KEY REFERENCES executions(id),
    generation INTEGER NOT NULL, path TEXT NOT NULL, inode INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_retry_counts (
    execution INTEGER PRIMARY KEY REFERENCES executions(id), count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS executor_presence (
    agent TEXT PRIMARY KEY REFERENCES agents(id), seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS executor_account_cooldowns (
    account TEXT PRIMARY KEY REFERENCES accounts(id), until_epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS executor_account_quota (
    account TEXT PRIMARY KEY REFERENCES accounts(id), observed INTEGER NOT NULL, windows TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_activity (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, execution INTEGER NOT NULL REFERENCES executions(id),
    stage TEXT NOT NULL, timestamp INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_priority (
    execution INTEGER PRIMARY KEY REFERENCES executions(id), priority INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_handoffs (
    execution INTEGER NOT NULL REFERENCES executions(id),
    agent TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY (execution, agent)
);
CREATE TABLE IF NOT EXISTS execution_checks (
    execution INTEGER PRIMARY KEY REFERENCES executions(id),
    head TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scheduler_policy (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    parallel_enabled INTEGER NOT NULL DEFAULT 1,
    max_parallel INTEGER NOT NULL DEFAULT 3,
    quota_skip INTEGER NOT NULL DEFAULT 1,
    auto_recover INTEGER NOT NULL DEFAULT 1,
    reassign_on_recovery_failure INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS executor_per_task
    ON executions(project, task) WHERE state = 'leased';
CREATE UNIQUE INDEX IF NOT EXISTS executor_per_agent
    ON executions(agent) WHERE state = 'leased';
"""
LEASE_SECONDS = 60
MAX_INTERRUPTION_ATTEMPTS = 3
QUOTA_BACKOFF_SECONDS = 900
QUOTA_MIN_BACKOFF_SECONDS = 60
QUOTA_MAX_BACKOFF_SECONDS = 6 * 3600


def _known_quota_reset(db, account, now):
    """Earliest provider reset that can actually end the exhausted window."""
    row = db.execute("SELECT windows FROM executor_account_quota WHERE account=?", (account,)).fetchone()
    if row is None or not row["windows"]:
        return None
    try:
        windows = json.loads(row["windows"])
    except (TypeError, ValueError):
        return None
    if not isinstance(windows, list):
        return None
    resets = [item.get("resets_at") for item in windows
              if isinstance(item, dict) and type(item.get("used_percent")) in (int, float)
              and item["used_percent"] >= 100 and type(item.get("resets_at")) is int
              and item["resets_at"] > now]
    return min(resets) if resets else None
PREFERRED_AGENT_GRACE = 60
QUOTA_OBSERVATION_TTL = 600
OPERATOR_STOPS = {"operator_paused", "operator_cancelled"}
RECOVERY_REASONS = {"provider_quota", "executor_interrupted", "local_regression", "no_commit", "no_evidence"}
DEFERRAL_REASONS = frozenset({
    "provider_quota", "executor_interrupted", "local_regression", "no_commit", "no_evidence",
})
REPAIRABLE = {"pytest-failed", "compile-failed", "frontend-failed"}
# The installed service artifact does not include app/stop_loss.py. These
# helpers stay here so a CI failure can still open a repair execution.
STOP_AFTER = 2
MAX_SIGNATURE_ENTRIES = 12
POSTURES = frozenset({
    "waiting", "developing", "turn_finished", "waiting_commit",
    "recovering", "waiting_retry", "blocked", "stopped",
})


def valid_no_change_reason(value):
    """A legal no-change note. Control characters are rejected; the text is not a commit."""
    if not isinstance(value, str) or not 8 <= len(value) <= 500:
        return False
    return all(32 <= ord(char) != 127 for char in value)


def _matching_fence(stored, principal, generation, token):
    """Same agent, generation and lease. An older generation never matches."""
    if stored is None or stored["agent"] != principal.agent or stored["generation"] != generation:
        return False
    if not isinstance(token, str) or TOKEN.fullmatch(token) is None or not stored["lease"]:
        return False
    return secrets.compare_digest(stored["lease"], digest(token))

SCHEDULING_FIELDS = {
    "parallel_enabled", "max_parallel", "quota_skip",
    "auto_recover", "reassign_on_recovery_failure", "priorities",
}


def policy(db):
    """Durable scheduling policy; one singleton row, initialized lazily."""
    db.execute("INSERT OR IGNORE INTO scheduler_policy (id) VALUES (1)")
    row = db.execute(
        """SELECT parallel_enabled, max_parallel, quota_skip, auto_recover,
                  reassign_on_recovery_failure FROM scheduler_policy WHERE id = 1"""
    ).fetchone()
    return dict(row)


def configure_policy(db, data):
    """Controller-only update. Reordering is explicit and takes effect immediately."""
    if not isinstance(data, dict) or not data:
        raise ServiceError(400, "invalid scheduling policy")
    unknown = set(data) - SCHEDULING_FIELDS
    if unknown:
        raise ServiceError(400, "invalid scheduling policy fields")
    priorities = data.get("priorities")
    if priorities is not None:
        if not isinstance(priorities, list) or not priorities or len(priorities) > 256:
            raise ServiceError(400, "invalid agent priority list")
        seen_agents = set()
        seen_priorities = set()
        for item in priorities:
            if not isinstance(item, dict) or set(item) != {"agent", "priority"}:
                raise ServiceError(400, "invalid agent priority entry")
            agent = identifier(item["agent"])
            if type(item["priority"]) is not int or not 0 <= item["priority"] <= 255:
                raise ServiceError(400, "invalid agent priority")
            priority = item["priority"]
            if agent in seen_agents:
                raise ServiceError(409, "duplicate agent in priority list")
            if priority in seen_priorities:
                raise ServiceError(409, "duplicate agent priority")
            if db.execute("SELECT 1 FROM agents WHERE id = ?", (agent,)).fetchone() is None:
                raise ServiceError(404, "agent registration missing")
            seen_agents.add(agent)
            seen_priorities.add(priority)
        for item in priorities:
            db.execute("UPDATE agents SET priority = ? WHERE id = ?",
                       (item["priority"], identifier(item["agent"])))
    if "parallel_enabled" in data and type(data["parallel_enabled"]) is not bool:
        raise ServiceError(400, "invalid parallel_enabled value")
    if "quota_skip" in data and type(data["quota_skip"]) is not bool:
        raise ServiceError(400, "invalid quota_skip value")
    if "auto_recover" in data and type(data["auto_recover"]) is not bool:
        raise ServiceError(400, "invalid auto_recover value")
    if "reassign_on_recovery_failure" in data and type(data["reassign_on_recovery_failure"]) is not bool:
        raise ServiceError(400, "invalid reassign_on_recovery_failure value")
    if "max_parallel" in data:
        bounded_integer(data["max_parallel"], 256)
    updates = []
    arguments = []
    for field in ("parallel_enabled", "max_parallel", "quota_skip",
                  "auto_recover", "reassign_on_recovery_failure"):
        if field in data:
            value = data[field]
            if field == "max_parallel":
                value = bounded_integer(value, 256)
            updates.append(f"{field} = ?")
            arguments.append(value)
    if updates:
        arguments.append(1)
        db.execute(f"UPDATE scheduler_policy SET {', '.join(updates)} WHERE id = ?", arguments)
    return policy(db)


def _higher_priority_available(db, agent, priority, project, environment_name, now, execution=None):
    """A lower-priority claimer must wait while a higher-priority peer can take this work.

    Presence keeps a configured-but-not-running instance from blocking the
    queue indefinitely. An agent that already handed this execution off is
    not treated as available for it, so the queue can move to the next agent.
    """
    handoff = ""
    arguments = [priority, now - PREFERRED_AGENT_GRACE, project, environment_name, now]
    if execution is not None:
        handoff = """AND NOT EXISTS (
               SELECT 1 FROM execution_handoffs handoff
               WHERE handoff.execution = ? AND handoff.agent = a.id)"""
        arguments.append(execution)
    return db.execute(
        f"""SELECT 1 FROM agents a
           JOIN accounts account ON account.id = a.account
           JOIN executor_credentials credential ON credential.agent = a.id
           JOIN executor_presence presence ON presence.agent = a.id
           WHERE a.enabled = 1 AND a.priority < ? AND presence.seen > ?
             AND EXISTS (
               SELECT 1 FROM executor_grants grant
               WHERE grant.agent = a.id AND grant.project = ? AND grant.environment = ?)
             AND NOT EXISTS (SELECT 1 FROM executions held WHERE held.agent = a.id AND held.state = 'leased')
             AND NOT EXISTS (
               SELECT 1 FROM executor_account_cooldowns cooldown
               WHERE cooldown.account = a.account AND cooldown.until_epoch > ?)
             {handoff}
             AND (SELECT COUNT(*) FROM executions held JOIN agents peer ON peer.id = held.agent
                  WHERE held.state = 'leased' AND peer.account = a.account) < account.concurrency
           ORDER BY a.priority, a.id LIMIT 1""",
        arguments,
    ).fetchone() is not None


def _event_payload(document):
    try:
        item = json.loads(document)
    except (TypeError, ValueError):
        return {}
    payload = item.get("payload") if isinstance(item, dict) else None
    return payload if isinstance(payload, dict) else {}


def _string_list(value, limit=32):
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:limit]:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and len(text) <= 200 and not any(ord(char) < 32 or ord(char) == 127 for char in text):
            result.append(text)
    return result


def _dependency_pending(db, project, environment_name, token, current_task):
    task = None
    if db.execute("SELECT 1 FROM tasks WHERE project=? AND id=?", (project, token)).fetchone():
        task = token
    else:
        mapped = db.execute(
            "SELECT task FROM source_tasks WHERE project=? AND external_id=?",
            (project, token),
        ).fetchone()
        task = mapped["task"] if mapped else None
    if task is None or task == current_task:
        return task is None
    rows = db.execute(
        "SELECT state FROM executions WHERE project=? AND environment=? AND task=?",
        (project, environment_name, task),
    ).fetchall()
    if not rows:
        return True
    return any(row["state"] in ("pending", "leased") for row in rows)


def _wait_reason(db, row):
    """Hold a task only when its own payload declares a dependency or a path conflict."""
    payload = _event_payload(row["document"])
    for token in _string_list(payload.get("depends_on")):
        if _dependency_pending(db, row["project"], row["environment"], token, row["task"]):
            return "dependency_wait"
    paths = set(_string_list(payload.get("paths")))
    conflicts = set(_string_list(payload.get("conflicts_with")))
    if not paths and not conflicts:
        return None
    others = db.execute(
        """SELECT e.id, e.task, e.state, event.document AS document
           FROM executions e JOIN events event ON event.sequence = e.source_sequence
           WHERE e.project=? AND e.environment=? AND e.id!=?
             AND e.state IN ('pending', 'leased')""",
        (row["project"], row["environment"], row["id"]),
    ).fetchall()
    for other in others:
        other_paths = set(_string_list(_event_payload(other["document"]).get("paths")))
        overlap = bool(paths and other_paths and paths & other_paths)
        named = other["task"] in conflicts
        if not overlap and not named:
            continue
        if other["state"] == "leased" or other["id"] < row["id"]:
            return "conflict_wait"
    return None


def quota_view(db, account, now):
    """Fresh observations can name a reset. Missing or stale records stay unknown."""
    row = db.execute(
        "SELECT observed, windows FROM executor_account_quota WHERE account=?", (account,),
    ).fetchone()
    if row is None:
        return {"quota_state": "unknown", "quota_resets_at": None, "quota_observed_at": None}
    observed = int(row["observed"])
    try:
        windows = json.loads(row["windows"]) if row["windows"] else []
    except (TypeError, ValueError):
        windows = None
    fresh = now - observed <= QUOTA_OBSERVATION_TTL and isinstance(windows, list)
    if not fresh:
        return {"quota_state": "expired", "quota_resets_at": None, "quota_observed_at": observed}
    future = []
    exhausted = False
    for item in windows:
        if not isinstance(item, dict):
            continue
        used = item.get("used_percent")
        reset = item.get("resets_at")
        if type(used) in (int, float) and used >= 100:
            exhausted = True
        if type(reset) is int and reset > now:
            future.append(reset)
    return {
        "quota_state": "exhausted" if exhausted else "known",
        "quota_resets_at": min(future) if future else None,
        "quota_observed_at": observed,
    }


def _continuation(db, row):
    """Facts a replacement agent inherits: branch, checkpoint, head and prior session."""
    checkpoint = db.execute(
        """SELECT stage, summary, head, workspace, next_action, acceptance
           FROM session_checkpoints WHERE execution=? ORDER BY sequence DESC LIMIT 1""",
        (row["id"],),
    ).fetchone()
    checked = db.execute(
        "SELECT head FROM execution_checks WHERE execution=?", (row["id"],),
    ).fetchone()
    indexed = db.execute(
        "SELECT session, head, summary, checkpoint FROM session_index WHERE execution=?",
        (row["id"],),
    ).fetchone()
    head = None
    if checked is not None:
        head = checked["head"]
    elif checkpoint is not None and checkpoint["head"]:
        head = checkpoint["head"]
    elif indexed is not None and indexed["head"]:
        head = indexed["head"]
    branch = None
    if isinstance(row["task"], str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", row["task"]):
        branch = "agent/" + row["task"]
    previous_session = row["session"] or (indexed["session"] if indexed is not None else None)
    summary = None
    if checkpoint is not None and checkpoint["summary"]:
        summary = checkpoint["summary"]
    elif indexed is not None and indexed["summary"]:
        summary = indexed["summary"]
    stage = None
    if checkpoint is not None:
        stage = checkpoint["stage"]
    elif indexed is not None:
        stage = indexed["checkpoint"]
    return {
        "from_agent": row["agent"],
        "branch": branch,
        "previous_session": previous_session,
        "checkpoint": stage,
        "summary": summary,
        "head": head,
        "checked_head": checked["head"] if checked is not None else None,
        "workspace": checkpoint["workspace"] if checkpoint is not None else None,
        "next_action": checkpoint["next_action"] if checkpoint is not None else None,
        "acceptance": checkpoint["acceptance"] if checkpoint is not None else None,
    }


def _task_title(document):
    try:
        item = json.loads(document)
        payload = item.get("payload") if isinstance(item, dict) else None
        title = payload.get("title") if isinstance(payload, dict) else None
        if isinstance(title, str):
            title = title.strip()
            if title and len(title) <= 200 and not any(ord(char) < 32 or ord(char) == 127 for char in title):
                return title
    except (ValueError, TypeError):
        return None
    return None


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
    from .application_lifecycle import require_legacy_mutation_allowed
    require_legacy_mutation_allowed(db, scope[1], scope[2])
    return set_executor_grant(db, scope, enabled)


def set_executor_grant(db, scope, enabled):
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
    from .application_lifecycle import require_legacy_mutation_allowed
    require_legacy_mutation_allowed(db, project, env)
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
    from .application_lifecycle import require_legacy_mutation_allowed
    require_legacy_mutation_allowed(db, project, env)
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
           LEFT JOIN executor_presence presence ON presence.agent=e.agent
           LEFT JOIN agents a ON a.id=e.agent
           LEFT JOIN executor_account_cooldowns cooldown ON cooldown.account=a.account
           LEFT JOIN executor_account_quota quota ON quota.account=a.account
           WHERE e.project=? AND e.environment=? AND (
             e.state IN ('pending','leased') OR (c.delivered=0 AND NOT EXISTS (
               SELECT 1 FROM executions newer JOIN execution_checks proof ON proof.execution=newer.id
               WHERE newer.project=e.project AND newer.environment=e.environment AND newer.task=e.task AND newer.id>e.id
             ))
           )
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
           WHERE a.project=? AND a.environment=? AND s.id=? AND s.enabled=1
             AND s.kind IN ('github', 'gitea')""",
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


def failure_signature(failures):
    """Canonical, order-independent key for a MacCI failure list.

    pytest rows contribute (file, test); other rows contribute
    (file-or-empty, category). Nothing outside those fixed fields can shape
    the key, so run ids and timestamps never reset the retry account.
    """
    entries = []
    for item in failures or []:
        if not isinstance(item, dict):
            continue
        file_value = item.get("file")
        test_value = item.get("test")
        if isinstance(file_value, str) and isinstance(test_value, str) and file_value and test_value:
            entries.append((file_value, test_value))
            continue
        category = item.get("category")
        if isinstance(category, str) and category:
            entries.append((file_value if isinstance(file_value, str) else "", category))
    return tuple(sorted(set(entries)))[:MAX_SIGNATURE_ENTRIES]


def retry_decision(prior_signatures, signature, limit=STOP_AFTER):
    """'retry' until the same root cause reached the limit, then stop.

    An empty signature fails closed: unknown causes stop after the limit too,
    and an unclassifiable failure is treated as its own cause ('unknown').
    """
    signature = tuple(signature or ()) or ("unknown",)
    prior = [tuple(item or ()) or ("unknown",) for item in (prior_signatures or [])]
    if sum(1 for item in prior if item == signature) >= limit:
        return "stop_diagnose"
    return "retry"


def execution_posture(state, reason, hold_reason, *, recovery=False):
    """Name the execution the operator can see. A finished turn is not delivery."""
    if state == "leased":
        return "developing"
    if state == "pending":
        if reason == "provider_quota":
            return "waiting_retry"
        if reason == "no_commit":
            return "waiting_commit"
        if recovery or reason in {"executor_interrupted", "local_regression", "no_evidence"}:
            return "recovering"
        if hold_reason:
            return "blocked"
        return "waiting"
    if state == "failed":
        return "blocked"
    if state == "stopped":
        return "stopped"
    if state == "completed":
        return "turn_finished"
    return "waiting"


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
        signature = failure_signature(receipt.get("failures"))
        prior = db.execute(
            """SELECT repair FROM executions WHERE project=? AND environment=? AND task=?
               AND trigger LIKE 'repair-%' AND state != 'failed'
               ORDER BY id""", key,
        ).fetchall()
        prior_signatures = []
        for row in prior:
            try:
                document = json.loads(row["repair"] or "{}")
                prior_signatures.append(failure_signature(document.get("failures")))
            except (ValueError, TypeError):
                continue
        decision = retry_decision(prior_signatures, signature)
        trigger = ("repair-" if decision == "retry" else "stop-loss-") + receipt["run_id"]
        created = db.execute(
            """INSERT OR IGNORE INTO executions
               (project, environment, task, source_sequence, trigger, repair, candidate, preferred_agent,
                state, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, previous["source_sequence"], trigger, detail, candidate, previous["agent"],
             "pending" if decision == "retry" else "failed",
             None if decision == "retry" else "stop_loss_same_root_cause"),
        )
        if created.rowcount:
            record(db, created.lastrowid, "repair_queued" if decision == "retry" else "stop_loss")


_FAILURE_FILE = re.compile(r"tests/[A-Za-z0-9_./]{1,160}\.py\Z")
_FAILURE_TEST = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,80}(?:::[A-Za-z_][A-Za-z0-9_]{0,80}){0,2}\Z")
_FAILURE_CATEGORY = re.compile(r"[a-z-]{1,40}\Z")


def _checked_failures(failures):
    if not isinstance(failures, list) or not 1 <= len(failures) <= 12:
        raise ServiceError(400, "invalid actions failure list")
    cleaned = []
    for item in failures:
        if not isinstance(item, dict):
            raise ServiceError(400, "invalid actions failure")
        if set(item) == {"file", "test"}:
            file_name, test_name = item["file"], item["test"]
            if (not isinstance(file_name, str) or _FAILURE_FILE.fullmatch(file_name) is None
                    or not isinstance(test_name, str) or _FAILURE_TEST.fullmatch(test_name) is None):
                raise ServiceError(400, "invalid actions failure")
            cleaned.append({"file": file_name, "test": test_name})
            continue
        if set(item) == {"category"} and isinstance(item["category"], str) and _FAILURE_CATEGORY.fullmatch(item["category"]):
            cleaned.append({"category": item["category"]})
            continue
        raise ServiceError(400, "invalid actions failure")
    return cleaned


def repair_checked_failure(db, principal, job, run_id, pr, head, base, merge, tree, phase, failures):
    """Reassign one checked head after a known exact-candidate exit code."""
    job = bounded_integer(job, 2**63 - 1)
    if not isinstance(run_id, str) or re.fullmatch(r"[1-9][0-9]{0,11}", run_id) is None:
        raise ServiceError(400, "invalid actions run")
    if type(pr) is not int or not 1 <= pr <= 1_000_000_000:
        raise ServiceError(400, "invalid actions pull request")
    if phase not in REPAIRABLE:
        raise ServiceError(400, "unrepairable actions phase")
    for name, value in (("head", head), ("base", base), ("merge", merge), ("tree", tree)):
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
            raise ServiceError(400, "invalid actions " + name)
    cleaned = _checked_failures(failures)
    if any(item.get("category") not in (None, phase) for item in cleaned):
        raise ServiceError(400, "actions failure category does not match the phase")
    row = db.execute(
        """SELECT e.task, e.state, e.session, c.head, c.delivered
           FROM executions e JOIN execution_checks c ON c.execution=e.id
           WHERE e.id=? AND e.project=? AND e.environment=?""",
        (job, principal.project, principal.environment),
    ).fetchone()
    if row is None or row["head"] != head or row["state"] != "completed":
        raise ServiceError(409, "actions failure does not match a checked execution")
    existing = db.execute(
        """SELECT id, state FROM executions WHERE project=? AND environment=? AND task=?
           AND trigger IN (?, ?)""",
        (principal.project, principal.environment, row["task"],
         "repair-" + run_id, "stop-loss-" + run_id),
    ).fetchone()
    if row["delivered"]:
        if existing is None:
            return {"state": "already_delivered"}
        return {"execution": existing["id"], "state": existing["state"]}
    receipt = {
        "state": "failure", "phase": phase, "project": principal.project,
        "environment": principal.environment, "task": row["task"], "run_id": run_id,
        "pr": pr, "head": head, "base": base, "merge": merge, "tree": tree,
        "failures": cleaned,
    }
    # No MacCI candidate row exists for an Actions failure. The repair execution
    # stays unbound, and the unique trigger ignores a repeated report.
    request_repair(db, receipt, None)
    created = existing or db.execute(
        """SELECT id, state FROM executions WHERE project=? AND environment=? AND task=?
           AND trigger IN (?, ?)""",
        (principal.project, principal.environment, row["task"],
         "repair-" + run_id, "stop-loss-" + run_id),
    ).fetchone()
    if created is None:
        return {"state": "waiting"}
    db.execute("UPDATE execution_checks SET delivered=1 WHERE execution=? AND head=?", (job, head))
    return {"execution": created["id"], "state": created["state"]}


def request_integration(db, principal, job, base):
    job = bounded_integer(job, 2**63 - 1)
    if not isinstance(base, str) or re.fullmatch(r"[0-9a-f]{40}", base) is None:
        raise ServiceError(400, "invalid integration base")
    row = db.execute(
        """SELECT e.*, c.head, c.delivered FROM executions e JOIN execution_checks c ON c.execution=e.id
           WHERE e.id=? AND e.project=? AND e.environment=?""",
        (job, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "checked execution is outside this project")
    trigger = "integration-" + base
    existing = db.execute(
        """SELECT id, state FROM executions
           WHERE project=? AND environment=? AND task=? AND trigger=?""",
        (row["project"], row["environment"], row["task"], trigger),
    ).fetchone()
    if existing:
        if existing["state"] in ("pending", "leased") or not row["delivered"]:
            return {"execution": existing["id"]}
        if existing["state"] not in ("completed", "failed"):
            return {"execution": existing["id"]}
        # This Preview base was already integrated, and the draft head is still
        # outside Preview. Run that same integration again instead of inserting
        # a second row for the unique trigger.
        inflight = db.execute(
            """SELECT id FROM executions
               WHERE project=? AND environment=? AND task=? AND state IN ('pending', 'leased')
                 AND id!=?
               ORDER BY id LIMIT 1""",
            (row["project"], row["environment"], row["task"], existing["id"]),
        ).fetchone()
        if inflight is not None:
            return {"execution": inflight["id"]}
        current = db.execute(
            """SELECT 1 FROM macci_candidates
               WHERE project=? AND environment=? AND task=? AND current=1""",
            (row["project"], row["environment"], row["task"]),
        ).fetchone()
        if current is not None:
            raise ServiceError(409, "checked execution has already been delivered or superseded")
        db.execute(
            """UPDATE executions SET state='pending', reason=NULL, expires=NULL, lease=NULL
               WHERE id=? AND state NOT IN ('pending', 'leased')""",
            (existing["id"],),
        )
        return {"execution": existing["id"]}
    if row["delivered"]:
        # The original commit stays. A newer finished check does not block it:
        # the draft pull request still names this head, and Preview does not
        # contain that commit. An active execution or a current candidate does.
        inflight = db.execute(
            """SELECT id FROM executions
               WHERE project=? AND environment=? AND task=? AND state IN ('pending', 'leased')
               ORDER BY id LIMIT 1""",
            (row["project"], row["environment"], row["task"]),
        ).fetchone()
        if inflight is not None:
            return {"execution": inflight["id"]}
        current = db.execute(
            """SELECT 1 FROM macci_candidates
               WHERE project=? AND environment=? AND task=? AND current=1""",
            (row["project"], row["environment"], row["task"]),
        ).fetchone()
        if current is not None:
            raise ServiceError(409, "checked execution has already been delivered or superseded")
    elif superseded_check(db, principal, row["task"], job):
        raise ServiceError(409, "checked execution has already been delivered or superseded")
    detail = json.dumps({"kind": "integration", "head": row["head"], "base": base})
    created = db.execute(
        """INSERT INTO executions (project, environment, task, source_sequence, trigger, repair, preferred_agent)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (row["project"], row["environment"], row["task"], row["source_sequence"], trigger, detail, row["agent"]),
    )
    if not row["delivered"]:
        db.execute("UPDATE execution_checks SET delivered=1 WHERE execution=?", (job,))
    return {"execution": created.lastrowid}


def fence_path(root, project, environment_name, task):
    identity = "\0".join((project, environment_name, task)).encode()
    name = hashlib.sha256(identity).hexdigest() + ".lock"
    return Path(root) / name


def prepare_guard(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o660)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o660)


def checked_guard(path, inode=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        value = os.fstat(fd)
        if (not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or value.st_mode & 0o007
                or (inode is not None and inode != value.st_ino)):
            raise OSError("invalid execution guard")
        return fd
    except BaseException:
        os.close(fd)
        raise


def bind_guard(db, root, row, generation):
    path = fence_path(root, row["project"], row["environment"], row["task"])
    try:
        prepare_guard(path)
    except FileExistsError:
        pass
    previous = db.execute(
        """SELECT g.path, g.inode FROM execution_guards g JOIN executions e ON e.id=g.execution
           WHERE e.project=? AND e.environment=? AND e.task=? LIMIT 1""",
        (row["project"], row["environment"], row["task"]),
    ).fetchone()
    if previous and str(path) != previous["path"]:
        raise OSError("execution guard root changed")
    with hold_guard(path, previous["inode"] if previous else None) as fd:
        db.execute(
            """INSERT INTO execution_guards VALUES (?, ?, ?, ?)
               ON CONFLICT(execution) DO UPDATE SET generation=excluded.generation,
                 path=excluded.path, inode=excluded.inode""",
            (row["id"], generation, str(path), os.fstat(fd).st_ino),
        )
        return {"path": path.name, "inode": os.fstat(fd).st_ino}


@contextmanager
def hold_guard(path, inode):
    fd = checked_guard(path, inode)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        # Do not explicitly unlock: a child may still have this file description.
        os.close(fd)


def recover_expired(db, root, now):
    rows = db.execute(
        """SELECT e.*, g.path, g.inode FROM executions e JOIN execution_guards g
           ON g.execution=e.id AND g.generation=e.generation
           WHERE e.state='leased' AND e.expires<=? ORDER BY expires LIMIT 64""", (now,),
    ).fetchall()
    for row in rows:
        path = fence_path(root, row["project"], row["environment"], row["task"])
        if str(path) != row["path"]:
            continue
        try:
            with hold_guard(path, row["inode"]):
                lifecycle = db.execute(
                    """SELECT state FROM application_lifecycle WHERE project=? AND environment=?
                       ORDER BY registration_generation DESC LIMIT 1""",
                    (row["project"], row["environment"]),
                ).fetchone()
                if lifecycle is not None and lifecycle["state"] != "active":
                    # The guard proves the previous worker has exited. During
                    # quiesce, terminalize rather than requeue this expired lease.
                    db.execute(
                        """UPDATE executions SET state='stopped', expires=NULL,
                           reason='lifecycle_quiesce' WHERE id=? AND generation=? AND state='leased'""",
                        (row["id"], row["generation"]),
                    )
                    if db.execute("SELECT changes()").fetchone()[0]:
                        record(db, row["id"], "lifecycle_quiesce")
                elif row["reason"] in OPERATOR_STOPS:
                    db.execute("UPDATE executions SET state='stopped', expires=NULL WHERE id=?", (row["id"],))
                    record(db, row["id"], "stopped")
                else:
                    requeue(db, row, "executor_interrupted")
        except OSError:
            # A live worker may still have the file description, or the
            # configured guard may be unavailable. Both require fail-closed.
            continue


def requeue(db, row, reason):
    state = "pending"
    if reason != "provider_quota":
        db.execute(
            """INSERT INTO execution_retry_counts VALUES (?, 1)
               ON CONFLICT(execution) DO UPDATE SET count=count+1""", (row["id"],),
        )
        count = db.execute("SELECT count FROM execution_retry_counts WHERE execution=?",
                           (row["id"],)).fetchone()["count"]
        if count >= MAX_INTERRUPTION_ATTEMPTS:
            state = "failed"
    scheduling = policy(db)
    preferred = None
    if state == "pending" and reason in {"executor_interrupted", "no_commit", "no_evidence"} and scheduling["auto_recover"]:
        # Try the original session before any other agent is allowed to take over.
        preferred = row["agent"]
    elif state == "pending" and reason == "provider_quota" and not scheduling["quota_skip"]:
        preferred = row["agent"]
    # Keep the lease hash. Claim replaces it. A lost defer reply can be retried
    # with the same fence and must not be counted as a second attempt.
    db.execute(
        """UPDATE executions SET state=?, expires=NULL, preferred_agent=?, reason=?
           WHERE id=?""", (state, preferred, reason, row["id"]),
    )
    record(db, row["id"], reason)
    return state


def defer(db, principal, job, generation, token, reason):
    if reason not in DEFERRAL_REASONS:
        raise ServiceError(400, "invalid deferral reason")
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    stored = db.execute(
        "SELECT agent, generation, lease, state, reason FROM executions WHERE id=?", (job,),
    ).fetchone()
    if (_matching_fence(stored, principal, generation, token)
            and stored["state"] in {"pending", "failed"} and stored["reason"] == reason):
        return {"state": stored["state"]}
    row = active(db, principal, job, generation, token)
    if reason == "provider_quota":
        now = int(time.time())
        agent = db.execute("SELECT account FROM agents WHERE id=?", (principal.agent,)).fetchone()
        account = agent["account"] if agent is not None else None
        reset = _known_quota_reset(db, account, now) if account else None
        until = reset if reset is not None else now + QUOTA_BACKOFF_SECONDS
        until = max(now + QUOTA_MIN_BACKOFF_SECONDS, min(until, now + QUOTA_MAX_BACKOFF_SECONDS))
        db.execute(
            """INSERT INTO executor_account_cooldowns (account, until_epoch)
               SELECT account, ? FROM agents WHERE id=?
               ON CONFLICT(account) DO UPDATE SET until_epoch=MAX(until_epoch, excluded.until_epoch)""",
            (until, principal.agent),
        )
    state = requeue(db, row, reason)
    if state == "pending" and reason == "local_regression":
        db.execute("UPDATE executions SET preferred_agent=? WHERE id=?", (principal.agent, row["id"]))
    return {"state": state}


def note_presence(db, agent, now):
    db.execute(
        """INSERT INTO executor_presence VALUES (?, ?)
           ON CONFLICT(agent) DO UPDATE SET seen=excluded.seen""", (agent, now),
    )


def report_quota(db, principal, windows):
    """Only the authenticated Codex executor can report its registered account."""
    config = db.execute("SELECT account, vendor FROM agents WHERE id=? AND enabled=1",
                        (principal.agent,)).fetchone()
    if config is None or config["vendor"] != "codex":
        raise ServiceError(403, "quota reporter is not an enabled Codex instance")
    if not isinstance(windows, list) or len(windows) > 2:
        raise ServiceError(400, "invalid quota windows")
    clean = []
    for item in windows:
        if not isinstance(item, dict) or set(item) != {"used_percent", "window_minutes", "resets_at"}:
            raise ServiceError(400, "invalid quota window")
        used, minutes, reset = (item[k] for k in ("used_percent", "window_minutes", "resets_at"))
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or type(minutes) is not int or not 0 < minutes <= 525600
                or type(reset) is not int or not 0 < reset < 2**53):
            raise ServiceError(400, "invalid quota values")
        clean.append(item)
    now = int(time.time())
    db.execute("""INSERT INTO executor_account_quota VALUES (?, ?, ?)
               ON CONFLICT(account) DO UPDATE SET observed=excluded.observed, windows=excluded.windows""",
               (config["account"], now, json.dumps(clean)))
    exhausted_until = max((item["resets_at"] for item in clean
                           if item["used_percent"] >= 100 and item["resets_at"] > now), default=0)
    if exhausted_until:
        exhausted_until = min(exhausted_until, now + QUOTA_MAX_BACKOFF_SECONDS)
        db.execute("""INSERT INTO executor_account_cooldowns VALUES (?, ?)
                   ON CONFLICT(account) DO UPDATE SET until_epoch=MAX(until_epoch, excluded.until_epoch)""",
                   (config["account"], exhausted_until))
    else:
        # Quota observed recovered: release pending quota deferrals immediately
        # instead of waiting for the previous fixed backoff to expire.
        db.execute("UPDATE executor_account_cooldowns SET until_epoch=? WHERE account=? AND until_epoch>?",
                   (now, config["account"], now))
    note_presence(db, principal.agent, now)
    return {"observed": now}


_SCHEMA_READY = False


def ensure_schema(db):
    """Guarded in-place column addition for state databases from before W15-C."""
    global _SCHEMA_READY
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_lifecycle'").fetchone() is None:
        from .application_lifecycle import SCHEMA as LIFECYCLE_SCHEMA
        for statement in LIFECYCLE_SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
    if _SCHEMA_READY:
        return
    try:
        db.execute("ALTER TABLE executions ADD COLUMN ownership_generation INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass
    db.commit()
    _SCHEMA_READY = True


def claim(db, principal, guard_root=None):
    ensure_schema(db)
    now = int(time.time())
    scheduling = policy(db)
    if guard_root is not None and scheduling["auto_recover"]:
        recover_expired(db, guard_root, now)
    agent = principal.agent
    config = db.execute(
        """SELECT a.id, a.vendor, a.account, a.model, a.effort, a.priority, accounts.concurrency
           FROM agents a JOIN accounts ON accounts.id=a.account WHERE a.id=? AND a.enabled=1""",
        (agent,),
    ).fetchone()
    if config is None:
        raise ServiceError(403, "agent is disabled")
    note_presence(db, agent, now)
    # A missing or stale quota observation does not create this cooldown.
    # Only an explicit exhaustion report or deferral does, and it always stops new work.
    if db.execute(
        "SELECT 1 FROM executor_account_cooldowns WHERE account=? AND until_epoch>?", (config["account"], now),
    ).fetchone():
        return {"assignment": None, "reason": "account_cooldown"}
    if db.execute("SELECT 1 FROM executions WHERE agent=? AND state='leased'", (agent,)).fetchone():
        return {"assignment": None, "reason": "agent_has_active_or_unfenced_execution"}
    leased = db.execute("SELECT COUNT(*) FROM executions WHERE state='leased'").fetchone()[0]
    if not scheduling["parallel_enabled"] and leased >= 1:
        return {"assignment": None, "reason": "parallel_disabled"}
    if leased >= scheduling["max_parallel"]:
        return {"assignment": None, "reason": "scheduler_parallel_limit"}
    if leased >= db.execute("SELECT concurrency FROM host").fetchone()[0]:
        return {"assignment": None, "reason": "host_capacity"}
    active_account = db.execute(
        """SELECT COUNT(*) FROM executions e JOIN agents a ON a.id=e.agent
           WHERE e.state='leased' AND a.account=?""", (config["account"],),
    ).fetchone()[0]
    if active_account >= config["concurrency"]:
        return {"assignment": None, "reason": "account_capacity"}
    from .hosts import current_host_id, owns
    reassign = 1 if scheduling["reassign_on_recovery_failure"] else 0
    quota_skip = 1 if scheduling["quota_skip"] else 0
    candidates = db.execute(
        """SELECT e.*, p.repository, event.document FROM executions e
           JOIN executor_grants g ON g.agent=? AND g.project=e.project AND g.environment=e.environment
           JOIN projects p ON p.id=e.project JOIN events event ON event.sequence=e.source_sequence
           LEFT JOIN executor_project_turns t ON t.project=e.project AND t.environment=e.environment
           LEFT JOIN execution_priority priority ON priority.execution=e.id
           WHERE e.state='pending' AND (
             e.preferred_agent IS NULL OR e.preferred_agent=? OR (
               CASE
                 WHEN e.reason='executor_interrupted' THEN ?
                 WHEN e.reason='provider_quota' THEN ?
                 ELSE 1
               END = 1
               AND NOT EXISTS (
                 SELECT 1 FROM agents preferred JOIN executor_presence presence ON presence.agent=preferred.id
                 JOIN executor_grants pg ON pg.agent=preferred.id AND pg.project=e.project AND pg.environment=e.environment
                 WHERE preferred.id=e.preferred_agent AND preferred.enabled=1 AND presence.seen>?
                   AND NOT EXISTS (SELECT 1 FROM executor_account_cooldowns cooldown
                                   WHERE cooldown.account=preferred.account AND cooldown.until_epoch>?)
                   AND NOT EXISTS (SELECT 1 FROM execution_handoffs handed
                                   WHERE handed.execution=e.id AND handed.agent=preferred.id)
               )
             )
           )
             AND NOT EXISTS (
               SELECT 1 FROM execution_handoffs handed
               WHERE handed.execution=e.id AND handed.agent=?)
             AND (e.candidate IS NULL OR EXISTS (SELECT 1 FROM macci_candidates c WHERE c.sequence=e.candidate AND c.current=1))
             AND NOT EXISTS (SELECT 1 FROM executions a WHERE a.project=e.project AND a.task=e.task AND a.state='leased')
             AND NOT EXISTS (
               SELECT 1 FROM application_lifecycle lifecycle
               WHERE lifecycle.project=e.project AND lifecycle.environment=e.environment
                 AND lifecycle.registration_generation=(
                   SELECT MAX(latest.registration_generation) FROM application_lifecycle latest
                   WHERE latest.project=e.project AND latest.environment=e.environment)
                 AND lifecycle.state<>'active')
           ORDER BY (e.repair IS NULL), COALESCE(priority.priority, 0) DESC, COALESCE(t.turn, 0), e.id LIMIT 64""",
        (agent, agent, reassign, quota_skip, now - PREFERRED_AGENT_GRACE, now, agent),
    ).fetchall()
    row = None
    blocked = None
    for candidate in candidates:
        waiting = _wait_reason(db, candidate)
        if waiting:
            blocked = blocked or waiting
            continue
        # Skip only this task. A later independent task, or one pinned to this
        # agent, must still be claimable while a higher-priority peer is free.
        if candidate["preferred_agent"] != agent and _higher_priority_available(
                db, agent, config["priority"], candidate["project"], candidate["environment"], now,
                candidate["id"]):
            blocked = blocked or "priority_wait"
            continue
        row = candidate
        break
    if row is None:
        return {"assignment": None, "reason": blocked or "empty"}
    host_id = current_host_id()
    fenced = owns(db, host_id, row["project"], row["environment"], now)
    if fenced is False:
        return {"assignment": None,
                "reason": "host_identity_required" if host_id is None else "fenced_to_other_host"}
    ownership = db.execute(
        "SELECT ownership_generation FROM host_projects WHERE project=? AND environment=?",
        (row["project"], row["environment"]),
    ).fetchone()
    ownership_generation = int(ownership["ownership_generation"]) if ownership else 0
    token = secrets.token_urlsafe(32)
    expires = now + LEASE_SECONDS
    generation = row["generation"] + 1
    try:
        guard = bind_guard(db, guard_root, row, generation) if guard_root else None
    except BlockingIOError:
        return {"assignment": None, "reason": "workspace_guard_busy"}
    except OSError as error:
        raise ServiceError(503, "execution guard unavailable") from error
    previous = db.execute(
        """SELECT session FROM executions WHERE project=? AND environment=? AND task=? AND agent=?
           AND session IS NOT NULL ORDER BY id DESC LIMIT 1""",
        (row["project"], row["environment"], row["task"], agent),
    ).fetchone()
    session = previous["session"] if previous else None
    try:
        updated = db.execute(
            """UPDATE executions SET agent=?, lease=?, expires=?, generation=?, session=?,
               ownership_generation=?, state='leased'
               WHERE id=? AND state='pending' AND generation=?""",
            (agent, digest(token), expires, generation, session, ownership_generation,
             row["id"], row["generation"]),
        )
    except sqlite3.IntegrityError:
        return {"assignment": None, "reason": "claim_conflict"}
    if updated.rowcount != 1:
        return {"assignment": None, "reason": "claim_conflict"}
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
    record(db, row["id"], "claimed")
    handed_off = row["agent"] not in (None, agent) and row["reason"] in RECOVERY_REASONS
    if handed_off:
        db.execute(
            "INSERT OR IGNORE INTO execution_handoffs (execution, agent, at) VALUES (?, ?, ?)",
            (row["id"], row["agent"], now),
        )
        record(db, row["id"], "reassigned")
        assignment["continuation"] = _continuation(db, row)
    elif session and row["reason"] in RECOVERY_REASONS:
        record(db, row["id"], "session_restored")
        assignment["continuation"] = _continuation(db, row)
    db.execute("DELETE FROM execution_priority WHERE execution=?", (row["id"],))
    if guard is not None:
        assignment["guard"] = guard
    if row["reason"] in RECOVERY_REASONS:
        assignment["recovered_from"] = row["reason"]
    elif row["preferred_agent"] and row["preferred_agent"] != agent:
        assignment["recovered_from"] = "preferred_agent_unavailable"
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
            or row["reason"] in OPERATOR_STOPS
            or not secrets.compare_digest(row["lease"], digest(token))):
        raise ServiceError(409, "execution lease is expired, revoked or superseded")
    # Multi-host fencing covers the whole lifecycle: once an application has a
    # registered owner, every executor operation (heartbeat, finish, checked,
    # defer, stop) must come from that owner's live lease. Unregistered hosts
    # keep the legacy single-host behavior.
    holder = db.execute(
        "SELECT host FROM host_projects WHERE project=? AND environment=?",
        (row["project"], row["environment"]),
    ).fetchone()
    if holder is not None:
        from .hosts import current_host_id
        host_id = current_host_id()
        if host_id is None or host_id != holder["host"]:
            raise ServiceError(409, "execution is fenced to another host")
        registered = db.execute(
            "SELECT enabled, lease_expires FROM hosts WHERE id=?", (host_id,),
        ).fetchone()
        if registered is None or not registered["enabled"] or registered["lease_expires"] <= int(time.time()):
            raise ServiceError(409, "host lease is expired or revoked")
        current = db.execute(
            "SELECT ownership_generation FROM host_projects WHERE project=? AND environment=?",
            (row["project"], row["environment"]),
        ).fetchone()
        bound = int(row["ownership_generation"] or 0)
        if current is None or int(current["ownership_generation"]) != bound:
            raise ServiceError(409, "ownership generation changed after the lease")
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
    now = int(time.time())
    expires = now + LEASE_SECONDS
    note_presence(db, principal.agent, now)
    db.execute("UPDATE executions SET expires=?, session=? WHERE id=?", (expires, session or existing, job))
    if session and existing is None:
        record(db, job, "session_opened")
    return {"expires": expires}


def finish(db, principal, job, generation, token, outcome):
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    if outcome not in ("completed", "failed"):
        raise ServiceError(400, "invalid execution outcome")
    stored = db.execute("SELECT agent, generation, lease, state FROM executions WHERE id=?", (job,)).fetchone()
    if _matching_fence(stored, principal, generation, token) and stored["state"] == outcome:
        return {"state": outcome}
    active(db, principal, job, generation, token)
    db.execute("UPDATE executions SET state=?, expires=NULL WHERE id=?", (outcome, job))
    record(db, job, outcome)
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
    inserted = db.execute("INSERT OR IGNORE INTO execution_checks (execution, head) VALUES (?, ?)", (job, head))
    if inserted.rowcount:
        record(db, job, "local_checks_passed")
    if db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] != head:
        raise ServiceError(409, "execution already checked a different Git HEAD")
    db.execute(
        "UPDATE executions SET reason=NULL WHERE id=? AND reason IN ('no_commit', 'no_evidence')", (job,),
    )
    return {"head": head}


def accept_no_change(db, principal, job, generation, token, reason):
    """Record a proven no-code-change. It is complete and is not a delivery candidate."""
    if not valid_no_change_reason(reason):
        raise ServiceError(400, "invalid no-change reason")
    job = bounded_integer(job, 2**63 - 1)
    generation = bounded_integer(generation, 2**63 - 1)
    stored = db.execute(
        "SELECT agent, generation, lease, state, reason FROM executions WHERE id=?", (job,),
    ).fetchone()
    if (_matching_fence(stored, principal, generation, token) and stored["state"] == "completed"
            and stored["reason"] == "no_change"):
        return {"state": "completed"}
    active(db, principal, job, generation, token)
    if db.execute("SELECT 1 FROM execution_checks WHERE execution=?", (job,)).fetchone() is not None:
        raise ServiceError(409, "execution already has a checked commit")
    db.execute(
        "UPDATE executions SET state='completed', expires=NULL, reason='no_change' WHERE id=?", (job,),
    )
    record(db, job, "no_change")
    return {"state": "completed"}


def event_has_documents(document):
    """True when the source event names file bytes. Document text stays out of this flag."""
    try:
        item = json.loads(document) if isinstance(document, str) else None
    except (TypeError, ValueError):
        return False
    payload = item.get("payload") if isinstance(item, dict) else None
    documents = payload.get("documents") if isinstance(payload, dict) else None
    if not isinstance(documents, list):
        return False
    return any(
        isinstance(entry, dict) and isinstance(entry.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is not None
        for entry in documents
    )


def reopen_uncommitted(db, principal, job):
    """Return one completed development task to pending when it has no delivery.

    The project bridge calls this when the checkout is missing, the baseline
    cannot be proved, or HEAD is still that baseline. A current candidate, a
    delivered check, or a recorded no-change stays unchanged. Repeated empty
    attempts use the existing interruption cap, then fail closed.
    """
    job = bounded_integer(job, 2**63 - 1)
    row = db.execute(
        """SELECT e.id, e.state, e.task, e.agent, e.reason, c.delivered, event.document AS document
           FROM executions e
           JOIN events event ON event.sequence=e.source_sequence
           LEFT JOIN execution_checks c ON c.execution=e.id
           WHERE e.id=? AND e.project=? AND e.environment=? AND e.trigger='development'""",
        (job, principal.project, principal.environment),
    ).fetchone()
    if row is None or row["state"] != "completed" or row["delivered"] or row["reason"] == "no_change":
        return {"state": "unchanged"}
    candidate = db.execute(
        """SELECT 1 FROM macci_candidates
           WHERE project=? AND environment=? AND task=? AND current=1""",
        (principal.project, principal.environment, row["task"]),
    ).fetchone()
    if candidate is not None:
        return {"state": "unchanged"}
    state = requeue(db, row, "no_commit")
    db.execute("DELETE FROM execution_checks WHERE execution=?", (job,))
    return {"state": state}


def pending_checks(db, principal):
    # A success receipt releases its own slot before the queue is read, so a
    # finished delivery cannot hide every later check. The explicit published
    # acknowledgement stays idempotent for the isolated Main path.
    from .macci import held_slot, release_satisfied_slot
    release_satisfied_slot(db, principal.project, principal.environment)
    rows = db.execute(
        """SELECT e.id, e.task, c.head AS checked_head, event.document AS event_document
           FROM execution_checks c
           JOIN executions e ON e.id=c.execution
           JOIN events event ON event.sequence=e.source_sequence
           JOIN projects p ON p.id=e.project
           WHERE e.project=? AND e.environment=? AND c.delivered=0
           AND NOT EXISTS (
               SELECT 1 FROM executions newer JOIN execution_checks proof ON proof.execution=newer.id
               WHERE newer.project=e.project AND newer.environment=e.environment AND newer.task=e.task AND newer.id>e.id
           )
           AND NOT EXISTS (
               SELECT 1 FROM macci_delivery_slots d JOIN projects owner ON owner.id=d.project
               WHERE owner.repository=p.repository AND d.environment=e.environment
                 AND (d.project!=e.project OR d.task!=e.task)
           )
           ORDER BY e.id LIMIT 50""", (principal.project, principal.environment),
    ).fetchall()
    jobs = []
    for row in rows:
        title = None
        try:
            document = json.loads(row["event_document"])
            payload = document.get("payload") if isinstance(document, dict) else None
            candidate = payload.get("title") if isinstance(payload, dict) else None
            if (isinstance(candidate, str) and 1 <= len(candidate.strip()) <= 200
                    and not any(ord(char) < 32 or ord(char) == 127 for char in candidate.strip())
                    and not candidate.strip().startswith("[APP-FEEDBACK ")):
                title = candidate.strip()
        except (ValueError, TypeError):
            title = None
        job = {"id": row["id"], "task": row["task"], "checked_head": row["checked_head"]}
        if title is not None:
            job["title"] = title
        if event_has_documents(row["event_document"]):
            job["documents"] = True
        jobs.append(job)
    body = {"jobs": jobs}
    slot = held_slot(db, principal)
    if slot is not None:
        body["slot"] = slot
    return body



def hold_reason(db, execution_id):
    """Why this pending execution is still unclaimed. Uses the claim waits."""
    row = db.execute(
        """SELECT e.id, e.project, e.environment, e.task, e.state, event.document AS document
           FROM executions e JOIN events event ON event.sequence = e.source_sequence
           WHERE e.id = ?""",
        (execution_id,),
    ).fetchone()
    if row is None or row["state"] != "pending":
        return None
    waiting = _wait_reason(db, row)
    if waiting:
        return waiting
    scheduling = policy(db)
    leased = db.execute("SELECT COUNT(*) FROM executions WHERE state = 'leased'").fetchone()[0]
    if not scheduling["parallel_enabled"] and leased >= 1:
        return "parallel_disabled"
    if leased >= scheduling["max_parallel"]:
        return "scheduler_parallel_limit"
    if leased >= db.execute("SELECT concurrency FROM host").fetchone()[0]:
        return "host_capacity"
    return None


def activity(db, principal):
    rows = db.execute(
        """SELECT e.id, e.task, e.state, e.agent, e.session, e.reason, e.trigger,
                  e.generation, e.expires, c.head AS checked_head, c.delivered,
                  presence.seen AS heartbeat_at, cooldown.until_epoch AS quota_retry_at,
                  quota.observed AS quota_observed_at, quota.windows AS quota_windows_json,
                  event.document AS event_document,
                  (SELECT COUNT(*) FROM executions earlier
                   WHERE earlier.project=e.project AND earlier.environment=e.environment
                     AND earlier.task=e.task
                     AND (earlier.trigger LIKE 'repair-%' OR earlier.trigger LIKE 'stop-loss-%')
                  ) AS recovery_count
           FROM executions e LEFT JOIN execution_checks c ON c.execution=e.id
           LEFT JOIN executor_presence presence ON presence.agent=e.agent
           LEFT JOIN agents a ON a.id=e.agent
           LEFT JOIN executor_account_cooldowns cooldown ON cooldown.account=a.account
           LEFT JOIN executor_account_quota quota ON quota.account=a.account
           LEFT JOIN events event ON event.sequence = e.source_sequence
           WHERE e.project=? AND e.environment=? AND e.trigger NOT LIKE 'integration-%'
           ORDER BY e.id DESC LIMIT 50""",
        (principal.project, principal.environment),
    ).fetchall()
    logs = db.execute(
        """SELECT a.sequence, a.execution, a.stage, a.timestamp FROM execution_activity a
           JOIN executions e ON e.id=a.execution WHERE e.project=? AND e.environment=?
           ORDER BY a.sequence DESC LIMIT 100""", (principal.project, principal.environment),
    )
    executions = []
    for row in rows:
        item = dict(row)
        raw = item.pop("quota_windows_json")
        item["quota_windows"] = json.loads(raw) if raw else []
        document = item.pop("event_document", None)
        item["documents"] = event_has_documents(document)
        if document is not None:
            item["title"] = _task_title(document)
        checkpoint = db.execute("SELECT checkpoint FROM session_index WHERE execution = ?",
                                (item["id"],)).fetchone()
        item["progress"] = checkpoint["checkpoint"] if checkpoint is not None else None
        summary = db.execute(
            "SELECT summary FROM session_checkpoints WHERE execution=? ORDER BY sequence DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
        item["progress_summary"] = summary["summary"] if summary is not None else None
        timeline = db.execute(
            "SELECT stage, timestamp FROM execution_activity WHERE execution=? ORDER BY sequence",
            (item["id"],),
        ).fetchall()
        item["timeline"] = [{"stage": event["stage"], "timestamp": event["timestamp"]} for event in timeline]
        item["hold_reason"] = hold_reason(db, item["id"]) if item["state"] == "pending" else None
        trigger = item.pop("trigger", None)
        item["recovery"] = isinstance(trigger, str) and trigger.startswith("repair-")
        item["recovery_count"] = int(item.get("recovery_count") or 0)
        item["posture"] = execution_posture(
            item["state"], item["reason"], item["hold_reason"], recovery=item["recovery"])
        executions.append(item)
    return {"executions": executions, "logs": [dict(row) for row in logs]}


def granted_agents(db, principal):
    """Return this application's read-only authorized executor identities.

    It deliberately exposes no account, quota, host or other project data; the
    authorization itself is already readable by the application owner in the
    host UI, and the app needs its own granted names to render them accurately.
    """
    rows = db.execute(
        """SELECT g.agent, a.vendor, a.model, a.effort, a.enabled
           FROM executor_grants g JOIN agents a ON a.id=g.agent
           WHERE g.project=? AND g.environment=?
           ORDER BY a.priority, g.agent""",
        (principal.project, principal.environment),
    ).fetchall()
    return {"grants": [dict(row) for row in rows]}


def feedback_activity(db, principal):
    """Return only this Preview's registered feedback issue and checked candidate."""
    rows = db.execute(
        """SELECT st.external_id, e.id AS execution, e.state, e.agent,
                  (SELECT min(a.timestamp) FROM execution_activity a
                   JOIN executions history ON history.id=a.execution
                   WHERE history.project=st.project AND history.environment=s.environment
                     AND history.task=st.task AND a.stage='claimed') AS claimed_at,
                  (SELECT min(a.timestamp) FROM execution_activity a
                   JOIN executions history ON history.id=a.execution
                   WHERE history.project=st.project AND history.environment=s.environment
                     AND history.task=st.task AND a.stage='session_opened') AS started_at,
                  c.pr, c.head, c.merge
           FROM source_tasks st
           JOIN sources s ON s.project=st.project AND s.id=st.source
           JOIN projects p ON p.id=st.project AND p.repository=s.location
           LEFT JOIN executions e ON e.id=(SELECT max(id) FROM executions
               WHERE project=st.project AND environment=s.environment AND task=st.task
                 AND trigger NOT LIKE 'integration-%')
           LEFT JOIN macci_candidates c ON c.project=st.project AND c.environment=s.environment
               AND c.task=st.task AND c.current=1
           WHERE st.project=? AND s.environment=? AND s.environment='preview'
             AND s.kind IN ('github', 'gitea') AND s.scope='preview-demand'
           ORDER BY e.id DESC LIMIT 100""", (principal.project, principal.environment)
    ).fetchall()
    feedback = []
    for row in rows:
        if not row["external_id"].isascii() or not row["external_id"].isdigit():
            continue
        item = dict(row)
        if item.get("state") == "pending" and item.get("execution"):
            item["hold_reason"] = hold_reason(db, item["execution"])
        feedback.append(item)
    return {"feedback": feedback}


def record(db, job, stage):
    db.execute("INSERT INTO execution_activity (execution, stage, timestamp) VALUES (?, ?, ?)",
               (job, stage, int(time.time())))


def scoped_job(db, principal, job):
    job = bounded_integer(job, 2**63 - 1)
    row = db.execute(
        "SELECT * FROM executions WHERE id=? AND project=? AND environment=?",
        (job, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "execution is outside this project")
    return row


def prioritize(db, principal, job):
    row = scoped_job(db, principal, job)
    if row["state"] != "pending":
        raise ServiceError(409, "only pending execution can be prioritized")
    db.execute("INSERT OR IGNORE INTO execution_priority VALUES (?, 1)", (row["id"],))
    return {"execution": row["id"], "state": "pending"}


def instruct(db, principal, job, instruction_id, text):
    row = scoped_job(db, principal, job)
    instruction_id = identifier(instruction_id)
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ServiceError(400, "invalid task instruction")
    trigger = "instruction-" + instruction_id
    content = json.dumps({"kind": "instruction", "instruction": text.strip()})
    binding = row["project"], row["environment"], row["task"], trigger
    existing = db.execute(
        "SELECT id, repair FROM executions WHERE project=? AND environment=? AND task=? AND trigger=?", binding,
    ).fetchone()
    if existing:
        if existing["repair"] != content:
            raise ServiceError(409, "instruction identity already exists with different text")
        return {"execution": existing["id"]}
    created = db.execute(
        """INSERT INTO executions (project, environment, task, trigger, source_sequence, repair, preferred_agent)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (*binding, row["source_sequence"], content, row["agent"]),
    )
    record(db, created.lastrowid, "instruction_queued")
    return {"execution": created.lastrowid}


def control(db, principal, job, action):
    row = scoped_job(db, principal, job)
    if action not in ("pause", "cancel", "resume"):
        raise ServiceError(400, "invalid execution control")
    if action == "resume":
        if row["state"] != "stopped" or row["reason"] != "operator_paused":
            raise ServiceError(409, "only a fully stopped paused execution can resume")
        db.execute(
            """UPDATE executions SET state='pending', lease=NULL, reason=NULL, preferred_agent=agent
               WHERE id=?""", (job,),
        )
        record(db, job, "resumed")
        return {"execution": job, "state": "pending"}
    reason = "operator_paused" if action == "pause" else "operator_cancelled"
    if row["reason"] == reason:
        return {"execution": job, "state": row["state"]}
    if row["reason"] == "operator_cancelled":
        raise ServiceError(409, "cancelled execution cannot be paused")
    if row["state"] not in ("pending", "leased"):
        raise ServiceError(409, "execution can no longer be stopped")
    state = "stopped" if row["state"] == "pending" else "leased"
    db.execute("UPDATE executions SET state=?, reason=? WHERE id=?", (state, reason, job))
    record(db, job, reason)
    return {"execution": job, "state": state}

def superseded_check(db, principal, task, job):
    return db.execute(
        """SELECT 1 FROM executions e JOIN execution_checks c ON c.execution=e.id
           WHERE e.project=? AND e.environment=? AND e.task=? AND e.id>? LIMIT 1""",
        (principal.project, principal.environment, task, job),
    ).fetchone() is not None


def history(db, principal, limit=50):
    """Read-only execution records for the application's own project.

    Returns the real rows (never fabricated); a project with no executions
    answers an empty list, which is honest data, not a failure."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ServiceError(400, "invalid history limit")
    rows = db.execute(
        """SELECT e.id, e.task, e.state, e.agent, e.reason, e.session, e.generation
           FROM executions e
           WHERE e.project=? AND e.environment=?
           ORDER BY e.id DESC LIMIT ?""",
        (principal.project, principal.environment, limit),
    ).fetchall()
    return [{"execution": row["id"], "task": row["task"], "state": row["state"],
             "agent": row["agent"], "reason": row["reason"],
             "session": row["session"], "generation": row["generation"]}
            for row in rows]
