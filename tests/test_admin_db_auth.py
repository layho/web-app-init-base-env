"""Flag-gated DB-only administrator authentication wiring.

These tests exercise the actual /api/login and /api/v1/account/password
routes with APP_ADMIN_DB_AUTH=1, including the one-time legacy credential
migration and the explicit no-fallback behavior after the database row exists.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app import admin_credentials
from app.auth import check_password, hash_password
from app.db import Base, get_db, serialize_sqlite
from app.main import app
from app.models import AdminUser

PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "another-long-password"


@pytest.fixture
def client(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'admin-db-auth.db'}",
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
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "1")
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password(PASSWORD))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://webapp.example")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    with TestClient(app, base_url="https://webapp.example") as test_client:
        yield test_client, engine
    app.dependency_overrides.clear()
    engine.dispose()


def login(client, password=PASSWORD):
    return client.post(
        "/api/login",
        json={"username": "admin", "password": password},
        headers={"Origin": "https://webapp.example"},
    )


def test_db_login_migrates_once_and_stays_database_only(client, monkeypatch):
    test_client, engine = client
    first = login(test_client)
    assert first.status_code == 200, first.text
    assert first.json()["username"] == "admin"

    with sessionmaker(bind=engine)() as session:
        assert admin_credentials.diagnose(session)["state"] == "in_sync"

    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("different-env-password"))
    test_client.cookies.clear()
    diverged = login(test_client, PASSWORD)
    assert diverged.status_code == 503
    assert test_client.get("/api/session").status_code == 401


def test_db_login_stays_authoritative_after_legacy_credential_is_removed(client, monkeypatch):
    test_client, _ = client
    first = login(test_client)
    assert first.status_code == 200, first.text
    monkeypatch.delenv("APP_ADMIN_PASSWORD_HASH", raising=False)
    test_client.cookies.clear()
    second = login(test_client)
    assert second.status_code == 200, second.text
    assert second.json()["username"] == "admin"


def test_db_login_fails_closed_when_no_effective_credential(client, monkeypatch):
    test_client, _ = client
    monkeypatch.delenv("APP_ADMIN_PASSWORD_HASH", raising=False)
    response = login(test_client)
    assert response.status_code == 503


def test_db_password_change_rotates_and_revokes_all_sessions(client):
    test_client, engine = client
    first = login(test_client)
    assert first.status_code == 200, first.text
    csrf = first.json()["csrf_token"]
    origin = {"Origin": "https://webapp.example"}
    headers = {**origin, "X-CSRF-Token": csrf}
    endpoint = "/api/v1/account/password"

    wrong = test_client.post(
        endpoint,
        json={"current_password": "wrong", "new_password": NEW_PASSWORD},
        headers=headers,
    )
    assert wrong.status_code == 403

    changed = test_client.post(
        endpoint,
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["sessions_revoked"] is True
    assert test_client.get("/api/session").status_code == 401

    assert login(test_client, PASSWORD).status_code == 401
    assert login(test_client, NEW_PASSWORD).status_code == 200

    with sessionmaker(bind=engine)() as session:
        row = session.scalar(select(AdminUser))
        assert row is not None
        assert check_password(NEW_PASSWORD, row.password_hash)
        assert not check_password(PASSWORD, row.password_hash)


def test_db_auth_disabled_preserves_legacy_login(client, monkeypatch):
    test_client, engine = client
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "0")
    response = login(test_client)
    assert response.status_code == 200, response.text
    with sessionmaker(bind=engine)() as session:
        assert session.scalars(select(AdminUser)).all() == []
