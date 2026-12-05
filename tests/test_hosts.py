"""W15-A host registry tests: fencing, ownership exclusivity, expiry."""
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "agent_service"))
import hosts as h


class Principal:
    def __init__(self):
        self.controller = True
        self.agent = None
        self.macci = False
        self.project = None
        self.environment = None
        self.enrolled = True
        self.host = "local-host"


@pytest.fixture
def db(tmp_path):
    from deploy.agent_service import store as store_module
    from deploy.agent_service import execution, macci, budget
    database = sqlite3.connect(str(tmp_path / "state.sqlite3"))
    database.row_factory = sqlite3.Row
    for statement in (store_module.SCHEMA + macci.SCHEMA + execution.SCHEMA + budget.SCHEMA + h.SCHEMA).split(";"):
        if statement.strip():
            database.execute(statement)
    database.execute("INSERT INTO host (identity, controller) VALUES ('local-host', 'd')")
    database.execute("INSERT INTO accounts (id, concurrency) VALUES ('a', 2)")
    database.execute("INSERT INTO projects (id, repository) VALUES ('web', 'r/w')")
    database.execute("INSERT INTO projects (id, repository) VALUES ('other', 'r/o')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('other', 'preview')")
    database.commit()
    return database, Principal()


def test_register_and_status(db):
    database, principal = db
    h.register(database, principal, "host-a", "0.8.0", ["agent", "macci"], {"web": "preview"})
    status = h.status(database, principal)
    assert status["host-a"]["identity"] == "local-host"
    assert set(status["host-a"]["capabilities"]) == {"agent", "macci"}
    assert status["host-a"]["online"] is True
    assert status["host-a"]["projects"] == [{"project": "web", "environment": "preview", "ownership_generation": 1}]


def test_ownership_is_exclusive_and_fenced(db):
    database, principal = db
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {"web": "preview"})
    with pytest.raises(h.HostsError, match="fenced to another host"):
        h.register(database, principal, "host-b", "0.8.0", ["agent"], {"web": "preview"})
    h.register(database, principal, "host-b", "0.8.0", ["macci"], {"other": "preview"})
    assert "host-b" in h.status(database, principal)
    # Re-registration bumps the ownership generation.
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {"web": "preview"})
    assert h.status(database, principal, "host-a")["projects"][0]["ownership_generation"] == 2


def test_heartbeat_and_lease_expiry(db):
    database, principal = db
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {})
    h.heartbeat(database, principal, "host-a")
    now = int(time.time())
    assert h.fenced(database, principal, now=now) == []
    assert [row["id"] for row in h.fenced(database, principal, now=now + h.LEASE_TTL + 10)] == ["host-a"]
    expired = h.reconcile(database, principal, now=now + h.LEASE_TTL + 10)
    assert expired["expired"] == ["host-a"]
    assert h.status(database, principal)["host-a"]["enabled"] is False
    with pytest.raises(h.HostsError, match="disabled"):
        h.heartbeat(database, principal, "host-a")


def test_invalid_inputs_rejected(db):
    database, principal = db
    with pytest.raises(h.HostsError):
        h.register(database, principal, "Bad Host", "0.8.0", ["agent"], {})
    with pytest.raises(h.HostsError):
        h.register(database, principal, "host-a", "0.8.0", ["teleport"], {})
    with pytest.raises(h.HostsError):
        h.register(database, principal, "host-a", "0.8.0", ["agent"], {"bad": ""})


def test_owns_fence_matrix(db, monkeypatch):
    database, principal = db
    now = int(time.time())
    assert h.owns(database, None, "web", "preview", now) is None
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {"web": "preview"})
    assert h.owns(database, "host-a", "web", "preview", now) is True
    assert h.owns(database, "host-b", "web", "preview", now) is False
    assert h.owns(database, None, "web", "preview", now) is False
    assert h.owns(database, "host-a", "web", "preview", now + h.LEASE_TTL + 10) is False
    assert h.owns(database, "host-a", "other", "preview", now) is None


def test_current_host_id_reads_env(monkeypatch):
    monkeypatch.setenv("BASE_HOST_ID", "host-a")
    assert h.current_host_id() == "host-a"
    monkeypatch.setenv("BASE_HOST_ID", "bad host")
    assert h.current_host_id() is None
    monkeypatch.delenv("BASE_HOST_ID")
    assert h.current_host_id() is None


def test_claim_respects_host_fence(db, monkeypatch):
    """A fenced application yields host_identity_required/fenced_to_other_host,
    never a silent assignment."""
    database, principal = db
    from deploy.agent_service import execution
    now = int(time.time())
    principal.agent = "agent-1"
    database.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'a', 1)")
    database.execute("INSERT INTO executor_grants (agent, project, environment) VALUES ('agent-1', 'web', 'preview')")
    database.execute("INSERT INTO events (project, environment, source, event_id, task, document) VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    database.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    database.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state) VALUES ('web', 'preview', 't1', 1, 'open', NULL, 'pending')")
    database.commit()
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {})
    h.register(database, principal, "host-b", "0.8.0", ["agent"], {})
    h.transfer(database, principal, "web", "preview", "host-b")
    monkeypatch.setenv("BASE_HOST_ID", "host-a")
    result = execution.claim(database, principal)
    assert result["assignment"] is None and result["reason"] == "fenced_to_other_host"
    monkeypatch.delenv("BASE_HOST_ID")
    result = execution.claim(database, principal)
    assert result["assignment"] is None and result["reason"] == "host_identity_required"
    # Ownership transfer (controller-only in production) then owner claim.
    h.transfer(database, principal, "web", "preview", "host-a")
    monkeypatch.setenv("BASE_HOST_ID", "host-a")
    result = execution.claim(database, principal)
    assert result.get("assignment") and result["assignment"]["id"] == 1


def test_lifecycle_fence_covers_heartbeat_and_finish(db, monkeypatch):
    """Ownership loss must block heartbeat/results, not only claim."""
    database, principal = db
    from deploy.agent_service import execution
    principal.agent = "agent-1"
    database.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'a', 1)")
    database.execute("INSERT INTO executor_grants (agent, project, environment) VALUES ('agent-1', 'web', 'preview')")
    database.execute("INSERT INTO events (project, environment, source, event_id, task, document) VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    database.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    database.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state) VALUES ('web', 'preview', 't1', 1, 'open', NULL, 'pending')")
    database.commit()
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {"web": "preview"})
    h.register(database, principal, "host-b", "0.8.0", ["agent"], {})
    monkeypatch.setenv("BASE_HOST_ID", "host-a")
    assignment = execution.claim(database, principal)["assignment"]
    fence = {"job": assignment["id"], "generation": assignment["generation"], "lease": assignment["lease"]}
    # Ownership transfers away while the execution is leased (authorized path).
    h.transfer(database, principal, "web", "preview", "host-b")
    with pytest.raises(Exception, match="fenced to another host"):
        execution.heartbeat(database, principal, fence["job"], fence["generation"], fence["lease"], None)
    with pytest.raises(Exception, match="fenced to another host"):
        execution.finish(database, principal, fence["job"], fence["generation"], fence["lease"], "completed")
    # Transfer back: the generation advanced, so the old lease stays invalid.
    h.transfer(database, principal, "web", "preview", "host-a")
    with pytest.raises(Exception, match="ownership generation"):
        execution.finish(database, principal, fence["job"], fence["generation"], fence["lease"], "completed")


def test_ownership_generation_is_bound_to_the_lease(db, monkeypatch):
    """A generation bump (transfer away and back) invalidates the old lease."""
    database, principal = db
    from deploy.agent_service import execution
    principal.agent = "agent-1"
    database.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'a', 1)")
    database.execute("INSERT INTO executor_grants (agent, project, environment) VALUES ('agent-1', 'web', 'preview')")
    database.execute("INSERT INTO events (project, environment, source, event_id, task, document) VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    database.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    database.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state) VALUES ('web', 'preview', 't1', 1, 'open', NULL, 'pending')")
    database.commit()
    h.register(database, principal, "host-a", "0.8.0", ["agent"], {"web": "preview"})
    h.register(database, principal, "host-b", "0.8.0", ["agent"], {})
    monkeypatch.setenv("BASE_HOST_ID", "host-a")
    assignment = execution.claim(database, principal)["assignment"]
    fence = {"job": assignment["id"], "generation": assignment["generation"], "lease": assignment["lease"]}
    # Transfer away and back: same host name, newer ownership generation.
    h.transfer(database, principal, "web", "preview", "host-b")
    h.transfer(database, principal, "web", "preview", "host-a")
    with pytest.raises(Exception, match="ownership generation"):
        execution.heartbeat(database, principal, fence["job"], fence["generation"], fence["lease"], None)
    with pytest.raises(Exception, match="ownership generation"):
        execution.finish(database, principal, fence["job"], fence["generation"], fence["lease"], "completed")
