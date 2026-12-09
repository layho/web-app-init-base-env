"""Database-backed single-administrator credentials: diagnosis, idempotent
migration, DB-only login and password rotation."""
import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import admin_credentials as ac
from app.auth import hash_password
from app.db import Base

PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "another-long-password"
HASH = hash_password(PASSWORD)


def test_db_auth_switch_defaults_off_and_accepts_one(monkeypatch):
    monkeypatch.delenv("APP_ADMIN_DB_AUTH", raising=False)
    assert ac.db_auth_enabled() is False
    monkeypatch.setenv("APP_ADMIN_DB_AUTH", "1")
    assert ac.db_auth_enabled() is True


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'cred.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_diagnose_reports_empty_before_migration(db, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", HASH)
    state = ac.diagnose(db)
    assert state["state"] == "empty" and state["blocked"] is False
    assert HASH not in str(state)


def test_migration_is_idempotent_and_db_becomes_authoritative(db, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", HASH)
    first = ac.migrate(db)
    assert first["migrated"] is True
    second = ac.migrate(db)
    assert second["migrated"] is False
    assert ac.diagnose(db)["state"] == "in_sync"
    assert ac.authenticate(db, "admin", PASSWORD) is True
    assert ac.authenticate(db, "admin", "wrong-password-value") is False
    assert ac.verify(db)["ok"] is True


def test_existing_database_row_is_never_overwritten(db, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", HASH)
    ac.migrate(db)
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("different-password-x"))
    state = ac.diagnose(db)
    assert state["state"] == "diverged"
    with pytest.raises(ac.CredentialError):
        ac.migrate(db)
    assert ac.authenticate(db, "admin", PASSWORD) is True  # the DB wins


def test_missing_hash_blocks_the_migration(db, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.delenv("APP_ADMIN_PASSWORD_HASH", raising=False)
    with pytest.raises(ac.CredentialError, match="no effective"):
        ac.migrate(db)


def test_password_rotation_updates_the_database_only(db, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", HASH)
    ac.migrate(db)
    result = ac.change_password(db, PASSWORD, NEW_PASSWORD)
    assert result["rotated"] is True
    assert ac.authenticate(db, "admin", NEW_PASSWORD) is True
    assert ac.authenticate(db, "admin", PASSWORD) is False
    with pytest.raises(ac.CredentialError, match="does not match"):
        ac.change_password(db, PASSWORD, "third-long-password")


def test_is_pull_request_row_distinguishes_dialects():
    from app.forge_provider import ForgeError, is_pull_request_row
    assert is_pull_request_row({"number": 1}) is False          # GitHub ordinary
    assert is_pull_request_row({"number": 2, "pull_request": None}) is False  # Gitea ordinary
    assert is_pull_request_row({"number": 3, "pull_request": {"url": "x"}}) is True
    with pytest.raises(ForgeError):
        is_pull_request_row({"number": 4, "pull_request": "bad"})
    with pytest.raises(ForgeError):
        is_pull_request_row(None)
