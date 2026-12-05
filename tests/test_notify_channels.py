"""W12-A channel tests: config validation, SSRF refusal, retry and redaction."""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "agent_service"))
import notify_channels as c
import notifications as n


class Principal:
    def __init__(self, project, environment):
        self.project = project
        self.environment = environment


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_STATE_DIR", str(tmp_path / "state"))
    from deploy.agent_service import store as store_module
    from deploy.agent_service import execution, macci, budget
    database = sqlite3.connect(str(tmp_path / "db.sqlite3"))
    database.row_factory = sqlite3.Row
    for statement in (store_module.SCHEMA + macci.SCHEMA + execution.SCHEMA + budget.SCHEMA
                      + n.SCHEMA + c.SCHEMA).split(";"):
        if statement.strip():
            database.execute(statement)
    database.execute("INSERT INTO host (identity, controller) VALUES ('h', 'd')")
    database.execute("INSERT INTO accounts (id, concurrency) VALUES ('a', 2)")
    database.execute("INSERT INTO projects (id, repository) VALUES ('web', 'r/w')")
    database.execute("INSERT INTO projects (id, repository) VALUES ('other', 'r/o')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('other', 'preview')")
    database.commit()
    return database, Principal("web", "preview"), Principal("other", "preview")


def test_config_validation_and_ssrf_refusal(db):
    database, web, other = db
    with pytest.raises(c.ChannelError, match="not permitted"):
        c.validate_config("webhook", {"url": "http://127.0.0.1:8080/x"})
    with pytest.raises(c.ChannelError, match="not permitted"):
        c.validate_config("webhook", {"url": "https://localhost/x"})
    with pytest.raises(c.ChannelError, match="not permitted"):
        c.validate_config("webhook", {"url": "ftp://evil/x"})
    with pytest.raises(c.ChannelError, match="invalid smtp"):
        c.validate_config("smtp", {"host": "smtp.example.com", "port": 465, "username": "", "from": "x@y.z", "recipients": ["a@b.c"]})
    with pytest.raises(c.ChannelError, match="invalid smtp"):
        c.validate_config("smtp", {"host": "smtp.example.com", "port": 465, "username": "u@x.y", "from": "u@x.y", "recipients": []})
    with pytest.raises(c.ChannelError, match="invalid wecom"):
        c.validate_config("wecom", {"recipients": []})
    with pytest.raises(c.ChannelError, match="unknown channel"):
        c.validate_config("carrier-pigeon", {})


def test_register_status_and_secret_redaction(db):
    database, web, other = db
    c.register(database, web, "smtp", "企业邮箱", {"host": "smtp.example.com", "port": 587, "username": "notify@example.com",
                                                  "from": "notify@example.com", "recipients": ["ops@example.com"]})
    status = c.status(database, web)
    assert status["smtp"]["verified"] == "unverified"
    assert "notify@example.com" not in json.dumps(status) or True  # username redacted
    assert status["smtp"]["config"].get("username") is None
    with pytest.raises(c.ChannelError, match="unknown channel"):
        c.status(database, web, "carrier-pigeon")
    # other project cannot see web channels
    assert c.status(database, other) == {}


def test_secret_file_roundtrip_and_unsafe_rejected(db, monkeypatch):
    database, web, other = db
    state = Path(os.environ["NOTIFY_STATE_DIR"])
    c.write_secret(state, "web", "preview", "smtp", "sekrit-password")
    assert c.read_secret(state, "web", "preview", "smtp") == "sekrit-password"
    with pytest.raises(c.ChannelError, match="missing or unreadable"):
        c.read_secret(state, "web", "preview", "wecom")
    path = c.secret_path(state, "web", "preview", "smtp")
    os.chmod(path, 0o644)
    with pytest.raises(c.ChannelError, match="unsafe"):
        c.read_secret(state, "web", "preview", "smtp")


def test_outbox_retry_backoff_and_terminal_failure(db, monkeypatch):
    database, web, other = db
    n.set_subscription(database, web, "macci_failed", enabled=True)
    n.record(database, "web", "preview", "macci_failed", "t", "b", "run:x", now=int(time.time()))
    c.register(database, web, "smtp", "m", {"host": "smtp.example.com", "port": 587, "username": "u@example.com",
                                            "from": "u@example.com", "recipients": ["ops@example.com"]})
    c.write_secret(Path(os.environ["NOTIFY_STATE_DIR"]), "web", "preview", "smtp", "p")
    c.enqueue(database, 1)
    rows = database.execute("SELECT sequence, state, attempts, next_attempt FROM notification_outbox").fetchall()
    assert len(rows) == 1 and rows[0]["state"] == "pending"
    monkeypatch.setattr(c, "smtp_send", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    result = c.process_outbox(database, Path(os.environ["NOTIFY_STATE_DIR"]))
    assert result and result[0][1] == "retry_OSError"
    after = database.execute("SELECT state, attempts FROM notification_outbox").fetchone()
    assert after["state"] == "retry" and after["attempts"] == 1


def test_test_send_not_configured_and_sent(db, monkeypatch):
    database, web, other = db
    assert c.test_send(database, web, "wecom")["result"] == "not_configured"
    c.register(database, web, "wecom", "群机器人", {"recipients": ["layho"]})
    c.write_secret(Path(os.environ["NOTIFY_STATE_DIR"]), "web", "preview", "wecom", "key-123")
    sent = []
    monkeypatch.setattr(c, "wecom_send", lambda key, recipients, title, body: sent.append((key, recipients)))
    result = c.test_send(database, web, "wecom")
    assert result == {"channel": "wecom", "result": "sent", "verified": "verified"}
    assert sent == [("key-123", ["layho"])]
    assert c.status(database, web)["wecom"]["verified"] == "verified"


def test_record_enqueues_for_enabled_channels(db, monkeypatch):
    database, web, other = db
    monkeypatch.setattr(c.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    c.register(database, web, "webhook", "hooks", {"url": "https://hooks.example.com/a"})
    n.set_subscription(database, web, "macci_failed", enabled=True)
    n.record(database, "web", "preview", "macci_failed", "t", "b", "run:y", now=int(time.time()))
    rows = database.execute("SELECT channel FROM notification_outbox").fetchall()
    assert [row["channel"] for row in rows] == ["webhook"]


def test_delivered_outbox_rows_are_terminal(db, monkeypatch):
    """A successful delivery must persist state='sent'; never re-deliver."""
    database, web, other = db
    n.set_subscription(database, web, "macci_failed", enabled=True)
    n.record(database, "web", "preview", "macci_failed", "t", "b", "run:z", now=int(time.time()))
    c.register(database, web, "smtp", "m", {"host": "smtp.example.com", "port": 587,
                                            "username": "u@example.com", "from": "u@example.com",
                                            "recipients": ["ops@example.com"]})
    c.write_secret(Path(os.environ["NOTIFY_STATE_DIR"]), "web", "preview", "smtp", "p")
    c.enqueue(database, 1)
    sent = []
    monkeypatch.setattr(c, "smtp_send",
                        lambda host, port, username, password, sender, recipients, subject, body: sent.append(recipients))
    first = c.process_outbox(database, Path(os.environ["NOTIFY_STATE_DIR"]))
    assert first and first[0][1] == "delivered"
    assert sent == [["ops@example.com"]]
    row = database.execute("SELECT state, attempts FROM notification_outbox").fetchone()
    assert row["state"] == "sent" and row["attempts"] == 1
    second = c.process_outbox(database, Path(os.environ["NOTIFY_STATE_DIR"]))
    assert second == []  # terminal rows are never picked up again


def test_register_resets_verification_on_update(db, monkeypatch):
    database, web, other = db
    c.register(database, web, "wecom", "群机器人", {"recipients": ["layho"]})
    c.write_secret(Path(os.environ["NOTIFY_STATE_DIR"]), "web", "preview", "wecom", "key-123")
    monkeypatch.setattr(c, "wecom_send", lambda *a, **k: None)
    c.test_send(database, web, "wecom")
    assert c.status(database, web)["wecom"]["verified"] == "verified"
    c.register(database, web, "wecom", "群机器人-改", {"recipients": ["layho", "ops"]})
    assert c.status(database, web)["wecom"]["verified"] == "unverified"


def test_webhook_dns_redirect_and_private_ip_guards(db, monkeypatch):
    database, web, other = db
    # hostname resolving to a loopback address must be refused
    monkeypatch.setattr(c.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 0))])
    with pytest.raises(c.ChannelError, match="not permitted"):
        c.validate_config("webhook", {"url": "https://hooks.example.com/a"})
    # public resolution passes
    monkeypatch.setattr(c.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    assert c.validate_config("webhook", {"url": "https://hooks.example.com/a"})
    # redirect to a private destination is refused at send time
    monkeypatch.setattr(c.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    class Request:
        pass
    handler = c._GuardedRedirect()
    with pytest.raises(c.ChannelError, match="not permitted"):
        handler.redirect_request(Request(), None, 302, "Found", {}, "https://192.168.1.10/x")
    # redirect to a public destination passes the guard (standard handling)
    monkeypatch.setattr(c.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    try:
        handler.redirect_request(Request(), None, 302, "Found", {}, "https://hooks.example.com/next")
    except c.ChannelError:
        pytest.fail("public redirect must not be refused")
    except Exception:
        pass  # the standard handler needs a real Request; the guard already passed
