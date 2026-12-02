"""Host-wide admission for GitHub credentials with a shared quota subject."""

import secrets
import time

from .store import ServiceError, environment, identifier

CONSUMERS = {"source", "feedback", "core", "delivery", "upgrade", "macci"}
BUCKETS = {"core", "search", "code_search", "graphql"}
LEASE_SECONDS = 90
HOST_CONCURRENCY = 4
OPERATIONS = {"read", "write", "graphql"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS github_budget_bindings (
    project TEXT NOT NULL, environment TEXT NOT NULL, consumer TEXT NOT NULL, subject TEXT NOT NULL,
    PRIMARY KEY (project, environment, consumer),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS github_budget_policies (
    subject TEXT PRIMARY KEY, reserved INTEGER NOT NULL, hold_until INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS github_budget_windows (
    subject TEXT NOT NULL, bucket TEXT NOT NULL,
    quota_limit INTEGER, remaining INTEGER, used INTEGER, reset INTEGER,
    expires INTEGER, hold_until INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subject, bucket)
);
CREATE TABLE IF NOT EXISTS github_budget_leases (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, environment TEXT NOT NULL, consumer TEXT NOT NULL,
    subject TEXT NOT NULL, bucket TEXT NOT NULL, operation TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS github_budget_live ON github_budget_leases(subject, bucket, expires);
CREATE TABLE IF NOT EXISTS github_budget_stats (
    project TEXT NOT NULL, environment TEXT NOT NULL, consumer TEXT NOT NULL, bucket TEXT NOT NULL,
    operation TEXT NOT NULL, subject TEXT NOT NULL,
    admitted INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
    denied INTEGER NOT NULL DEFAULT 0, cache_hits INTEGER NOT NULL DEFAULT 0,
    primary_limited INTEGER NOT NULL DEFAULT 0, secondary_limited INTEGER NOT NULL DEFAULT 0,
    permission_denied INTEGER NOT NULL DEFAULT 0, network_errors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, environment, consumer, bucket, operation, subject)
);
"""


def bind(db, project, env, consumer, subject, reserve):
    project, env, subject = identifier(project), environment(env), identifier(subject)
    if (not isinstance(consumer, str) or consumer not in CONSUMERS or type(reserve) is not int or not 0 <= reserve <= 1000):
        raise ServiceError(400, "invalid budget binding")
    if not db.execute("SELECT 1 FROM applications WHERE project=? AND environment=?", (project, env)).fetchone():
        raise ServiceError(404, "application is not registered")
    db.execute("""INSERT INTO github_budget_policies (subject,reserved) VALUES (?, ?)
               ON CONFLICT(subject) DO UPDATE SET reserved=excluded.reserved""", (subject, reserve))
    db.execute("""INSERT INTO github_budget_bindings VALUES (?, ?, ?, ?)
               ON CONFLICT(project,environment,consumer) DO UPDATE SET subject=excluded.subject""",
               (project, env, consumer, subject))
    db.executemany("INSERT OR IGNORE INTO github_budget_windows (subject,bucket) VALUES (?,?)",
                   ((subject, bucket) for bucket in BUCKETS))
    return {"bound": True}


def caller(principal, consumer, bucket):
    if (not isinstance(consumer, str) or not isinstance(bucket, str) or consumer not in CONSUMERS or bucket not in BUCKETS
            or principal.macci != (consumer == "macci")):
        raise ServiceError(403, "GitHub budget consumer is out of scope")
    return principal.project, principal.environment, consumer, bucket


def record(db, key, field):
    if field not in {"admitted", "requests", "errors", "denied", "cache_hits", "primary_limited",
                     "secondary_limited", "permission_denied", "network_errors"}:
        raise ValueError("invalid metric")
    db.execute(f"""INSERT INTO github_budget_stats (project,environment,consumer,bucket,operation,subject,{field})
               VALUES (?, ?, ?, ?, ?, ?, 1)
               ON CONFLICT(project,environment,consumer,bucket,operation,subject) DO UPDATE SET {field}={field}+1""", key)


def reserve(db, principal, consumer, bucket, operation, critical, *, now=None):
    key = caller(principal, consumer, bucket)
    if type(critical) is not bool or not isinstance(operation, str) or operation not in OPERATIONS:
        raise ServiceError(400, "invalid request priority")
    critical = critical and consumer in {"feedback", "delivery", "macci", "upgrade"}
    now = int(time.time()) if now is None else now
    policy = db.execute("""SELECT b.subject, p.reserved, p.hold_until FROM github_budget_bindings b
                        JOIN github_budget_policies p ON p.subject=b.subject
                        WHERE b.project=? AND b.environment=? AND b.consumer=?""", key[:3]).fetchone()
    if policy is None:
        raise ServiceError(404, "GitHub budget subject is not provisioned")
    subject = policy["subject"]
    metric = *key, operation, subject
    db.execute("DELETE FROM github_budget_leases WHERE expires<=?", (now,))
    row = db.execute("SELECT * FROM github_budget_windows WHERE subject=? AND bucket=?", (subject, bucket)).fetchone()
    live = db.execute("""SELECT project, environment FROM github_budget_leases
                       WHERE subject=? AND bucket=?""", (subject, bucket)).fetchall()
    wait, reason = 0, ""
    if row and row["hold_until"] > max(now, policy["hold_until"]):
        wait, reason = row["hold_until"], "cooldown"
    elif policy["hold_until"] > now:
        wait, reason = policy["hold_until"], "secondary-limit"
    elif (row and row["expires"] and row["expires"] > now and row["remaining"] is not None
          and row["remaining"] <= (0 if critical else policy["reserved"])):
        wait, reason = row["expires"], "reserved" if row["remaining"] else "exhausted"
    elif len(live) >= (HOST_CONCURRENCY if critical else HOST_CONCURRENCY - 1) or sum(
            (entry["project"], entry["environment"]) == key[:2] for entry in live) >= (2 if critical else 1):
        wait, reason = now + 3, "concurrency"
    if wait:
        record(db, metric, "denied")
        return {"admitted": False, "reason": reason, "retry_at": wait}
    token = secrets.token_urlsafe(24)
    db.execute("INSERT INTO github_budget_leases VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (token, *key[:3], subject, bucket, operation, now + LEASE_SECONDS))
    if row and row["expires"] and row["expires"] > now and row["remaining"] is not None:
        db.execute("UPDATE github_budget_windows SET remaining=remaining-1 WHERE subject=? AND bucket=?",
                   (subject, bucket))
    record(db, metric, "admitted")
    return {"admitted": True, "lease": token}


def finish(db, principal, lease, observation, *, now=None):
    now = int(time.time()) if now is None else now
    if not isinstance(lease, str) or not isinstance(observation, dict):
        raise ServiceError(400, "invalid budget observation")
    row = db.execute("SELECT * FROM github_budget_leases WHERE id=?", (lease,)).fetchone()
    if row is None:
        return {"recorded": False}
    key = caller(principal, row["consumer"], row["bucket"])
    if key[:2] != (row["project"], row["environment"]):
        raise ServiceError(403, "budget lease is out of scope")
    if row["expires"] <= now:
        return {"recorded": False}
    allowed = {"limit", "remaining", "used", "reset", "expires", "retry_at", "status", "throttle"}
    if not observation.keys() <= allowed or any(
            type(value) is not int or not 0 <= value <= 2**53 - 1 for value in observation.values()):
        raise ServiceError(400, "invalid budget observation")
    db.execute("DELETE FROM github_budget_leases WHERE id=?", (lease,))
    metric = *key, row["operation"], row["subject"]
    record(db, metric, "requests")
    bucket_key = row["subject"], row["bucket"]
    status = observation.get("status", 0)
    throttle = observation.get("throttle", 0)
    if status < 200 or status >= 400:
        record(db, metric, "errors")
    if status == 304:
        record(db, metric, "cache_hits")
    elif status == 0:
        record(db, metric, "network_errors")
    elif throttle == 1:
        record(db, metric, "primary_limited")
    elif throttle == 2:
        record(db, metric, "secondary_limited")
    elif status == 403:
        record(db, metric, "permission_denied")
    db.execute("INSERT OR IGNORE INTO github_budget_windows (subject,bucket) VALUES (?,?)", bucket_key)
    reset, expires = observation.get("reset"), observation.get("expires")
    remaining, limit = observation.get("remaining"), observation.get("limit")
    if (reset and expires and now < expires <= now + 86400
            and remaining is not None and limit is not None and remaining <= limit):
        db.execute("""UPDATE github_budget_windows
                   SET quota_limit=?, remaining=CASE WHEN reset=? AND remaining IS NOT NULL
                         THEN min(remaining,?) ELSE ? END,
                       used=CASE WHEN reset=? AND used IS NOT NULL AND ? IS NOT NULL
                         THEN max(used,?) ELSE ? END, reset=?, expires=?
                   WHERE subject=? AND bucket=? AND (reset IS NULL OR reset<=?)""",
                   (limit, reset, remaining, remaining, reset, observation.get("used"),
                    observation.get("used"), observation.get("used"), reset, expires, *bucket_key, reset))
    retry = observation.get("retry_at", 0)
    if status in {403, 429} and now < retry <= now + 86400:
        if throttle == 2:
            db.execute("UPDATE github_budget_policies SET hold_until=max(hold_until,?) WHERE subject=?",
                       (retry, row["subject"]))
        else:
            db.execute("UPDATE github_budget_windows SET hold_until=max(hold_until,?) WHERE subject=? AND bucket=?",
                       (retry, *bucket_key))
    return {"recorded": True}


def cache_hit(db, principal, consumer, bucket):
    key = caller(principal, consumer, bucket)
    binding = db.execute("SELECT subject FROM github_budget_bindings WHERE project=? AND environment=? AND consumer=?",
                         key[:3]).fetchone()
    if binding is None:
        raise ServiceError(404, "GitHub budget subject is not provisioned")
    record(db, (*key, "read", binding["subject"]), "cache_hits")
    return {"recorded": True}


def status(db, principal=None):
    if principal is None:
        where, arguments = "", ()
        columns = "b.project,b.environment,b.consumer,b.subject"
    else:
        where, arguments = "WHERE b.project=? AND b.environment=?", (principal.project, principal.environment)
        columns = "b.consumer"
    windows = db.execute(f"""SELECT DISTINCT {columns}, w.bucket, w.quota_limit AS 'limit',
                         CASE WHEN w.expires > unixepoch() THEN w.remaining END AS remaining, w.used, w.reset,
                         max(p.hold_until, coalesce(w.hold_until,0), CASE WHEN w.remaining <= p.reserved
                             AND b.consumer IN ('source','core','feedback','upgrade')
                             THEN coalesce(w.expires,0) ELSE 0 END) AS retry_at
                         FROM github_budget_bindings b
                         JOIN github_budget_policies p ON p.subject=b.subject
                         LEFT JOIN github_budget_windows w ON b.subject=w.subject {where}
                         ORDER BY b.consumer,w.bucket""", arguments)
    subject = ", b.subject" if principal is None else ""
    metrics = db.execute(f"""SELECT b.project,b.environment,b.consumer,b.bucket,b.operation,
                         sum(b.admitted) AS admitted,sum(b.requests) AS requests,sum(b.errors) AS errors,
                         sum(b.denied) AS denied,sum(b.cache_hits) AS cache_hits,
                         sum(b.primary_limited) AS primary_limited,sum(b.secondary_limited) AS secondary_limited,
                         sum(b.permission_denied) AS permission_denied,sum(b.network_errors) AS network_errors,
                         p.repository {subject}
                         FROM github_budget_stats b JOIN projects p ON p.id=b.project {where}
                         GROUP BY b.project,b.environment,b.consumer,b.bucket,b.operation {subject}""", arguments)
    return {"windows": [dict(row) for row in windows], "metrics": [dict(row) for row in metrics]}
