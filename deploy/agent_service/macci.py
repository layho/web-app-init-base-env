"""Direct MacCI receipts bound to exact registered Core candidates."""

import json
import re
import secrets
import sqlite3

from .execution import request_repair, superseded_check
from .store import ServiceError, bounded_integer, digest, environment, identifier, repository

SCHEMA = """
CREATE TABLE IF NOT EXISTS macci_credentials (
    project TEXT NOT NULL, environment TEXT NOT NULL, credential TEXT NOT NULL UNIQUE,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS macci_candidates (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, environment TEXT NOT NULL,
    task TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
    merge TEXT NOT NULL, tree TEXT NOT NULL, current INTEGER NOT NULL DEFAULT 1,
    UNIQUE (project, environment, pr, head, base, merge, tree),
    FOREIGN KEY (project, task) REFERENCES tasks(project, id),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE UNIQUE INDEX IF NOT EXISTS macci_current_task
    ON macci_candidates(project, environment, task) WHERE current = 1;
CREATE TABLE IF NOT EXISTS macci_delivery_slots (
    project TEXT NOT NULL, environment TEXT NOT NULL, task TEXT NOT NULL,
    candidate INTEGER NOT NULL REFERENCES macci_candidates(sequence),
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, task) REFERENCES tasks(project, id),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS delivery_projection (
    project TEXT NOT NULL, environment TEXT NOT NULL, merge TEXT NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS delivery_observations (
    project TEXT NOT NULL, environment TEXT NOT NULL, observed_at INTEGER NOT NULL,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS macci_results (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE, candidate INTEGER NOT NULL REFERENCES macci_candidates(sequence),
    document TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0
);
"""

SHA = re.compile(r"[0-9a-f]{40}\Z")
RUN = re.compile(r"[0-9a-f]{32}\Z")
EXACT = ("pr", "head", "base", "merge", "tree")
BINDING = ("repository", "project", "environment", "task", *EXACT)
FIELDS = {*BINDING, "run_id", "state", "phase", "started_at", "finished_at", "failures"}


def install_credential(db, project, env, enabled):
    project, env = identifier(project), environment(env)
    from .application_lifecycle import require_legacy_mutation_allowed
    require_legacy_mutation_allowed(db, project, env)
    if type(enabled) is not bool:
        raise ServiceError(400, "invalid enabled value")
    if not enabled:
        db.execute("DELETE FROM macci_credentials WHERE project = ? AND environment = ?", (project, env))
        return {"token": None}
    token = secrets.token_urlsafe(32)
    try:
        db.execute(
            """INSERT INTO macci_credentials VALUES (?, ?, ?)
               ON CONFLICT(project, environment) DO UPDATE SET credential = excluded.credential""",
            (project, env, digest(token)),
        )
    except sqlite3.IntegrityError as error:
        raise ServiceError(404, "application registration missing") from error
    return {"token": token}


def exact(data):
    bounded_integer(data["pr"], 2**31 - 1)
    if not all(isinstance(data[name], str) and SHA.fullmatch(data[name])
               for name in ("head", "base", "merge", "tree")):
        raise ServiceError(400, "invalid exact candidate")
    return tuple(data[name] for name in EXACT)


def register_candidate(db, data):
    if set(data) != set(BINDING):
        raise ServiceError(400, "invalid candidate binding")
    project, env, task = identifier(data["project"]), environment(data["environment"]), identifier(data["task"])
    from .application_lifecycle import require_legacy_mutation_allowed
    require_legacy_mutation_allowed(db, project, env)
    return _register_exact_candidate(db, data, project, env, task)


def _register_exact_candidate(db, data, project, env, task):
    candidate = exact(data)
    owner = db.execute(
        """SELECT p.repository FROM projects p JOIN events e ON e.project = p.id
           WHERE e.project = ? AND e.environment = ? AND e.task = ? LIMIT 1""",
        (project, env, task),
    ).fetchone()
    if owner is None or owner["repository"] != repository(data["repository"]):
        raise ServiceError(404, "task and repository are outside this environment")
    existing = db.execute(
        """SELECT sequence, task, current FROM macci_candidates
           WHERE project = ? AND environment = ? AND pr = ? AND head = ? AND base = ? AND merge = ? AND tree = ?""",
        (project, env, *candidate),
    ).fetchone()
    if existing:
        if existing["task"] != task or not existing["current"]:
            raise ServiceError(409, "candidate was already bound to another or superseded task")
        return {"candidate": existing["sequence"]}
    db.execute("UPDATE macci_candidates SET current = 0 WHERE project = ? AND environment = ? AND task = ?",
               (project, env, task))
    sequence = db.execute(
        """INSERT INTO macci_candidates (project, environment, task, pr, head, base, merge, tree)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (project, env, task, *candidate),
    ).lastrowid
    return {"candidate": sequence}


def runner_candidate(db, principal, data):
    if set(data) != {"repository", *EXACT}:
        raise ServiceError(400, "invalid candidate lookup")
    repo = repository(data["repository"])
    row = db.execute(
        """SELECT c.task FROM macci_candidates c JOIN projects p ON p.id = c.project
           WHERE c.project = ? AND c.environment = ? AND p.repository = ? AND c.current = 1
                 AND c.pr = ? AND c.head = ? AND c.base = ? AND c.merge = ? AND c.tree = ?""",
        (principal.project, principal.environment, repo, *exact(data)),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "exact candidate is not queued")
    return {"repository": repo, "project": principal.project, "environment": principal.environment,
            "task": row["task"], **{name: data[name] for name in EXACT}}


def result(db, principal, data):
    if set(data) != FIELDS:
        raise ServiceError(400, "invalid MacCI result fields")
    if (data["project"], data["environment"]) != (principal.project, principal.environment):
        raise ServiceError(403, "MacCI credential is out of scope")
    if not isinstance(data["run_id"], str) or RUN.fullmatch(data["run_id"]) is None:
        raise ServiceError(400, "invalid MacCI run identity")
    state, phase = data["state"], identifier(data["phase"])
    if state not in ("success", "failure", "error") or (state == "success") != (phase == "passed"):
        raise ServiceError(400, "inconsistent MacCI result")
    started = bounded_integer(data["started_at"], 2**63 - 1)
    finished = bounded_integer(data["finished_at"], 2**63 - 1)
    if started > finished or not isinstance(data["failures"], list) or len(data["failures"]) > 12:
        raise ServiceError(400, "invalid MacCI diagnostics")
    document = json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(document) > 12_000:
        raise ServiceError(413, "MacCI result exceeds size limit")
    existing = db.execute("SELECT sequence, document FROM macci_results WHERE run_id = ?", (data["run_id"],)).fetchone()
    if existing:
        if existing["document"] != document:
            raise ServiceError(409, "MacCI run already has a different result")
        return {"sequence": existing["sequence"]}
    candidate = db.execute(
        """SELECT c.sequence, c.task, c.current FROM macci_candidates c JOIN projects p ON p.id = c.project
           WHERE c.project = ? AND c.environment = ? AND p.repository = ?
                 AND c.pr = ? AND c.head = ? AND c.base = ? AND c.merge = ? AND c.tree = ?""",
        (principal.project, principal.environment, repository(data["repository"]), *exact(data)),
    ).fetchone()
    if candidate is None or candidate["task"] != data["task"]:
        raise ServiceError(409, "MacCI task does not match a registered exact candidate")
    sequence = db.execute("INSERT INTO macci_results (run_id, candidate, document) VALUES (?, ?, ?)",
                          (data["run_id"], candidate["sequence"], document)).lastrowid
    if candidate["current"]:
        request_repair(db, data, candidate["sequence"])
    return {"sequence": sequence}


def pending(db, principal):
    rows = db.execute(
        """SELECT r.sequence, r.document, c.current FROM macci_results r
           JOIN macci_candidates c ON c.sequence = r.candidate
           WHERE c.project = ? AND c.environment = ? AND r.acknowledged = 0
           ORDER BY r.sequence LIMIT 50""",
        (principal.project, principal.environment),
    )
    return {"results": [{"sequence": row["sequence"], "current": bool(row["current"]),
                         **json.loads(row["document"])} for row in rows]}


def acknowledge(db, principal, sequence):
    changed = db.execute(
        """UPDATE macci_results SET acknowledged = 1 WHERE sequence = ? AND candidate IN
           (SELECT sequence FROM macci_candidates WHERE project = ? AND environment = ?)""",
        (bounded_integer(sequence, 2**63 - 1), principal.project, principal.environment),
    )
    if changed.rowcount != 1:
        raise ServiceError(404, "MacCI receipt missing")
    return {"sequence": sequence}


def submit_checked_candidate(db, principal, job, data):
    job = bounded_integer(job, 2**63 - 1)
    row = db.execute(
        """SELECT c.head, c.delivered, e.task, p.repository FROM execution_checks c
           JOIN executions e ON e.id=c.execution JOIN projects p ON p.id=e.project
           WHERE e.project=? AND e.environment=? AND e.id=?""",
        (principal.project, principal.environment, job),
    ).fetchone()
    if row is None or not isinstance(data, dict) or set(data) != set(EXACT) or row["head"] != data["head"]:
        raise ServiceError(409, "candidate does not match a scoped local check")
    scope = principal.project, principal.environment
    if row["delivered"]:
        existing = db.execute(
            """SELECT sequence FROM macci_candidates
               WHERE project=? AND environment=? AND task=? AND pr=? AND head=? AND base=? AND merge=? AND tree=?""",
            (*scope, row["task"], *exact(data)),
        ).fetchone()
        if existing:
            return {"candidate": existing["sequence"]}
        raise ServiceError(409, "local check was already delivered for a different candidate")
    if superseded_check(db, principal, row["task"], job):
        raise ServiceError(409, "local check has been superseded")
    slot = db.execute(
        """SELECT d.project, d.task FROM macci_delivery_slots d JOIN projects p ON p.id=d.project
           WHERE p.repository=? AND d.environment=?""",
        (row["repository"], principal.environment),
    ).fetchone()
    if slot and (slot["project"], slot["task"]) != (principal.project, row["task"]):
        raise ServiceError(409, "another task owns the project delivery slot")
    # Application requests are fenced by authenticated generation in the
    # same transaction. Scope comes from that principal and its checked job.
    result = _register_exact_candidate(db, {**data, "repository": row["repository"]},
                                       principal.project, principal.environment, row["task"])
    db.execute(
        """INSERT INTO macci_delivery_slots VALUES (?, ?, ?, ?)
           ON CONFLICT(project, environment) DO UPDATE SET candidate=excluded.candidate""",
        (*scope, row["task"], result["candidate"]),
    )
    db.execute("UPDATE execution_checks SET delivered=1 WHERE execution=?", (job,))
    # A failed integration/retry attempt is not the task's delivery state once
    # an exact candidate has been delivered. Keep the execution history, but
    # stop projecting that intermediate failure as the latest task failure.
    db.execute(
        """UPDATE executions SET state='stopped', reason='superseded_by_delivery'
           WHERE project=? AND environment=? AND task=? AND id<>?
             AND state='failed' AND trigger LIKE 'integration-%'""",
        (principal.project, principal.environment, row["task"], job),
    )
    return result


def confirm_published(db, principal, merge):
    if not isinstance(merge, str) or SHA.fullmatch(merge) is None:
        raise ServiceError(400, "invalid published merge SHA")
    changed = db.execute(
        """DELETE FROM macci_delivery_slots WHERE project=? AND environment=? AND candidate IN (
               SELECT c.sequence FROM macci_candidates c JOIN macci_results r ON r.candidate=c.sequence
               WHERE c.merge=? AND c.current=1 AND json_extract(r.document, '$.state')='success'
           )""", (principal.project, principal.environment, merge),
    ).rowcount
    return {"released": bool(changed)}


def release_satisfied_slot(db, project, environment):
    """Release a slot that can no longer be the active delivery.

    A success receipt on the slot's own current candidate is one case. A
    candidate that is no longer current, or a slot whose candidate row is
    gone, is the other: confirm_published only matches current=1, so those
    rows would otherwise hide every later check. Listing the queue is the
    reconciliation point. The foundation bridge does not run the isolated
    Main publisher.
    """
    db.execute(
        """DELETE FROM macci_delivery_slots WHERE project=? AND environment=? AND (
               candidate IN (
                   SELECT c.sequence FROM macci_candidates c JOIN macci_results r ON r.candidate=c.sequence
                   WHERE c.sequence=macci_delivery_slots.candidate AND c.project=macci_delivery_slots.project
                     AND c.environment=macci_delivery_slots.environment AND c.current=1
                     AND json_extract(r.document, '$.state')='success'
               )
               OR candidate IN (
                   SELECT c.sequence FROM macci_candidates c
                   WHERE c.sequence=macci_delivery_slots.candidate AND c.project=macci_delivery_slots.project
                     AND c.environment=macci_delivery_slots.environment AND c.current=0
               )
               OR NOT EXISTS (
                   SELECT 1 FROM macci_candidates c WHERE c.sequence=macci_delivery_slots.candidate
               )
           )""",
        (project, environment),
    )


def held_slot(db, principal):
    """The current candidate still holding this project's delivery slot, if any."""
    row = db.execute(
        """SELECT c.pr, c.head, c.base, c.merge, c.tree FROM macci_delivery_slots d
           JOIN macci_candidates c ON c.sequence=d.candidate
           WHERE d.project=? AND d.environment=? AND c.project=d.project
             AND c.environment=d.environment AND c.current=1""",
        (principal.project, principal.environment),
    ).fetchone()
    if row is None:
        return None
    return {"pr": row["pr"], "head": row["head"], "base": row["base"],
            "merge": row["merge"], "tree": row["tree"]}


def record_actions_receipt(db, principal, pr, head, base, merge, tree, run_id):
    """Store one Actions success that matches a delivered current candidate.

    The legacy test runner posts macci/results only after it resolves a candidate.
    Gitea registers that candidate once Preview already contains the tested merge,
    so the runner never sees it. The receipt is still the exact-candidate status.
    A run is stored once; a different document for the same run is rejected.
    """
    if type(pr) is not int or not 1 <= pr <= 1_000_000_000:
        raise ServiceError(400, "invalid actions pull request")
    for name, value in (("head", head), ("base", base), ("merge", merge), ("tree", tree)):
        if not isinstance(value, str) or SHA.fullmatch(value) is None:
            raise ServiceError(400, "invalid actions " + name)
    if not isinstance(run_id, str) or re.fullmatch(r"[1-9][0-9]{0,11}", run_id) is None:
        raise ServiceError(400, "invalid actions run")
    row = db.execute(
        """SELECT c.sequence, c.task, p.repository FROM macci_candidates c
           JOIN projects p ON p.id=c.project
           WHERE c.project=? AND c.environment=? AND c.current=1
             AND c.pr=? AND c.head=? AND c.base=? AND c.merge=? AND c.tree=?""",
        (principal.project, principal.environment, pr, head, base, merge, tree),
    ).fetchone()
    if row is None:
        raise ServiceError(409, "actions receipt does not match a current candidate")
    delivered = db.execute(
        """SELECT 1 FROM execution_checks c JOIN executions e ON e.id=c.execution
           WHERE e.project=? AND e.environment=? AND e.task=? AND c.delivered=1
             AND (c.head=? OR EXISTS (
                 SELECT 1 FROM macci_delivery_slots d
                 WHERE d.project=e.project AND d.environment=e.environment
                   AND d.task=e.task AND d.candidate=?
             ))""",
        (principal.project, principal.environment, row["task"], head, row["sequence"]),
    ).fetchone()
    if delivered is None:
        raise ServiceError(409, "actions receipt is not a delivered check")
    stored_run = format(int(run_id), "032x")
    document = json.dumps({
        "base": base, "environment": principal.environment, "failures": [],
        "finished_at": 1, "head": head, "merge": merge, "phase": "passed",
        "pr": pr, "project": principal.project, "repository": row["repository"],
        "run_id": stored_run, "started_at": 1, "state": "success",
        "task": row["task"], "tree": tree,
    }, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    existing = db.execute(
        "SELECT sequence, document FROM macci_results WHERE run_id=?", (stored_run,),
    ).fetchone()
    if existing:
        if existing["document"] != document:
            raise ServiceError(409, "MacCI run already has a different result")
        return {"sequence": existing["sequence"]}
    sequence = db.execute(
        "INSERT INTO macci_results (run_id, candidate, document) VALUES (?, ?, ?)",
        (stored_run, row["sequence"], document),
    ).lastrowid
    return {"sequence": sequence}


def delivery_status(db, principal, *, fresh=True):
    row = db.execute(
        """SELECT d.merge, d.state, coalesce(o.observed_at >= unixepoch() - 120, 0) AS fresh
           FROM delivery_projection d LEFT JOIN delivery_observations o USING (project, environment)
           WHERE d.project=? AND d.environment=?""", (principal.project, principal.environment),
    ).fetchone()
    if row is None:
        return {"delivery": None}
    state = row["state"]
    if fresh and not row["fresh"]:
        state = {"preview": "recovering", "accepted": "recovering_accepted"}.get(state, state)
    return {"delivery": {"merge": row["merge"], "state": state}}


def accept_delivery(db, principal, merge):
    current = delivery_status(db, principal)["delivery"]
    if current is None or current["merge"] != merge or current["state"] not in ("preview", "accepted", "complete"):
        raise ServiceError(409, "acceptance does not match the verified Preview deployment")
    if current["state"] == "preview":
        db.execute("UPDATE delivery_projection SET state='accepted' WHERE project=? AND environment=?",
                   (principal.project, principal.environment))
    return delivery_status(db, principal)


def report_delivery(db, principal, merge, state):
    if (principal.environment != "preview" or not isinstance(merge, str) or SHA.fullmatch(merge) is None
            or state not in ("preview", "recovering", "changed", "complete")):
        raise ServiceError(400, "invalid delivery projection")
    scope = principal.project, principal.environment
    tested = db.execute(
        """SELECT 1 FROM macci_candidates c JOIN macci_results r ON r.candidate=c.sequence
           WHERE c.project=? AND c.environment=? AND c.merge=? AND c.current=1
             AND json_extract(r.document, '$.state')='success' LIMIT 1""", (*scope, merge),
    ).fetchone()
    if not tested:
        raise ServiceError(409, "delivery does not match a verified MacCI result")
    current = delivery_status(db, principal, fresh=False)["delivery"]
    if state == "complete" and (
        not current or current["merge"] != merge or current["state"] not in ("accepted", "complete")
    ):
        raise ServiceError(409, "Main deployment requires exact acceptance")
    if current and current["merge"] != merge and current["state"] != "complete":
        raise ServiceError(409, "another Preview owns the delivery slot")
    if state == "preview":
        db.execute("""INSERT INTO delivery_observations VALUES (?, ?, unixepoch())
                   ON CONFLICT(project, environment) DO UPDATE SET observed_at=excluded.observed_at""", scope)
    if current and current["merge"] == merge:
        previous = current["state"]
        if previous == "complete":
            return delivery_status(db, principal)
        if state == "preview" and previous in ("accepted", "recovering_accepted"):
            state = "accepted"
        elif state == "recovering":
            if previous in ("accepted", "recovering_accepted"):
                state = "recovering_accepted"
            elif previous == "changed":
                state = "changed"
    db.execute(
        """INSERT INTO delivery_projection VALUES (?, ?, ?, ?)
           ON CONFLICT(project, environment) DO UPDATE SET merge=excluded.merge, state=excluded.state""",
        (*scope, merge, state),
    )
    return delivery_status(db, principal)
