"""No-AI mode: the app runs and every agent-dependent surface degrades honestly.

The base application must be fully usable as a plain web app when the agent
service is not installed or not configured: no 500s, no fabricated data, and
agent-only features report themselves unavailable. This locks the degradation
contract required by the W08/W16 assembly work.
"""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

from app.auth import hash_password
from app.db import Base, get_db, serialize_sqlite
from app.main import app


@pytest.fixture
def plain_client(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'plain.db'}",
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
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("plain-pass-123456"))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://webapp.example")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    for name in ("BASE_AGENT_SOCKET", "BASE_AGENT_APP_TOKEN_FILE",
                 "BASE_AGENT_CONTROLLER_TOKEN_FILE", "APP_GITHUB_TOKEN",
                 "APP_GITHUB_PR_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(app, base_url="https://webapp.example") as client:
        login = client.post("/api/login", json={"username": "admin", "password": "plain-pass-123456"},
                            headers={"Origin": "https://webapp.example"})
        assert login.status_code == 200
        yield client
    app.dependency_overrides.clear()
    engine.dispose()


def test_app_loads_and_reports_capabilities_without_agent(plain_client):
    version = plain_client.get("/api/version")
    assert version.status_code == 200 and version.json()["version"]
    settings = plain_client.get("/api/v1/account/settings")
    assert settings.status_code == 200
    capabilities = settings.json().get("capabilities") or {}
    assert capabilities.get("application_agent") in (None, False)
    assert capabilities.get("host_management") in (None, False)


def test_agent_dependent_surfaces_degrade_without_fabricating(plain_client):
    sessions = plain_client.get("/api/sessions")
    assert sessions.status_code == 200
    assert sessions.json() == {"available": False, "sessions": []}
    notifications = plain_client.get("/api/notifications")
    assert notifications.status_code == 200
    body = notifications.json()
    assert body["available"] is False and body["messages"] == [] and body["subscriptions"] == []


def test_feature_pages_still_work_without_agent(plain_client):
    for path in ("/api/v1/project-info", "/api/release-notes", "/api/v1/development-tasks"):
        response = plain_client.get(path)
        assert response.status_code == 200, path
    tasks = plain_client.get("/api/v1/development-tasks").json()
    assert isinstance(tasks, dict) and "tasks" in tasks and "stale" in tasks


def test_agent_only_proxies_never_return_500(plain_client):
    for path in ("/api/hostops/v1/hosts", "/api/hostops/v1/agent-pool",
                 "/api/hostops/v1/local-services"):
        response = plain_client.get(path)
        assert response.status_code in (200, 403, 404, 503), path
        if response.status_code >= 400:
            detail = response.json().get("detail")
            assert isinstance(detail, str) and detail


def test_agent_that_lacks_the_api_degrades_to_unavailable(plain_client, monkeypatch):
    """A reachable agent without the sessions/notifications API must degrade
    honestly (available:false) instead of leaking 'unknown endpoint'."""
    from app.agent_service_client import RequestError
    import app.agent_pool as pool

    class AgentWithoutApi:
        @staticmethod
        def scope_available(scope):
            return True

        @staticmethod
        def call(scope, endpoint, data=None, **kwargs):
            raise RequestError(404, "unknown endpoint")

    monkeypatch.setattr(pool, "scope_available", AgentWithoutApi.scope_available)
    monkeypatch.setattr(pool, "call", AgentWithoutApi.call)
    sessions = plain_client.get("/api/sessions")
    assert sessions.status_code == 200
    body = sessions.json()
    assert body["available"] is False and body["sessions"] == [] and body["reason"] == "RequestError"
    notifications = plain_client.get("/api/notifications")
    assert notifications.status_code == 200
    payload = notifications.json()
    assert payload["available"] is False and payload["messages"] == []
    assert payload["reason"] == "RequestError"


def test_agent_proxy_http_exception_also_degrades(plain_client, monkeypatch):
    """agent_pool translates an agent 404/409 into HTTPException; the read
    paths must degrade that form too, not leak the detail."""
    from fastapi import HTTPException
    import app.agent_pool as pool

    class AgentWithoutApi:
        @staticmethod
        def scope_available(scope):
            return True

        @staticmethod
        def call(scope, endpoint, data=None, **kwargs):
            raise HTTPException(404, "unknown endpoint")

    monkeypatch.setattr(pool, "scope_available", AgentWithoutApi.scope_available)
    monkeypatch.setattr(pool, "call", AgentWithoutApi.call)
    sessions = plain_client.get("/api/sessions")
    assert sessions.status_code == 200
    assert sessions.json()["available"] is False
    notifications = plain_client.get("/api/notifications")
    assert notifications.status_code == 200
    assert notifications.json()["available"] is False


def test_notification_read_write_degrades_without_leaking(plain_client, monkeypatch):
    from fastapi import HTTPException
    import app.agent_pool as pool

    class AgentWithoutApi:
        @staticmethod
        def scope_available(scope):
            return True

        @staticmethod
        def call(scope, endpoint, data=None, **kwargs):
            raise HTTPException(404, "unknown endpoint")

    monkeypatch.setattr(pool, "scope_available", AgentWithoutApi.scope_available)
    monkeypatch.setattr(pool, "call", AgentWithoutApi.call)
    response = plain_client.post("/api/notifications/read?sequence=1",
                                 headers={"Origin": "https://webapp.example",
                                          "X-CSRF-Token": plain_client.get("/api/session").json().get("csrf_token", "")})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "unknown endpoint" not in detail
    assert "Agent 服务暂不可用" in detail


def test_credential_metadata_endpoint_is_redacted(plain_client, tmp_path, monkeypatch):
    import json as json_module
    projection = tmp_path / "status.json"
    projection.write_text(json_module.dumps({
        "schema": 1, "provider": "gitea",
        "slots": [{"slot": "macci_pat", "generation": 2, "source": "admin",
                   "verified": "authenticated", "disabled": False, "configured": True,
                   "digest": "never-expose-me"}]}), encoding="utf-8")
    monkeypatch.setenv("APP_CREDENTIAL_STATUS_FILE", str(projection))
    response = plain_client.get("/api/v1/account/credentials")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True and body["provider"] == "gitea"
    assert body["slots"] == [{"slot": "macci_pat", "generation": 2,
                              "verified": "authenticated", "disabled": False,
                              "configured": True}]
    assert "never-expose-me" not in response.text


def test_credential_endpoint_reports_unavailable_without_projection(plain_client, monkeypatch):
    monkeypatch.setenv("APP_CREDENTIAL_STATUS_FILE", "/nonexistent/status.json")
    response = plain_client.get("/api/v1/account/credentials")
    assert response.status_code == 200
    assert response.json() == {"available": False, "slots": []}
