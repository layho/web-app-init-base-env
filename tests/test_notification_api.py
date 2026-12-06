"""W08 notification and session proxies: graceful unavailable, auth-gated routes."""
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

from app.db import Base, get_db, serialize_sqlite
from app.main import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'api.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    serialize_sqlite(engine)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def db_override():
        with Session() as session:
            yield session

    app.dependency_overrides[get_db] = db_override
    from app.auth import hash_password
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("proxy-pass-123456"))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://webapp.example")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    monkeypatch.delenv("BASE_AGENT_SOCKET", raising=False)
    monkeypatch.delenv("BASE_AGENT_APP_TOKEN_FILE", raising=False)
    monkeypatch.delenv("BASE_AGENT_CONTROLLER_TOKEN_FILE", raising=False)
    with TestClient(app, base_url="https://webapp.example") as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()


def login(client):
    return client.post("/api/login", json={"username": "admin", "password": "proxy-pass-123456"},
                       headers={"Origin": "https://webapp.example"})


def test_notifications_proxy_unavailable_without_agent_service(client):
    login(client)
    response = client.get("/api/notifications")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False
    assert data["messages"] == [] and data["subscriptions"] == []
    assert data["subscription_updates"] == "unsupported"


def test_notifications_routes_require_session(client):
    assert client.get("/api/notifications").status_code == 401
    assert client.post("/api/notifications/read?sequence=1").status_code == 401
    assert client.put("/api/notifications/subscriptions", json={
        "event": "macci_failed", "enabled": True}).status_code == 401


def test_sessions_proxy_unavailable_without_agent_service(client):
    login(client)
    response = client.get("/api/sessions")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False and data["sessions"] == []


def test_sessions_routes_require_session(client):
    assert client.get("/api/sessions").status_code == 401
    assert client.post("/api/sessions/takeover?execution=1").status_code == 401
    assert client.get("/api/notifications/channels").status_code == 401


def test_sessions_proxy_accepts_the_activity_list(client, monkeypatch):
    login(client)
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    monkeypatch.setattr("app.agent_pool.call", lambda *args, **kwargs: [
        {"execution": 3, "task": "w08", "summary": "公开摘要"}])
    response = client.get("/api/sessions")
    assert response.status_code == 200
    assert response.json()["sessions"][0]["execution"] == 3


def test_sessions_proxy_rejects_a_non_list(client, monkeypatch):
    login(client)
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    monkeypatch.setattr("app.agent_pool.call", lambda *args, **kwargs: {"sessions": []})
    assert client.get("/api/sessions").status_code == 503


def test_channel_status_drops_destinations_and_unknown_channels(client, monkeypatch):
    login(client)
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)

    def call(scope, endpoint, data=None):
        assert scope == "application" and endpoint == "notifications/channels" and data is None
        return {
            "smtp": {"name": "mail", "enabled": True, "verified": "verified",
                     "config": {"host": "smtp.internal", "port": 587, "from": "a@b.example",
                                "recipients": ["c@d.example"]}},
            "webhook": {"name": "https://secret.example/hook", "enabled": False,
                        "verified": "unverified", "config": {"url": "https://secret.example/hook"}},
            "extra": {"name": "ignored", "config": {"token": "raw-secret"}},
        }

    monkeypatch.setattr("app.agent_pool.call", call)
    response = client.get("/api/notifications/channels")
    assert response.status_code == 200
    body = response.text
    assert "smtp.internal" not in body and "secret.example" not in body
    assert "a@b.example" not in body and "raw-secret" not in body
    rows = {row["channel"]: row for row in response.json()["channels"]}
    assert rows["smtp"]["configured"] is True and rows["smtp"]["enabled"] is True
    assert rows["webhook"]["name"] == "" and rows["webhook"]["configured"] is True
    assert "extra" not in rows


def test_channel_name_drops_a_pasted_credential(client, monkeypatch):
    login(client)
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    secret = "github_pat_" + "a" * 22
    monkeypatch.setattr("app.agent_pool.call", lambda *args, **kwargs: {
        "smtp": {"name": secret, "enabled": True, "verified": "verified", "config": {"host": "mail"}}})
    response = client.get("/api/notifications/channels")
    assert response.status_code == 200
    assert secret not in response.text
    assert response.json()["channels"][0]["name"] == ""


def test_channel_status_unknown_shape_is_not_success(client, monkeypatch):
    login(client)
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    monkeypatch.setattr("app.agent_pool.call", lambda *args, **kwargs: ["smtp"])
    assert client.get("/api/notifications/channels").status_code == 503


def test_takeover_forwards_only_the_project_summary(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    seen = {}

    def call(scope, endpoint, data=None, **kwargs):
        seen["scope"] = scope
        seen["endpoint"] = endpoint
        seen["data"] = data
        seen["allow_list"] = kwargs.get("allow_list", False)
        return {"task": "W08", "state": "leased", "checkpoint": "review", "summary": "已记录",
                "head": "abc", "cursor": 4, "recent_messages": [], "recent_checkpoints": []}

    monkeypatch.setattr("app.agent_pool.call", call)
    refused = client.post("/api/sessions/takeover?execution=4", headers=headers)
    assert refused.status_code == 200
    assert seen == {"scope": "application", "endpoint": "execution/sessions/takeover",
                    "data": {"execution": 4}, "allow_list": False}
    # /api/sessions/messages is a read-only (GET) history endpoint; a POST
    # is refused by the method check (404 on older routers, 405 now).
    assert client.post("/api/sessions/messages", headers=headers).status_code in (404, 405)
    monkeypatch.setattr("app.agent_pool.call", lambda *args, **kwargs: ["not-an-object"])
    assert client.post("/api/sessions/takeover?execution=4", headers=headers).status_code == 503


def test_subscription_write_requires_the_agent_scope(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: False)
    refused = client.put("/api/notifications/subscriptions",
                         params={"event": "macci_failed", "enabled": "true"}, headers=headers)
    assert refused.status_code == 503
    missing = client.put("/api/notifications/subscriptions",
                         json={"event": "macci_failed", "enabled": True}, headers=headers)
    assert missing.status_code in (422, 503)



def test_subscription_write_forwards_and_degrades(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    seen = {}

    def call(scope, endpoint, data=None, **kwargs):
        seen.update(scope=scope, endpoint=endpoint, data=data, method=kwargs.get("method"))
        return {"event": "macci_failed", "enabled": True, "digest": False}

    monkeypatch.setattr("app.agent_pool.call", call)
    response = client.put("/api/notifications/subscriptions?event=macci_failed&enabled=true"
                          "&quiet_start=1320&quiet_end=420&digest=true&digest_hour=8", headers=headers)
    assert response.status_code == 200
    assert seen["endpoint"] == "notifications/subscriptions"
    assert seen["data"]["quiet_start"] == 1320 and seen["data"]["digest_hour"] == 8
    assert seen["method"] == "PUT"


def test_channel_register_and_test_forward(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    calls = []

    def call(scope, endpoint, data=None, **kwargs):
        calls.append((endpoint, data, kwargs.get("method")))
        return {"ok": True}

    monkeypatch.setattr("app.agent_pool.call", call)
    response = client.put("/api/notifications/channels", headers=headers,
                          json={"channel": "wecom", "name": "群", "enabled": True,
                                "config": {"recipients": ["layho"]}})
    assert response.status_code == 200
    tested = client.post("/api/notifications/channels/test?channel=wecom", headers=headers)
    assert tested.status_code == 200
    assert calls[0][0] == "notifications/channels" and calls[0][2] == "PUT"
    assert calls[0][1]["channel"] == "wecom" and calls[0][1]["config"]["recipients"] == ["layho"]
    assert calls[1][0] == "notifications/channels/test" and calls[1][2] is None


def test_sessions_cursor_and_messages_proxy(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    seen = {}

    def call(scope, endpoint, data=None, **kwargs):
        seen["endpoint"] = endpoint
        seen["data"] = data
        if endpoint == "execution/sessions":
            return [{"execution": 7, "session": "s-1", "checkpoint": "turn_started"}]
        return {"messages": [{"sequence": 5, "role": "agent", "kind": "reply", "summary": "done"}],
                "cursor": 5, "capacity": 5000}

    monkeypatch.setattr("app.agent_pool.call", call)
    page = client.get("/api/sessions/messages?execution=7&after=3&limit=10", headers=headers)
    assert page.status_code == 200
    body = page.json()
    assert body["available"] is True and body["cursor"] == 5
    assert seen["endpoint"] == "execution/sessions/messages"
    assert seen["data"] == {"execution": 7, "after": 3, "limit": 10}
    bad = client.get("/api/sessions/messages?execution=0", headers=headers)
    assert bad.status_code == 422
    sessions = client.get("/api/sessions?after=0&limit=10", headers=headers)
    assert sessions.status_code == 200


def test_messages_proxy_degrades_when_the_agent_lacks_the_api(client, monkeypatch):
    logged = login(client)
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": logged.json()["csrf_token"]}
    from fastapi import HTTPException
    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)

    def call(*args, **kwargs):
        raise HTTPException(404, "unknown endpoint")

    monkeypatch.setattr("app.agent_pool.call", call)
    page = client.get("/api/sessions/messages?execution=7", headers=headers)
    assert page.status_code == 200
    assert page.json()["available"] is False and page.json()["reason"] == "HTTPException"


def test_execution_history_forwards_the_list_flag(client, monkeypatch):
    login(client)
    seen = {}

    def call(scope, endpoint, data=None, *, allow_list=False):
        seen.update(scope=scope, endpoint=endpoint, data=data, allow_list=allow_list)
        return [{"execution": 10, "task": "t", "state": "completed"}]

    monkeypatch.setattr("app.agent_pool.scope_available", lambda scope: True)
    monkeypatch.setattr("app.agent_pool.call", call)
    response = client.get("/api/executions?limit=10")
    assert response.status_code == 200
    assert response.json()["available"] is True
    assert seen == {"scope": "application", "endpoint": "execution/history",
                    "data": {"limit": 10}, "allow_list": True}
