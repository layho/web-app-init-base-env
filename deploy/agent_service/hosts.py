"""Multi-host registration, capability records and ownership fencing (W15-A).

Extends the single-host agent service with an authorized host registry:
each host registers with its identity, capability/version/health evidence and
the project mappings it owns. Every execution lease is fenced to its owning
host and generation; a disconnected host's leases expire and its resources
are never re-dispatched while the fence holds. The local ledger never claims
to be a global budget: cross-host quota coordination stays the platform's
responsibility (registered, not fabricated).
"""
from __future__ import annotations

import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    id TEXT PRIMARY KEY, identity TEXT NOT NULL, registered INTEGER NOT NULL,
    version TEXT NOT NULL, capabilities TEXT NOT NULL, last_seen INTEGER NOT NULL,
    lease_expires INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS host_projects (
    host TEXT NOT NULL REFERENCES hosts(id), project TEXT NOT NULL,
    environment TEXT NOT NULL, ownership_generation INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
"""
CAPABILITIES = ("agent", "macci", "publisher", "maintenance", "network")
HEARTBEAT_GAP = 90
LEASE_TTL = 600


class HostsError(RuntimeError):
    pass


def valid_host_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}", value))


def valid_capabilities(value):
    return (isinstance(value, list) and set(value) <= set(CAPABILITIES)
            and len(set(value)) == len(value))


def register(db, principal, host_id, version, capabilities, ownership):
    """Controller-only registration; re-registration refreshes evidence."""
    if not valid_host_id(host_id):
        raise HostsError("invalid host id")
    if not isinstance(version, str) or not 1 <= len(version) <= 80:
        raise HostsError("invalid host version")
    if not valid_capabilities(capabilities):
        raise HostsError("invalid capabilities")
    if ownership is None or not isinstance(ownership, dict):
        raise HostsError("missing ownership mappings")
    for project, environment in ownership.items():
        if (not isinstance(project, str) or not isinstance(environment, str)
                or not project or not environment):
            raise HostsError("invalid ownership entry")
    now = int(time.time())
    identity = db.execute("SELECT identity FROM host").fetchone()["identity"]
    existing = db.execute("SELECT enabled FROM hosts WHERE id=?", (host_id,)).fetchone()
    if existing is None:
        db.execute(
            "INSERT INTO hosts (id, identity, registered, version, capabilities, last_seen, lease_expires, enabled)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (host_id, identity, now, version, ",".join(sorted(capabilities)), now, now + LEASE_TTL),
        )
    else:
        db.execute(
            """UPDATE hosts SET identity=?, version=?, capabilities=?, last_seen=?,
               lease_expires=?, enabled=1 WHERE id=?""",
            (identity, version, ",".join(sorted(capabilities)), now, now + LEASE_TTL, host_id),
        )
    for project, environment in ownership.items():
        holder = db.execute(
            "SELECT host, ownership_generation FROM host_projects WHERE project=? AND environment=?",
            (project, environment),
        ).fetchone()
        if holder is None:
            db.execute(
                "INSERT INTO host_projects (host, project, environment, ownership_generation) VALUES (?, ?, ?, 1)",
                (host_id, project, environment),
            )
        elif holder["host"] == host_id:
            db.execute(
                "UPDATE host_projects SET ownership_generation=ownership_generation+1 WHERE project=? AND environment=?",
                (project, environment),
            )
        else:
            raise HostsError(f"project {project}/{environment} is fenced to another host")
    return status(db, principal, host_id)


def transfer(db, principal, project, environment, to_host):
    """Controller-only ownership transfer: the generation always advances, so
    leases granted under the previous owner can never be resurrected."""
    if not valid_host_id(to_host):
        raise HostsError("invalid host id")
    row = db.execute(
        "SELECT enabled FROM hosts WHERE id=?", (to_host,),
    ).fetchone()
    if row is None or not row["enabled"]:
        raise HostsError("target host is not registered or disabled")
    holder = db.execute(
        "SELECT host, ownership_generation FROM host_projects WHERE project=? AND environment=?",
        (project, environment),
    ).fetchone()
    if holder is None:
        db.execute(
            "INSERT INTO host_projects (host, project, environment, ownership_generation) VALUES (?, ?, ?, 1)",
            (to_host, project, environment))
    elif holder["host"] == to_host:
        db.execute(
            "UPDATE host_projects SET ownership_generation=ownership_generation+1"
            " WHERE project=? AND environment=?", (project, environment))
    else:
        db.execute(
            "UPDATE host_projects SET host=?, ownership_generation=ownership_generation+1"
            " WHERE project=? AND environment=?", (to_host, project, environment))
    db.commit()
    return {"project": project, "environment": environment, "host": to_host}


def status(db, principal, host_id=None):
    if host_id is not None and not valid_host_id(host_id):
        raise HostsError("invalid host id")
    rows = db.execute(
        """SELECT id, identity, registered, version, capabilities, last_seen, lease_expires, enabled
           FROM hosts WHERE (? IS NULL OR id=?) ORDER BY id""",
        (host_id, host_id),
    ).fetchall()
    now = int(time.time())
    result = {}
    for row in rows:
        projects = db.execute(
            "SELECT project, environment, ownership_generation FROM host_projects WHERE host=? ORDER BY project",
            (row["id"],),
        ).fetchall()
        result[row["id"]] = {
            "identity": row["identity"], "version": row["version"],
            "capabilities": row["capabilities"].split(",") if row["capabilities"] else [],
            "last_seen": row["last_seen"], "lease_expires": row["lease_expires"],
            "enabled": bool(row["enabled"]), "online": now - row["last_seen"] <= HEARTBEAT_GAP,
            "projects": [dict(item) for item in projects],
        }
    return result if host_id is None else result.get(host_id, {})


def heartbeat(db, principal, host_id):
    if not valid_host_id(host_id):
        raise HostsError("invalid host id")
    row = db.execute("SELECT enabled FROM hosts WHERE id=?", (host_id,)).fetchone()
    if row is None or not row["enabled"]:
        raise HostsError("host is not registered or disabled")
    now = int(time.time())
    db.execute("UPDATE hosts SET last_seen=?, lease_expires=? WHERE id=?",
               (now, now + LEASE_TTL, host_id))
    return {"host": host_id, "last_seen": now, "lease_expires": now + LEASE_TTL}


def fenced(db, principal, now=None):
    """Hosts whose leases expired: disconnected, resources must not re-dispatch."""
    now = now or int(time.time())
    rows = db.execute("SELECT id, lease_expires FROM hosts WHERE enabled=1").fetchall()
    return [dict(row) for row in rows if row["lease_expires"] <= now]


def reconcile(db, principal, now=None):
    """Expired host leases are recorded, never silently resurrected."""
    expired = fenced(db, principal, now=now)
    for row in expired:
        db.execute("UPDATE hosts SET enabled=0 WHERE id=?", (row["id"],))
    return {"expired": [row["id"] for row in expired]}


def current_host_id():
    """The service's own registry id from BASE_HOST_ID; None = unregistered."""
    value = __import__("os").environ.get("BASE_HOST_ID", "").strip()
    if not value:
        return None
    return value if valid_host_id(value) else None


def owns(db, host_id, project, environment, now=None):
    """Fence check for scheduling: True when the host owns the application
    with a live lease; False when another host owns it; None when no mapping
    exists (legacy single-host mode, unfenced)."""
    holder = db.execute(
        "SELECT host FROM host_projects WHERE project=? AND environment=?",
        (project, environment),
    ).fetchone()
    if holder is None:
        return None
    if host_id is None or host_id != holder["host"]:
        return False
    row = db.execute(
        "SELECT enabled, lease_expires FROM hosts WHERE id=?", (host_id,),
    ).fetchone()
    now = now if now is not None else int(time.time())
    if row is None or not row["enabled"] or row["lease_expires"] <= now:
        return False
    return True
