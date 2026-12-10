"""Durable host registration, resource configuration and source delivery."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

PROTOCOL = 1
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}\Z")
REPOSITORY = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+\Z")
TOKEN = re.compile(r"[a-zA-Z0-9_-]{43}\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS host (
    id INTEGER PRIMARY KEY CHECK (id = 1), identity TEXT NOT NULL,
    controller TEXT NOT NULL, concurrency INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, repository TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applications (
    project TEXT NOT NULL REFERENCES projects(id), environment TEXT NOT NULL,
    credential TEXT UNIQUE, enrolled INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1, suspended INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, environment)
);
CREATE TABLE IF NOT EXISTS sources (
    project TEXT NOT NULL REFERENCES projects(id), id TEXT NOT NULL,
    kind TEXT NOT NULL, location TEXT NOT NULL, scope TEXT NOT NULL, environment TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (project, id),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS source_cursors (
    project TEXT NOT NULL, source TEXT NOT NULL, since TEXT NOT NULL,
    PRIMARY KEY (project, source),
    FOREIGN KEY (project, source) REFERENCES sources(project, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS github_owner ON sources(location, scope)
    WHERE kind = 'github';
CREATE TABLE IF NOT EXISTS tasks (
    project TEXT NOT NULL REFERENCES projects(id), id TEXT NOT NULL,
    PRIMARY KEY (project, id)
);
CREATE TABLE IF NOT EXISTS source_tasks (
    project TEXT NOT NULL, source TEXT NOT NULL, external_id TEXT NOT NULL,
    task TEXT NOT NULL, PRIMARY KEY (project, source, external_id),
    FOREIGN KEY (project, source) REFERENCES sources(project, id),
    FOREIGN KEY (project, task) REFERENCES tasks(project, id)
);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL,
    environment TEXT NOT NULL, source TEXT NOT NULL, event_id TEXT NOT NULL,
    task TEXT NOT NULL, document TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project, source, event_id),
    FOREIGN KEY (project, task) REFERENCES tasks(project, id),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE INDEX IF NOT EXISTS pending_events
    ON events(project, environment, acknowledged, sequence);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, concurrency INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY, vendor TEXT NOT NULL, account TEXT NOT NULL
        REFERENCES accounts(id), model TEXT, effort TEXT, enabled INTEGER NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0
);
"""


class ServiceError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Principal:
    project: str | None = None
    environment: str | None = None
    enrolled: bool = False
    macci: bool = False
    agent: str | None = None

    @property
    def controller(self):
        return self.project is None and self.agent is None


def identifier(value):
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise ServiceError(400, "invalid identifier")
    return value


def environment(value):
    if value not in ("preview", "main", "standalone"):
        raise ServiceError(400, "invalid environment")
    return value


def repository(value):
    if not isinstance(value, str) or len(value) > 200 or REPOSITORY.fullmatch(value) is None:
        raise ServiceError(400, "invalid repository")
    if any(part in (".", "..") for part in value.split("/")):
        raise ServiceError(400, "invalid repository")
    return value.lower()


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def bounded_integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ServiceError(400, "invalid integer")
    return value


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def transaction(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self, host_id, controller_token=None, *, extensions=""):
        identifier(host_id)
        with self.transaction() as db:
            # Execute each DDL statement within the initialization transaction.
            for statement in (SCHEMA + extensions).split(";"):
                if statement.strip():
                    db.execute(statement)
            self._migrate(db)
            existing = db.execute("SELECT identity FROM host").fetchone()
            if existing:
                if existing["identity"] != host_id:
                    raise ServiceError(409, "host identity differs from persisted state")
                return
            if not isinstance(controller_token, str) or TOKEN.fullmatch(controller_token) is None:
                raise ServiceError(400, "first start requires a provisioned controller token")
            db.execute("INSERT INTO host (id, identity, controller) VALUES (1, ?, ?)",
                       (host_id, digest(controller_token)))

    def authenticate(self, db, token):
        if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
            raise ServiceError(401, "invalid credential")
        fingerprint = digest(token)
        control = db.execute("SELECT controller FROM host").fetchone()["controller"]
        if secrets.compare_digest(control, fingerprint):
            return Principal()
        app = db.execute(
            "SELECT project, environment, enrolled FROM applications WHERE credential = ?",
            (fingerprint,),
        ).fetchone()
        if app:
            return Principal(app["project"], app["environment"], bool(app["enrolled"]))
        runner = db.execute("SELECT project, environment FROM macci_credentials WHERE credential = ?",
                            (fingerprint,)).fetchone()
        if runner:
            return Principal(runner["project"], runner["environment"], macci=True)
        actor = db.execute("SELECT agent FROM executor_credentials WHERE credential = ?", (fingerprint,)).fetchone()
        if actor:
            return Principal(agent=actor["agent"])
        raise ServiceError(401, "invalid credential")

    def register(self, db, project, env, repo):
        project, env, repo = identifier(project), environment(env), repository(repo)
        db.execute("INSERT OR IGNORE INTO projects VALUES (?, ?)", (project, repo))
        existing = db.execute("SELECT repository FROM projects WHERE id = ?", (project,)).fetchone()
        if existing["repository"] != repo:
            raise ServiceError(409, "project repository differs from its registration")
        # A removed application stays in the table so execution history can
        # remain. Registering it again makes that row visible once more.
        db.execute(
            """INSERT INTO applications (project, environment) VALUES (?, ?)
               ON CONFLICT(project, environment) DO UPDATE SET
                 active = 1,
                 suspended = CASE WHEN applications.active = 0 THEN 0 ELSE applications.suspended END""",
            (project, env),
        )
        return {"project": project, "environment": env, "repository": repo}

    def credential(self, db, project, env, enabled):
        if type(enabled) is not bool:
            raise ServiceError(400, "invalid enabled value")
        token = secrets.token_urlsafe(32) if enabled else None
        result = db.execute(
            "UPDATE applications SET credential = ? WHERE project = ? AND environment = ?",
            (digest(token) if token else None, identifier(project), environment(env)),
        )
        if result.rowcount != 1:
            raise ServiceError(404, "application registration missing")
        return {"token": token}

    def identity(self, db, principal):
        repo = db.execute("SELECT repository FROM projects WHERE id = ?", (principal.project,)).fetchone()[0]
        host = db.execute("SELECT identity FROM host").fetchone()[0]
        return {"host": host, "project": principal.project, "environment": principal.environment,
                "repository": repo}

    def enroll(self, db, principal, repo, env):
        binding = self.identity(db, principal)
        if binding["repository"] != repository(repo) or binding["environment"] != environment(env):
            raise ServiceError(409, "installation differs from host registration")
        db.execute("UPDATE applications SET enrolled = 1 WHERE project = ? AND environment = ?",
                   (principal.project, principal.environment))
        return binding

    def source(self, db, project, source, kind, location, scope, env):
        project, source, scope = map(identifier, (project, source, scope))
        env = environment(env)
        if kind in ("github", "gitea"):
            scope = scope.lower()
            location = repository(location)
            registered = db.execute("SELECT repository FROM projects WHERE id = ?", (project,)).fetchone()
            if not registered or registered["repository"] != location:
                raise ServiceError(400, "issue source differs from project repository")
        elif kind in ("feedback", "custom"):
            if not isinstance(location, str) or len(location) > 1000:
                raise ServiceError(400, "invalid source URL")
            try:
                parsed = urlsplit(location)
            except ValueError as error:
                raise ServiceError(400, "invalid source URL") from error
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.query or parsed.fragment
                    or any(ch.isspace() for ch in location)):
                raise ServiceError(400, "invalid source URL")
        else:
            raise ServiceError(400, "invalid source kind")
        existing = db.execute(
            "SELECT kind, location, scope, environment FROM sources WHERE project = ? AND id = ?", (project, source),
        ).fetchone()
        if existing:
            if tuple(existing) != (kind, location, scope, env):
                # GitHub and Gitea name the same repository. Switching the
                # recorded kind is the formal source change; location stays.
                same_repo = (existing["kind"] in ("github", "gitea") and kind in ("github", "gitea")
                             and existing["location"] == location and existing["scope"] == scope
                             and existing["environment"] == env)
                if not same_repo:
                    raise ServiceError(409, "source identity is already registered with different settings")
                try:
                    db.execute("UPDATE sources SET kind = ? WHERE project = ? AND id = ?", (kind, project, source))
                except sqlite3.IntegrityError as error:
                    raise ServiceError(409, "source ownership or project registration conflict") from error
                self._audit(db, project, env, source, "source-kind", kind)
        else:
            try:
                db.execute(
                    """INSERT INTO sources (project, id, kind, location, scope, environment)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (project, source, kind, location, scope, env),
                )
            except sqlite3.IntegrityError as error:
                raise ServiceError(409, "source ownership or project registration conflict") from error
        return {"source": source}

    def _column(self, db, table, name):
        if table not in {"sources", "applications", "agents"}:
            raise ServiceError(500, "unknown registration table")
        return any(row[1] == name for row in db.execute(f"PRAGMA table_info({table})"))

    def _add_column(self, db, table, name, statement):
        if not self._column(db, table, name):
            db.execute(statement)

    def _migrate(self, db):
        """Keep older state databases able to disable, remove and record Gitea sources."""
        self._add_column(db, "sources", "enabled",
                         "ALTER TABLE sources ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
        self._add_column(db, "applications", "active",
                         "ALTER TABLE applications ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        self._add_column(db, "applications", "suspended",
                         "ALTER TABLE applications ADD COLUMN suspended INTEGER NOT NULL DEFAULT 0")
        self._add_column(db, "agents", "priority",
                         "ALTER TABLE agents ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        # First scheduling-aware startup backfills the documented defaults only
        # while no explicit policy row exists; later edits are never overwritten.
        if self._table(db, "scheduler_policy") and db.execute(
            "SELECT 1 FROM scheduler_policy WHERE id = 1"
        ).fetchone() is None:
            for prefix, value in (("deepseek", 0), ("grok", 1), ("codex", 2)):
                db.execute(
                    "UPDATE agents SET priority = ? WHERE priority = 0 AND LOWER(id) LIKE ?",
                    (value, prefix + "%"),
                )
        db.execute(
            """CREATE TABLE IF NOT EXISTS registration_audit (
               id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
               project TEXT NOT NULL, environment TEXT NOT NULL,
               subject TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL)"""
        )
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS gitea_owner ON sources(location, scope)
               WHERE kind = 'gitea'"""
        )
        # Only the foundation project's own preview/main issue source changes
        # kind. Other applications, including soak trials and Panel, stay as stored.
        rows = db.execute(
            """SELECT s.project, s.id, s.environment, s.location, s.scope FROM sources s
               JOIN projects p ON p.id = s.project
               WHERE s.project = ? AND p.repository = ? AND s.environment IN ('preview', 'main')
                 AND s.kind = 'github'""",
            ("base", "layho/web-app-init-base-env"),
        ).fetchall()
        for row in rows:
            # A conflicting Gitea owner must not stop the service from starting.
            clash = db.execute(
                """SELECT 1 FROM sources WHERE kind = 'gitea' AND location = ? AND scope = ?
                   AND NOT (project = ? AND id = ?)""",
                (row["location"], row["scope"], row["project"], row["id"]),
            ).fetchone()
            if clash:
                continue
            db.execute("UPDATE sources SET kind = 'gitea' WHERE project = ? AND id = ?",
                       (row["project"], row["id"]))
            self._audit(db, row["project"], row["environment"], row["id"], "source-kind", "gitea")

    def _audit(self, db, project, env, subject, action, detail):
        db.execute(
            """INSERT INTO registration_audit (at, project, environment, subject, action, detail)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             project, env, subject, action, detail[:200]),
        )

    def _table(self, db, name):
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
        ).fetchone() is not None

    def _protected_application(self, db, project):
        if project == "base" or "panel" in project.lower():
            return True
        row = db.execute("SELECT repository FROM projects WHERE id = ?", (project,)).fetchone()
        return bool(row and row["repository"] == "layho/web-app-init-base-env")

    def _busy(self, db, project, env, source=None):
        if self._table(db, "executions"):
            statement = """SELECT 1 FROM executions
                           WHERE project = ? AND environment = ? AND state IN ('pending', 'leased')"""
            arguments = [project, env]
            if source is not None:
                statement += " AND task IN (SELECT task FROM source_tasks WHERE project = ? AND source = ?)"
                arguments.extend((project, source))
            if db.execute(statement + " LIMIT 1", arguments).fetchone():
                return True
        if source is None and self._table(db, "macci_delivery_slots") and db.execute(
            "SELECT 1 FROM macci_delivery_slots WHERE project = ? AND environment = ? LIMIT 1",
            (project, env),
        ).fetchone():
            return True
        return False

    def _clear_dedicated_bindings(self, db, project, env):
        """Drop this application's own grants and bindings. Shared quota subjects stay."""
        db.execute(
            "UPDATE applications SET credential = NULL WHERE project = ? AND environment = ?",
            (project, env),
        )
        for table in ("executor_grants", "executor_autodevelop", "macci_credentials",
                      "github_budget_bindings", "github_budget_leases"):
            if self._table(db, table):
                db.execute(f"DELETE FROM {table} WHERE project = ? AND environment = ?", (project, env))

    def _require_application(self, db, project, env):
        row = db.execute(
            "SELECT active, suspended FROM applications WHERE project = ? AND environment = ?",
            (project, env),
        ).fetchone()
        if row is None:
            raise ServiceError(404, "application registration missing")
        return row

    def application_control(self, db, project, env, action):
        project, env = identifier(project), environment(env)
        if action not in ("disable", "enable", "remove"):
            raise ServiceError(400, "invalid application action")
        self._require_application(db, project, env)
        if self._protected_application(db, project) and action in ("disable", "remove"):
            raise ServiceError(409, "formal application cannot be disabled or removed")
        if action in ("disable", "remove") and self._busy(db, project, env):
            raise ServiceError(409, "running tasks must finish before this application changes")
        if action == "enable":
            db.execute(
                """UPDATE applications SET suspended = 0, active = 1
                   WHERE project = ? AND environment = ?""",
                (project, env),
            )
            db.execute(
                "UPDATE sources SET enabled = 1 WHERE project = ? AND environment = ?",
                (project, env),
            )
            self._audit(db, project, env, project, "application-enable", "scheduling restored")
            return {"project": project, "environment": env, "action": action}
        self._clear_dedicated_bindings(db, project, env)
        db.execute(
            "UPDATE sources SET enabled = 0 WHERE project = ? AND environment = ?",
            (project, env),
        )
        if action == "disable":
            db.execute(
                "UPDATE applications SET suspended = 1 WHERE project = ? AND environment = ?",
                (project, env),
            )
            self._audit(db, project, env, project, "application-disable",
                        "dedicated bindings revoked; history retained")
            return {"project": project, "environment": env, "action": action}
        if self._table(db, "source_cursors"):
            db.execute(
                """DELETE FROM source_cursors WHERE project = ? AND source IN
                   (SELECT id FROM sources WHERE project = ? AND environment = ?)""",
                (project, project, env),
            )
        if self._table(db, "source_tasks"):
            db.execute(
                """DELETE FROM source_tasks WHERE project = ? AND source IN
                   (SELECT id FROM sources WHERE project = ? AND environment = ?)""",
                (project, project, env),
            )
        db.execute("DELETE FROM sources WHERE project = ? AND environment = ?", (project, env))
        if self._table(db, "github_budget_stats"):
            db.execute(
                "DELETE FROM github_budget_stats WHERE project = ? AND environment = ?",
                (project, env),
            )
        db.execute(
            """UPDATE applications SET active = 0, suspended = 1, enrolled = 0
               WHERE project = ? AND environment = ?""",
            (project, env),
        )
        self._audit(db, project, env, project, "application-remove",
                    "registration hidden; executions and events retained")
        return {"project": project, "environment": env, "action": action}

    def source_control(self, db, project, source, env, action):
        project, source = identifier(project), identifier(source)
        env = environment(env)
        if action not in ("disable", "enable", "remove", "use_gitea"):
            raise ServiceError(400, "invalid source action")
        row = db.execute(
            "SELECT kind, location, scope, environment, enabled FROM sources WHERE project = ? AND id = ?",
            (project, source),
        ).fetchone()
        if row is None or row["environment"] != env:
            raise ServiceError(404, "source registration missing")
        protected = self._protected_application(db, project)
        if protected and action in ("disable", "remove"):
            raise ServiceError(409, "formal task source cannot be disabled or removed")
        if action == "use_gitea":
            if row["kind"] not in ("github", "gitea"):
                raise ServiceError(409, "only an issue source can switch to Gitea")
            if row["kind"] != "gitea":
                try:
                    db.execute("UPDATE sources SET kind = 'gitea' WHERE project = ? AND id = ?", (project, source))
                except sqlite3.IntegrityError as error:
                    raise ServiceError(409, "source ownership or project registration conflict") from error
                self._audit(db, project, env, source, "source-kind", "gitea")
            return {"source": source, "kind": "gitea"}
        if action == "enable":
            db.execute("UPDATE sources SET enabled = 1 WHERE project = ? AND id = ?", (project, source))
            self._audit(db, project, env, source, "source-enable", row["kind"])
            return {"source": source, "enabled": True}
        if action == "disable":
            db.execute("UPDATE sources SET enabled = 0 WHERE project = ? AND id = ?", (project, source))
            self._audit(db, project, env, source, "source-disable", row["kind"])
            return {"source": source, "enabled": False}
        if self._busy(db, project, env, source):
            raise ServiceError(409, "running tasks must finish before removal")
        if self._table(db, "source_cursors"):
            db.execute("DELETE FROM source_cursors WHERE project = ? AND source = ?", (project, source))
        if self._table(db, "source_tasks"):
            db.execute("DELETE FROM source_tasks WHERE project = ? AND source = ?", (project, source))
        db.execute("DELETE FROM sources WHERE project = ? AND id = ?", (project, source))
        self._audit(db, project, env, source, "source-remove", row["kind"])
        return {"source": source, "removed": True}

    def resource(self, db, data):
        fields = set(data)
        if fields == {"concurrency"}:
            db.execute("UPDATE host SET concurrency = ?", (bounded_integer(data["concurrency"], 256),))
        elif fields == {"account", "concurrency"}:
            db.execute("INSERT INTO accounts VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET concurrency = excluded.concurrency",
                       (identifier(data["account"]), bounded_integer(data["concurrency"], 256)))
        elif fields == {"agent", "vendor", "account", "model", "effort", "enabled"}:
            agent = identifier(data["agent"])
            account = identifier(data["account"])
            if db.execute("SELECT 1 FROM accounts WHERE id = ?", (account,)).fetchone() is None:
                raise ServiceError(409, "agent account is missing")
            if type(data["enabled"]) is not bool:
                raise ServiceError(400, "invalid enabled value")
            existing = db.execute("SELECT priority FROM agents WHERE id = ?", (agent,)).fetchone()
            priority = existing["priority"] if existing else self._default_agent_priority(db, agent)
            db.execute(
                """INSERT INTO agents (id, vendor, account, model, effort, enabled, priority)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET vendor = excluded.vendor, account = excluded.account,
                   model = excluded.model, effort = excluded.effort, enabled = excluded.enabled,
                   priority = agents.priority""",
                (agent, identifier(data["vendor"]), account,
                 identifier(data["model"]) if data["model"] is not None else None,
                 identifier(data["effort"]) if data["effort"] is not None else None,
                 data["enabled"], priority),
            )
        else:
            raise ServiceError(400, "invalid resource configuration")
        return self.resources(db)

    def resources(self, db):
        return {
            "concurrency": db.execute("SELECT concurrency FROM host").fetchone()[0],
            "accounts": [dict(row) for row in db.execute("SELECT * FROM accounts ORDER BY id")],
            "agents": [dict(row) for row in db.execute(
                "SELECT id, vendor, account, model, effort, enabled, priority FROM agents ORDER BY priority, id")],
        }

    @staticmethod
    def _default_agent_priority(db, agent):
        lowered = agent.lower()
        for prefix, priority in (("deepseek", 0), ("grok", 1), ("codex", 2)):
            if lowered.startswith(prefix):
                return priority
        row = db.execute("SELECT COALESCE(MAX(priority), -1) + 1 AS next FROM agents").fetchone()
        return max(0, int(row["next"]))

    @staticmethod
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

    def _scheduling(self, db):
        if not self._table(db, "scheduler_policy"):
            return {"parallel_enabled": 1, "max_parallel": 3, "quota_skip": 1,
                    "auto_recover": 1, "reassign_on_recovery_failure": 1}
        from .execution import policy as scheduling_policy
        return scheduling_policy(db)

    def _agent_runtime(self, db, agent):
        now = int(datetime.now(timezone.utc).timestamp())
        current = db.execute(
            """SELECT e.id, e.task, e.state, e.reason, e.session, e.generation,
                      event.document AS document, sessions.checkpoint AS progress
               FROM executions e
               JOIN events event ON event.sequence = e.source_sequence
               LEFT JOIN session_index sessions ON sessions.execution = e.id
               WHERE e.agent = ? AND e.state = 'leased'
               ORDER BY e.id DESC LIMIT 1""",
            (agent,),
        ).fetchone()
        cooldown = db.execute(
            """SELECT cooldown.until_epoch FROM executor_account_cooldowns cooldown
               JOIN agents a ON a.account = cooldown.account
               WHERE a.id = ? AND cooldown.until_epoch > ?""",
            (agent, now),
        ).fetchone()
        account = db.execute("SELECT account FROM agents WHERE id = ?", (agent,)).fetchone()
        account_active = 0
        account_capacity = 0
        if account is not None:
            account_active = db.execute(
                """SELECT COUNT(*) FROM executions e JOIN agents a ON a.id = e.agent
                   WHERE a.account = ? AND e.state = 'leased'""",
                (account["account"],),
            ).fetchone()[0]
            capacity = db.execute("SELECT concurrency FROM accounts WHERE id = ?",
                                  (account["account"],)).fetchone()
            account_capacity = int(capacity["concurrency"]) if capacity else 0
        provisioned = db.execute("SELECT 1 FROM executor_credentials WHERE agent = ?", (agent,)).fetchone()
        leased = db.execute("SELECT COUNT(*) FROM executions WHERE state = 'leased'").fetchone()[0]
        host_concurrency = db.execute("SELECT concurrency FROM host").fetchone()[0]
        scheduling = self._scheduling(db)
        max_parallel = int(scheduling["max_parallel"])
        status = "disabled"
        unavailable_reason = "实例已停用"
        view = {"quota_state": "unknown", "quota_resets_at": None}
        if account is not None:
            from .execution import quota_view
            view = quota_view(db, account["account"], now)
        agent_enabled = db.execute("SELECT enabled FROM agents WHERE id = ?", (agent,)).fetchone()
        if not agent_enabled or not agent_enabled["enabled"]:
            pass
        elif current is not None:
            status, unavailable_reason = "busy", None
        elif cooldown is not None and view["quota_state"] == "exhausted":
            status, unavailable_reason = "quota", "账户额度耗尽"
        elif cooldown is not None:
            status, unavailable_reason = "quota_unknown", "额度记录未知或已过期，未判定为耗尽"
        elif provisioned is None:
            status, unavailable_reason = "unprovisioned", "尚未签发执行凭据"
        elif leased >= min(host_concurrency, max_parallel):
            status, unavailable_reason = "capacity", "宿主并行任务数已满"
        elif account_active >= account_capacity:
            status, unavailable_reason = "capacity", "账户并发已满"
        else:
            status, unavailable_reason = "available", None
        last_event = db.execute(
            """SELECT activity.stage, e.reason FROM execution_activity activity
               JOIN executions e ON e.id = activity.execution
               WHERE e.agent = ? ORDER BY activity.sequence DESC LIMIT 1""",
            (agent,),
        ).fetchone()
        last_reason = None
        if last_event is not None:
            if last_event["stage"] in ("reassigned", "session_restored") and last_event["reason"]:
                last_reason = last_event["reason"]
            else:
                last_reason = last_event["stage"]
        title = self._task_title(current["document"]) if current is not None else None
        return {
            "status": status,
            "unavailable_reason": unavailable_reason,
            "claim_allowed": status == "available",
            "current_execution": current["id"] if current is not None else None,
            "current_task": current["task"] if current is not None else None,
            "current_task_title": title,
            "progress": current["progress"] if current is not None else None,
            "quota_retry_at": cooldown["until_epoch"] if cooldown is not None else None,
            "quota_state": view["quota_state"],
            "quota_resets_at": view["quota_resets_at"],
            "last_assignment_reason": last_reason,
        }

    def pool(self, db):
        resources = self.resources(db)
        resources["scheduling"] = self._scheduling(db)
        resources["agents"] = [dict(row, **self._agent_runtime(db, row["id"]))
                               for row in resources["agents"]]
        resources["applications"] = [dict(row) for row in db.execute(
            """SELECT a.project, a.environment, a.enrolled, a.suspended, p.repository
               FROM applications a JOIN projects p ON p.id=a.project
               WHERE a.active = 1 ORDER BY a.project, a.environment""",
        )]
        resources["grants"] = [dict(row) for row in db.execute(
            "SELECT project, environment, agent FROM executor_grants ORDER BY project, environment, agent",
        )]
        from .polling import schedule
        sources = []
        for row in db.execute(
            """SELECT s.project, s.environment, s.id, s.kind, s.location, s.scope, s.enabled, c.since
               FROM sources s JOIN applications a
                 ON a.project = s.project AND a.environment = s.environment
               LEFT JOIN source_cursors c ON c.project = s.project AND c.source = s.id
               WHERE a.active = 1
               ORDER BY s.project, s.environment, s.id""",
        ):
            item = dict(row)
            info = schedule(item.get("kind"), item.get("since"))
            if info is not None:
                item["poll_interval_seconds"] = info["interval_seconds"]
                item["next_trigger"] = info["next_trigger"]
            sources.append(item)
        resources["sources"] = sources
        resources["registration_audit"] = [dict(row) for row in db.execute(
            """SELECT at, project, environment, subject, action, detail FROM registration_audit
               ORDER BY id DESC LIMIT 20""",
        )]
        resources["cooldowns"] = [dict(row) for row in db.execute(
            "SELECT account, until_epoch FROM executor_account_cooldowns WHERE until_epoch>? ORDER BY account",
            (int(datetime.now(timezone.utc).timestamp()),),
        )]
        return resources


    def app_sources(self, db, principal):
        rows = db.execute(
            """SELECT s.id, s.kind, s.location, s.scope, s.enabled, c.since FROM sources s
               LEFT JOIN source_cursors c ON c.project = s.project AND c.source = s.id
               WHERE s.project = ? AND s.environment = ? ORDER BY s.id""",
            (principal.project, principal.environment),
        )
        return {"sources": [dict(row) for row in rows]}

    def record_cursor(self, db, principal, source, since):
        source = identifier(source)
        if not isinstance(since, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", since) is None:
            raise ServiceError(400, "invalid source cursor")
        if not any(row["id"] == source and row["kind"] in ("github", "gitea") and row["enabled"]
                   for row in self.app_sources(db, principal)["sources"]):
            raise ServiceError(404, "issue source is not authorized for this environment")
        try:
            time = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError as error:
            raise ServiceError(400, "invalid source cursor") from error
        if time > datetime.now(timezone.utc):
            raise ServiceError(400, "source cursor is in the future")
        db.execute(
            """INSERT INTO source_cursors VALUES (?, ?, ?)
               ON CONFLICT(project, source) DO UPDATE SET since = excluded.since
               WHERE source_cursors.since < excluded.since""",
            (principal.project, source, since),
        )
        return {"source": source}

    def ingest(self, db, principal, data):
        if set(data) != {"source", "event_id", "external_id", "payload"}:
            raise ServiceError(400, "invalid source event fields")
        source = identifier(data["source"])
        event_id = identifier(data["event_id"])
        external_id = identifier(data["external_id"])
        project, env = principal.project, principal.environment
        authorized = db.execute(
            "SELECT 1 FROM sources WHERE project = ? AND id = ? AND environment = ?",
            (project, source, env),
        ).fetchone()
        if authorized is None:
            raise ServiceError(404, "source is not authorized for this project")
        if not isinstance(data["payload"], dict):
            raise ServiceError(400, "event payload must be an object")
        document = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        if len(document) > 64_000:
            raise ServiceError(413, "event exceeds the stored representation limit")
        existing = db.execute(
            "SELECT sequence, environment, task, document FROM events WHERE project = ? AND source = ? AND event_id = ?",
            (project, source, event_id),
        ).fetchone()
        if existing:
            if existing["document"] != document or existing["environment"] != env:
                raise ServiceError(409, "event identity already used")
            return {"sequence": existing["sequence"], "task": existing["task"]}
        mapped = db.execute(
            "SELECT task FROM source_tasks WHERE project = ? AND source = ? AND external_id = ?",
            (project, source, external_id),
        ).fetchone()
        task = mapped["task"] if mapped else uuid4().hex
        if mapped is None:
            db.execute("INSERT INTO tasks VALUES (?, ?)", (project, task))
            db.execute("INSERT INTO source_tasks VALUES (?, ?, ?, ?)", (project, source, external_id, task))
        sequence = db.execute(
            "INSERT INTO events (project, environment, source, event_id, task, document) VALUES (?, ?, ?, ?, ?, ?)",
            (project, env, source, event_id, task, document),
        ).lastrowid
        return {"sequence": sequence, "task": task}

    def link_source(self, db, project, source, external_id, task):
        project, source, external_id, task = map(identifier, (project, source, external_id, task))
        try:
            db.execute("INSERT OR IGNORE INTO source_tasks VALUES (?, ?, ?, ?)",
                       (project, source, external_id, task))
        except sqlite3.IntegrityError as error:
            raise ServiceError(404, "source or target task is missing from this project") from error
        existing = db.execute(
            "SELECT task FROM source_tasks WHERE project = ? AND source = ? AND external_id = ?",
            (project, source, external_id),
        ).fetchone()
        if existing["task"] != task:
            raise ServiceError(409, "external task already has a different mapping")
        return {"task": task}

    def pending(self, db, principal):
        rows = db.execute(
            """SELECT sequence, task, document FROM events
               WHERE project = ? AND environment = ? AND acknowledged = 0
               ORDER BY sequence LIMIT 50""",
            (principal.project, principal.environment),
        )
        return {"events": [{"sequence": row["sequence"], "task": row["task"],
                            **json.loads(row["document"])} for row in rows]}

    def acknowledge(self, db, principal, sequence):
        result = db.execute(
            "UPDATE events SET acknowledged = 1 WHERE sequence = ? AND project = ? AND environment = ?",
            (bounded_integer(sequence, 2**63 - 1), principal.project, principal.environment),
        )
        if result.rowcount != 1:
            raise ServiceError(404, "event missing")
        return {"sequence": sequence}
