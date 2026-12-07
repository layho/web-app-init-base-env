"""DB-only administrator authentication wiring (opt-in flag)."""
import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app import admin_credentials
from app.auth import hash_password
from app.db import Base
from app.main import app
from app.models import AdminSession, AdminUser


@pytest.fixture(autouse=True)
def clean_login_attempts():
    """A failed-login counter is process-global; keep this file self-contained."""
    from app import auth
    auth._login_attempts.clear()
    yield
    auth._login_attempts.clear()


@pytest.fixture
def client(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db-auth.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    from app.db import get_db
    from app.main import app as application

    def override():
        with SessionLocal() as session:
            yield session

    application.dependency_overrides[get_db] = override
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://webapp.example")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.delenv("APP_ADMIN_PASSWORD_HASH", raising=False)
    with TestClient(application, base_url="https://webapp.example") as test_client:
        yield test_client, SessionLocal
    application.dependency_overrides.clear()


def _seed(SessionLocal, password="database-password-1"):
    with SessionLocal() as db:
        db.add(AdminUser(id=1, slot=1, username="admin", password_hash=hash_password(password)))
        db.commit()


def _login(client, password):
    return client.post("/api/login", json={"username": "admin", "password": password},
                       headers={"Origin": "https://webapp.example"})


def test_db_auth_login_succeeds_and_revokes_sessions_on_change(client, monkeypatch):
    test_client, SessionLocal = client
    _seed(SessionLocal)
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "1")
    assert _login(test_client, "database-password-1").status_code == 200
    assert test_client.get("/api/session").status_code == 200
    response = test_client.post("/api/v1/account/password",
                                json={"current_password": "database-password-1",
                                      "new_password": "database-password-2"},
                                headers={"Origin": "https://webapp.example",
                                         "x-csrf-token": test_client.get("/api/session").json()["csrf_token"]})
    assert response.status_code == 200
    with SessionLocal() as db:
        assert db.query(AdminSession).count() == 0
    assert _login(test_client, "database-password-1").status_code == 401
    assert _login(test_client, "database-password-2").status_code == 200


def test_db_auth_missing_row_fails_closed_without_env_fallback(client, monkeypatch):
    test_client, SessionLocal = client
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "1")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("environment-only-1"))
    assert _login(test_client, "environment-only-1").status_code == 503
    assert _login(test_client, "wrong-password-here").status_code == 503


def test_db_auth_off_keeps_the_environment_path(client, monkeypatch):
    test_client, SessionLocal = client
    monkeypatch.delenv("APP_ADMIN_DB_AUTH", raising=False)
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("environment-only-1"))
    assert _login(test_client, "environment-only-1").status_code == 200
    assert _login(test_client, "wrong-password-here").status_code == 401


def test_db_auth_wrong_password_returns_401(client, monkeypatch):
    test_client, SessionLocal = client
    _seed(SessionLocal)
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "1")
    assert _login(test_client, "wrong-password-here").status_code == 401
