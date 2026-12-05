"""The ordinary origin can read the sealed module inventory and cannot register one."""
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
    with TestClient(app, base_url="https://webapp.example") as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()


def login(client):
    return client.post("/api/login", json={"username": "admin", "password": "proxy-pass-123456"},
                       headers={"Origin": "https://webapp.example"})


def test_registry_requires_a_session_and_lists_nothing_on_the_foundation(client):
    assert client.get("/api/modules").status_code == 401
    login(client)
    response = client.get("/api/modules")
    assert response.status_code == 200
    assert response.json() == {"registration": "sealed", "modules": []}
    assert "no-store" in response.headers["cache-control"]


def test_registry_drops_undeclared_fields_and_rejects_a_broken_inventory(client):
    login(client)
    app.state.module_sdk_inventory = ({"id": "erp", "version": "1.0.0", "sdk_version": 1, "secret": "no"},)
    try:
        body = client.get("/api/modules").json()
    finally:
        app.state.module_sdk_inventory = ()
    assert body == {"registration": "sealed", "modules": [{"id": "erp", "version": "1.0.0", "sdk_version": 1}]}
    assert "secret" not in body["modules"][0]
    app.state.module_sdk_inventory = ({"id": "erp"},)
    try:
        assert client.get("/api/modules").status_code == 503
    finally:
        app.state.module_sdk_inventory = ()


def test_registry_has_no_write_route(client):
    login(client)
    assert client.post("/api/modules", json={"id": "erp"}).status_code == 405
    assert client.put("/api/modules", json={"id": "erp"}).status_code == 405
