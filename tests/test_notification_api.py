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


<<<<<<< HEAD
def test_notifications_proxy_unavailable_without_agent_service(client):
    login(client)
    response = client.get("/api/notifications")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False
    assert data["messages"] == [] and data["subscriptions"] == []


def test_notifications_routes_require_session(client):
    assert client.get("/api/notifications").status_code == 401
    assert client.post("/api/notifications/read?sequence=1").status_code == 401
    assert client.put("/api/notifications/subscriptions", json={
        "event": "macci_failed", "enabled": True}).status_code == 401
=======


def test_sessions_proxy_unavailable_without_agent_service(client):
    login(client)
    response = client.get("/api/sessions")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False and data["sessions"] == []


def test_sessions_routes_require_session(client):
    assert client.get("/api/sessions").status_code == 401
    assert client.post("/api/sessions/takeover?execution=1").status_code == 401

