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
