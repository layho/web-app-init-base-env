from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool
from app.db import Base, get_db, serialize_sqlite
from app.main import app
from app.auth import COOKIE_NAME, hash_password

@pytest.fixture
def client(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'auth.db'}",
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
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("A-very-strong-passphrase-123"))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://webapp.example")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    monkeypatch.delenv("APP_ADMIN_DB_AUTH", raising=False)
    with TestClient(app, base_url="https://webapp.example") as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()

def test_login_and_csrf(client):
    assert client.get("/api/v1/feedback").status_code == 401
    assert client.post("/api/login", json={"username":"admin","password":"wrong"},headers={"Origin":"https://webapp.example"}).status_code == 401
    response=client.post("/api/login",json={"username":"admin","password":"A-very-strong-passphrase-123"},headers={"Origin":"https://webapp.example"})
    assert response.status_code==200
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "secure" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert client.get("/api/v1/feedback").status_code==200
    assert client.post("/api/v1/feedback",json={"category":"bug","message":"Auth regression feedback"},headers={"Origin":"https://webapp.example"}).status_code==403
    token = client.cookies[COOKIE_NAME]
    # Starlette's TestClient keeps one cookie jar and one portal. Sharing that
    # client across threads can send a request with no session cookie, and the
    # server correctly answers 401. Two tabs are two clients with the same cookie.
    def session_from(copy):
        with TestClient(app, base_url="https://webapp.example") as tab:
            tab.cookies.set(COOKIE_NAME, token, path="/api")
            return tab.get("/api/session")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_tab, refreshed = pool.map(session_from, (1, 2))
    assert first_tab.status_code == 200
    assert first_tab.json()["csrf_token"] == response.json()["csrf_token"]
    assert refreshed.status_code == 200
    assert refreshed.json()["username"] == "admin"
    csrf = response.json()["csrf_token"]
    assert refreshed.json()["csrf_token"] == csrf
    assert csrf != token
    assert client.post("/api/v1/feedback",json={"category":"bug","message":"Auth regression feedback"},headers={"Origin":"https://webapp.example","X-CSRF-Token":csrf}).status_code==200
    assert client.post("/api/logout",headers={"Origin":"https://webapp.example","X-CSRF-Token":csrf}).status_code==200
    client.cookies.set(COOKIE_NAME, token, path="/api")
    assert client.get("/api/session").status_code == 401
    assert client.get("/api/v1/feedback").status_code == 401

def test_cross_origin_denied(client):
    response=client.post("/api/login",json={"username":"admin","password":"A-very-strong-passphrase-123"},headers={"Origin":"https://evil.example"})
    assert response.status_code==403


def test_login_session_expires_after_ten_days(client, monkeypatch):
    from app import auth

    issued_at = datetime(2026, 12, 11, tzinfo=timezone.utc)
    now = issued_at
    monkeypatch.setattr(auth, "utcnow", lambda: now)
    response = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin": "https://webapp.example"})
    assert response.status_code == 200
    assert "Max-Age=864000" in response.headers["set-cookie"]
    assert response.json()["expires_in"] == 864000
    now = issued_at + timedelta(days=10, seconds=-1)
    assert client.get("/api/session").status_code == 200
    now += timedelta(seconds=1)
    assert client.get("/api/session").status_code == 401


def test_login_rate_limit_is_per_client_with_global_cap(client, monkeypatch):
    from types import SimpleNamespace
    from app import auth

    clock = [0]
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(auth, "_login_attempts", {})
    monkeypatch.setattr(auth, "LOGIN_CLIENT_LIMIT", 1)
    monkeypatch.setattr(auth, "LOGIN_GLOBAL_LIMIT", 2)
    monkeypatch.setattr(auth, "check_password", lambda password, _: password == "correct")

    def attempt(address, password="wrong", forwarded="198.51.100.100"):
        with TestClient(app, base_url="https://webapp.example", client=(address, 12345)) as peer:
            return peer.post("/api/login", json={"username": "admin", "password": password},
                             headers={"X-Forwarded-For": forwarded}).status_code

    assert attempt("192.0.2.1") == 401
    assert attempt("192.0.2.1", "correct", "198.51.100.101") == 429
    assert attempt("192.0.2.2", "correct") == 200
    assert attempt("192.0.2.2") == 401
    assert attempt("192.0.2.3", "correct") == 429
    clock[0] = auth.LOGIN_WINDOW_SECONDS
    assert attempt("192.0.2.1", "correct") == 200


def test_security_headers_use_https_and_html_boundaries(client):
    response = client.get("/api/version")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["strict-transport-security"] == "max-age=31536000"
    assert "content-security-policy" not in response.headers
    with TestClient(app, base_url="http://webapp.example") as local:
        assert "strict-transport-security" not in local.get("/api/version").headers


def test_login_prunes_only_one_batch_of_expired_sessions(client, monkeypatch):
    from datetime import timedelta
    from sqlalchemy import select
    from app import auth
    from app.models import AdminSession, utcnow

    now = utcnow()
    monkeypatch.setattr(auth, "utcnow", lambda: now)
    monkeypatch.setattr(auth, "SESSION_CLEANUP_BATCH", 2)
    sessions = app.dependency_overrides[get_db]()
    db = next(sessions)
    try:
        expiry = {"oldest": now - timedelta(days=1),
                  "boundary": now, "boundary-next": now,
                  "active": now + timedelta(seconds=1)}
        db.add_all(AdminSession(token_hash=auth.token_hash(token), csrf_hash="unused",
                                username="admin", expires_at=expires)
                   for token, expires in expiry.items())
        db.commit()
        response = client.post("/api/login", json={
            "username": "admin", "password": "A-very-strong-passphrase-123",
        })
        assert response.status_code == 200
        assert set(db.scalars(select(AdminSession.token_hash))) == {
            auth.token_hash("boundary-next"), auth.token_hash("active"),
            auth.token_hash(client.cookies[COOKIE_NAME]),
        }
    finally:
        sessions.close()


def test_operation_views_require_login_and_hide_raw_log_lines(client, monkeypatch, tmp_path):
    from app import operations

    for path in ("/api/release-notes", "/api/v1/system-logs"):
        assert client.get(path).status_code == 401

    sha = "a" * 40
    log = tmp_path / "operations.tsv"
    log.write_text(
        f"2026-11-21T11:00:00Z\tinstall_ok\t{sha}\n"
        f"2026-11-21T11:01:00Z\trollback\t{sha}\n"
        f"2026-11-21T11:02:00Z\tstartup_ok\t{sha}\n"
        f"test-secret\tstartup_ok\t{sha}\n"
        "raw log containing test-secret\n"
        f"2026-11-21T11:03:00Z\tunknown_code\t{sha}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    monkeypatch.setenv("APP_RUNNING_SHA", sha)
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin": "https://webapp.example"}).status_code == 200

    notes = client.get("/api/release-notes").json()
    assert notes["running_sha"] == sha
    assert notes["deployments"] == []
    assert notes["snapshot_state"] == "initializing"
    assert notes["releases"][0]["version"] == notes["version"]
    logs = client.get("/api/v1/system-logs")
    assert [row["code"] for row in logs.json()["events"]] == ["startup_ok", "rollback", "install_ok"]
    assert "test-secret" not in logs.text


def test_manual_update_uses_only_the_configured_launch_agent(client, monkeypatch):
    import os
    from app import operations

    target = f"gui/{os.getuid()}/com.example.webapp.acceptance.smoke.updater"
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["check"] and kwargs["timeout"] == 5

    monkeypatch.setattr(operations.subprocess, "run", run)
    monkeypatch.setenv("APP_UPDATER_TARGET", target)
    monkeypatch.setenv("APP_API_TOKEN", "test-service-token")
    headers = {"Origin": "https://webapp.example"}
    path = "/api/v1/deploy/update"
    assert client.post(path, headers=headers).status_code == 401
    assert client.post(path, headers={**headers, "Authorization": "Bearer test-service-token"}).status_code == 401
    csrf = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers=headers).json()["csrf_token"]
    assert client.post(path, headers=headers).status_code == 403
    authorized = {**headers, "X-CSRF-Token": csrf}
    assert client.post(path, headers={**authorized, "Origin": "https://evil.example"}).status_code == 403
    assert not calls

    # The target in a client-supplied payload has no effect on the command.
    response = client.post(path, headers=authorized, json={"target": "system/other"})
    assert response.status_code == 202
    assert response.json() == {"accepted": True}
    assert calls == [["/bin/launchctl", "kickstart", target]]
    from app import main
    runtime = {"version": main.app.version, "running_sha": "a" * 40,
               "manual_update_available": True}
    monkeypatch.setattr(main, "current_api_query_snapshot", lambda: {
        "runtime_version": runtime, "stale": False, "generation": "b" * 32})
    version = client.get("/api/version")
    assert version.json()["version"] == app.version
    assert version.json()["manual_update_available"] is True
    assert version.headers["cache-control"] == "no-store"

    monkeypatch.setenv("APP_UPDATER_TARGET", "system/other")
    runtime["manual_update_available"] = False
    assert client.get("/api/version").json()["manual_update_available"] is False
    assert client.post(path, headers=authorized).status_code == 503
    assert len(calls) == 1


def test_manual_update_returns_unavailable_when_launchctl_fails(client, monkeypatch):
    import os
    import subprocess
    from app import operations

    monkeypatch.setenv("APP_UPDATER_TARGET", f"gui/{os.getuid()}/com.example.webapp.updater")

    def launch_failed(target):
        raise subprocess.CalledProcessError(1, ["/bin/launchctl", "kickstart", target])

    monkeypatch.setattr(operations, "request_update", launch_failed)
    headers = {"Origin": "https://webapp.example"}
    auth = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers=headers)
    response = client.post("/api/v1/deploy/update", headers={**headers, "X-CSRF-Token": auth.json()["csrf_token"]})
    assert response.status_code == 503
    assert "launchctl" not in response.text


def test_development_tasks_require_authentication(client, monkeypatch, tmp_path):
    from app import development_tasks

    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "missing.json")
    path = "/api/v1/development-tasks"
    assert client.get(path).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin": "https://webapp.example"}).status_code == 200
    response = client.get(path)
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["synced_at"] is None and body["stale"] is True and body["tasks"] == []
    assert body["snapshot_state"] == "initializing"
    assert body["sync_state"] == "unknown"


def test_project_info_exposes_versioned_design_to_signed_in_users(client):
    path = "/api/v1/project-info"
    assert client.get(path).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin": "https://webapp.example"}).status_code == 200

    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["name"] == "Web App Foundation"
    assert {"浏览器", "应用接口", "数据"} <= {row["layer"] for row in data["architecture"]}
    assert data["workflow"][0]["title"] == "登记需求"
    assert data["tasks"] == []
    guide = data["operating_guide"]
    assert guide["scope"] == "foundation"
    assert len(guide["sections"]) >= 5
    assert {"before", "initialize", "develop", "downstream", "rebuild"} <= {row["id"] for row in guide["sections"]}
    assert {"web-accept", "publish-main", "upgrade-scheduler", "app-test-deploy"} <= {row["id"] for row in data["development_loop"]}
    assert any("8018" in step["detail"] for section in guide["sections"] for step in section["steps"])
    assert "app_development_loop" in json.loads((Path(__file__).resolve().parents[1] / "app/project_info.json").read_text())
    assert all(row["acceptance"] for row in data["tasks"])


def test_system_service_update_signals_only_local_updater(monkeypatch, tmp_path):
    from app import operations

    monkeypatch.setenv("APP_INIT_UPDATE_SIGNAL", "1")
    monkeypatch.setattr(operations, "OPERATIONS_LOG", tmp_path / "operations.tsv")
    target = operations.updater_target()
    assert target == "local-signal"
    operations.request_update(target)
    assert (tmp_path / "update-request").read_bytes() == b"1"


def test_release_acceptance_requires_admin_session_csrf_origin_and_current_version(client, monkeypatch, tmp_path):
    import json
    import app.main as api_main
    from app import release_acceptance, operations

    path = "/api/v1/releases/accept"
    sha = "b" * 40
    payload = {"sha": sha, "version": app.version}
    origin = {"Origin": "https://webapp.example"}
    assert client.post(path, json=payload, headers=origin).status_code == 401
    monkeypatch.setenv("APP_API_TOKEN", "service-only-test")
    assert client.post(path, json=payload, headers={**origin, "Authorization": "Bearer service-only-test"}).status_code == 401
    monkeypatch.setattr(release_acceptance, "enabled", lambda: True)
    notes = tmp_path / "release_notes.json"
    notes.write_text(json.dumps([{"version": app.version, "acceptance_required": True}]))
    monkeypatch.setattr(api_main, "RELEASE_NOTES", notes)
    log = tmp_path / "logs" / "operations.tsv"
    log.parent.mkdir()
    log.write_text(f"2026-11-22T13:16:03Z\tupdate_ok\t{sha}\n")
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    calls = []
    def submit(candidate, version, deployed):
        calls.append((candidate, version, deployed))
        return {"enabled": True, "state": "queued", "issue": 91}
    monkeypatch.setattr(release_acceptance, "submit", submit)
    refresh_calls = []
    monkeypatch.setattr("scripts.sync_development_tasks.enqueue_refresh",
                        lambda *, full: refresh_calls.append(full) or {"state": "queued", "task_id": "refresh-1"})
    login = client.post("/api/login", json={"username": "admin", "password": "A-very-strong-passphrase-123"}, headers=origin)
    assert login.status_code == 200
    assert client.post(path, json=payload, headers=origin).status_code == 403
    headers = {**origin, "X-CSRF-Token": login.json()["csrf_token"]}
    assert client.post(path, json=payload, headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    assert client.post(path, json=payload, headers={"X-CSRF-Token": headers["X-CSRF-Token"]}).status_code == 403
    assert client.post(path, json={**payload, "version": "old"}, headers=headers).status_code == 409
    assert not calls
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code == 200
    assert response.json()["projection_refresh"] == {"state": "queued", "task_id": "refresh-1"}
    assert refresh_calls == [False]
    assert response.json()["state"] == "queued"
    assert calls == [(sha, app.version, True)]
    monkeypatch.setattr(release_acceptance, "submit",
                        lambda candidate, version, deployed: {"enabled": True, "state": "not_requested"})
    unchanged = client.post(path, json=payload, headers=headers)
    assert unchanged.status_code == 200
    assert unchanged.json() == {"enabled": True, "state": "not_requested"}
    assert refresh_calls == [False]


def test_deploy_status_requires_login_and_reports_unacknowledged(client, monkeypatch, tmp_path):
    import os
    import time
    from app import operations
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(operations, "OPERATIONS_LOG", logs / "operations.tsv")
    signal = logs / "update-request"
    signal.write_bytes(b"1")
    os.utime(signal, (time.time()-120, time.time()-120))
    path = "/api/v1/deploy/status"
    assert client.get(path).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin":"https://webapp.example"}).status_code == 200
    body = client.get(path).json()
    assert body["state"] == "initializing"
    assert body["snapshot_state"] == "initializing" and body["stale"] is True


def test_deploy_status_does_not_claim_success_for_different_running_sha(monkeypatch, tmp_path):
    from app import operations
    from datetime import datetime, timezone
    log = tmp_path / "operations.tsv"
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    stamp = datetime.now(timezone.utc).isoformat()
    log.write_text(stamp + "\tupdate_ok\t" + "a"*40 + "\n")
    assert operations.deploy_status("b"*40)["state"] == "running_sha_mismatch"
    assert operations.deploy_status("a"*40)["state"] == "update_ok"


def test_schema_wait_is_not_an_interrupted_update(monkeypatch, tmp_path):
    from app import operations
    from datetime import datetime, timezone
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(operations, "OPERATIONS_LOG", logs / "operations.tsv")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    old, new = "a" * 40, "b" * 40
    (logs / "operations.tsv").write_text("".join(
        f"{stamp}\t{code}\t{sha}\n"
        for code, sha in (
            ("update_started", old),
            ("update_candidate", new),
            ("update_dependencies", new),
            ("update_blocked", new),
            ("rollback_ok", old),
        )
    ))
    assert operations.deploy_status(old)["state"] == "update_blocked"


def test_draft_release_requires_admin_session_csrf_and_base_preview(client, monkeypatch):
    from app import pr_draft_controls
    payload = {"number": 54, "head": "a" * 40}
    calls = []
    monkeypatch.setattr(pr_draft_controls, "release", lambda n, h: calls.append((n, h)) or {"released": True})
    endpoint = "/api/v1/pr-drafts/release"
    origin = {"Origin": "https://webapp.example"}
    assert client.post(endpoint, json=payload, headers=origin).status_code == 401
    csrf = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin).json()["csrf_token"]
    assert client.post(endpoint, json=payload, headers=origin).status_code == 403
    assert client.post(endpoint, json=payload, headers={
        "Origin": "https://evil.example", "X-CSRF-Token": csrf
    }).status_code == 403
    assert not calls
    response = client.post(endpoint, json=payload, headers={
        **origin, "X-CSRF-Token": csrf
    })
    assert response.status_code == 200
    assert calls == [(54, "a" * 40)]
    assert client.post(endpoint, json={"number": -1, "head": "not-a-sha"}, headers={
        **origin, "X-CSRF-Token": csrf
    }).status_code == 422


def test_direct_loopback_and_lan_origins_keep_the_public_station(client, monkeypatch):
    """Configured public origin stays required for tunneled clients.

    A browser that connected straight to this process may use that process's
    own host. Forwarded headers and a public client cannot borrow it.
    """
    from app import auth
    monkeypatch.setattr(auth, "_login_attempts", {})
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_ALLOWED_ORIGINS", raising=False)
    body = {"username": "admin", "password": "A-very-strong-passphrase-123"}
    with TestClient(app, base_url="http://127.0.0.1:18000", client=("127.0.0.1", 4321)) as local:
        ok = local.post("/api/login", json=body, headers={"Origin": "http://127.0.0.1:18000"})
        assert ok.status_code == 200, ok.text
        cookie = ok.headers["set-cookie"].lower()
        assert "webapp_session=" in cookie and "webapp_session_local" not in cookie
        assert "secure" in cookie
        forwarded = local.post("/api/login", json=body, headers={
            "Origin": "http://127.0.0.1:18000", "X-Forwarded-For": "198.51.100.10"})
        assert forwarded.status_code == 403
        assert local.post("/api/login", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    with TestClient(app, base_url="http://192.168.8.4:18000", client=("192.168.8.9", 4321)) as lan:
        ok = lan.post("/api/login", json=body, headers={"Origin": "http://192.168.8.4:18000"})
        assert ok.status_code == 200, ok.text
        assert "secure" not in ok.headers["set-cookie"].lower()
        assert lan.post("/api/login", json=body, headers={"Origin": "http://192.168.8.9:18000"}).status_code == 403
        assert lan.post("/api/login", json=body, headers={"Origin": "http://files.lan"}).status_code == 403
    with TestClient(app, base_url="http://127.0.0.1:18000", client=("8.8.8.8", 9)) as outsider:
        stolen = outsider.post("/api/login", json=body, headers={"Origin": "http://127.0.0.1:18000"})
        assert stolen.status_code == 403
    monkeypatch.setenv("APP_ALLOWED_ORIGINS", "http://base.lan:18000, javascript:alert(1)")
    with TestClient(app, base_url="https://base.layho.com", client=("1.1.1.1", 9)) as public:
        allowed = public.post("/api/login", json=body, headers={
            "Origin": "http://base.lan:18000", "X-Forwarded-For": "1.1.1.1"})
        assert allowed.status_code == 200, allowed.text
        assert "secure" not in allowed.headers["set-cookie"].lower()
        denied = public.post("/api/login", json=body, headers={
            "Origin": "http://evil.example", "X-Forwarded-For": "1.1.1.1"})
        assert denied.status_code == 403
        station = public.post("/api/login", json=body, headers={"Origin": "https://base.layho.com"})
        assert station.status_code == 200
        assert "secure" in station.headers["set-cookie"].lower()


def test_accept_and_reject_use_the_direct_origin_without_dropping_csrf(client, monkeypatch, tmp_path):
    import json
    import app.main as api_main
    from app import auth, release_acceptance, operations
    monkeypatch.setattr(auth, "_login_attempts", {})
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    sha = "b" * 40
    monkeypatch.setenv("APP_RUNNING_SHA", sha)
    monkeypatch.setattr(release_acceptance, "enabled", lambda: True)
    notes = tmp_path / "release_notes.json"
    notes.write_text(json.dumps([{"version": app.version, "acceptance_required": True}]))
    monkeypatch.setattr(api_main, "RELEASE_NOTES", notes)
    log = tmp_path / "logs" / "operations.tsv"
    log.parent.mkdir()
    log.write_text(f"2026-11-22T13:16:03Z\tupdate_ok\t{sha}\n")
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    calls = []
    monkeypatch.setattr(release_acceptance, "submit",
                        lambda candidate, version, deployed: calls.append(("accept", candidate)) or {"state": "queued"})
    monkeypatch.setattr(release_acceptance, "reject",
                        lambda candidate, version, reason, images: calls.append(("reject", candidate)) or {"state": "rejected"})
    origin = {"Origin": "http://127.0.0.1:18000"}
    body = {"username": "admin", "password": "A-very-strong-passphrase-123"}
    payload = {"sha": sha, "version": app.version}
    with TestClient(app, base_url="http://127.0.0.1:18000", client=("127.0.0.1", 4321)) as local:
        login = local.post("/api/login", json=body, headers=origin)
        assert login.status_code == 200, login.text
        # Chrome stores a Secure cookie on http://127.0.0.1. The test client does not
        # send that cookie back on plain HTTP, so the session is attached explicitly.
        session = {"Cookie": login.headers["set-cookie"].split(";", 1)[0]}
        csrf = {"X-CSRF-Token": login.json()["csrf_token"], **origin, **session}
        assert local.post("/api/v1/releases/accept", json=payload, headers=session).status_code == 403
        assert local.post("/api/v1/releases/accept", json=payload, headers={
            "X-CSRF-Token": login.json()["csrf_token"], "Origin": "https://evil.example", **session}).status_code == 403
        accepted = local.post("/api/v1/releases/accept", json=payload, headers=csrf)
        assert accepted.status_code == 200, accepted.text
        rejected = local.post("/api/v1/releases/reject", json={**payload, "reason": "页面验收不通过"}, headers=csrf)
        assert rejected.status_code == 200, rejected.text
    assert calls == [("accept", sha), ("reject", sha)]


def test_runtime_branding_persists_and_updates_public_title_source(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    initial = client.get("/api/branding")
    assert initial.status_code == 200
    assert initial.json()["reference_name"]
    login = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers={"Origin": "https://webapp.example"})
    csrf = login.json()["csrf_token"]
    endpoint = "/api/v1/account/settings"
    assert client.post(endpoint, json={
        "workspace_name": "My Workspace", "reference_name": "Custom Title"
    }).status_code == 403
    headers = {"Origin": "https://webapp.example", "X-CSRF-Token": csrf}
    response = client.post(endpoint, headers=headers, json={
        "workspace_name": "My Workspace", "reference_name": "Custom Title"
    })
    assert response.status_code == 200, response.text
    assert response.json() == {"workspace_name": "My Workspace", "reference_name": "Custom Title"}
    assert client.get("/api/branding").json()["reference_name"] == "Custom Title"
    assert client.get(endpoint).json()["workspace_name"] == "My Workspace"
    assert store.stat().st_mode & 0o077 == 0
    assert client.post(endpoint, headers=headers, json={
        "workspace_name": " Bad", "reference_name": "Custom Title"
    }).status_code == 422
    assert client.get(endpoint).json()["workspace_name"] == "My Workspace"


def test_password_change_revokes_sessions_and_uses_new_hash(client, monkeypatch, tmp_path):
    from app import admin_settings
    monkeypatch.setattr(admin_settings, "SETTINGS", tmp_path / "private.json")
    origin = {"Origin": "https://webapp.example"}
    first = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin)
    csrf = first.json()["csrf_token"]
    endpoint = "/api/v1/account/password"
    assert client.post(endpoint, json={
        "current_password": "A-very-strong-passphrase-123", "new_password": "Different-strong-password-456"
    }, headers=origin).status_code == 403
    headers = {**origin, "X-CSRF-Token": csrf}
    wrong = client.post(endpoint, headers=headers, json={
        "current_password": "wrong", "new_password": "Different-strong-password-456"
    })
    assert wrong.status_code == 403
    changed = client.post(endpoint, headers=headers, json={
        "current_password": "A-very-strong-passphrase-123", "new_password": "Different-strong-password-456"
    })
    assert changed.status_code == 200, changed.text
    assert changed.json()["sessions_revoked"] is True
    assert client.get("/api/session").status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "Different-strong-password-456"
    }, headers=origin).status_code == 200
    stored = admin_settings.read()
    assert "Different-strong-password-456" not in str(stored)
    assert stored["password_hash"].startswith("pbkdf2_sha256$")


def _stamp(path, hour, minute, second=0):
    import os
    from datetime import datetime, timezone
    when = datetime(2026, 12, 5, hour, minute, second, tzinfo=timezone.utc).timestamp()
    os.utime(path, (when, when))


def test_acceptance_override_restores_env_login(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
    })
    _stamp(store, 9, 25, 42)
    origin = {"Origin": "https://webapp.example"}
    assert client.post("/api/login", json={
        "username": "admin", "password": "Override-strong-password-789"
    }, headers=origin).status_code == 401
    restored = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin)
    assert restored.status_code == 200, restored.text
    assert client.get("/api/session").status_code == 200
    stored = admin_settings.read()
    assert stored["password_hash"] == ""
    assert stored["reference_name"] == "Web App Foundation"


def test_later_password_override_stays(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
    })
    _stamp(store, 10, 0)
    origin = {"Origin": "https://webapp.example"}
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "Override-strong-password-789"
    }, headers=origin).status_code == 200
    assert admin_settings.read()["password_hash"].startswith("pbkdf2_sha256$")


def test_invalid_settings_fall_back_to_env_login(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    store.write_text("{", encoding="utf-8")
    store.chmod(0o600)
    origin = {"Origin": "https://webapp.example"}
    assert client.get("/api/branding").status_code == 503
    response = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin)
    assert response.status_code == 200, response.text
    assert client.get("/api/session").status_code == 200
    assert store.read_text(encoding="utf-8") == "{"


def test_neighbor_seconds_keep_a_different_hash(monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    stored_hash = hash_password("Override-strong-password-789")
    for minute, second in ((25, 0), (25, 41), (25, 43), (25, 59)):
        admin_settings.save({
            "schema": 1,
            "workspace_name": "Web App Foundation",
            "reference_name": "Web App Foundation",
            "password_hash": stored_hash,
        })
        _stamp(store, 9, minute, second)
        assert admin_settings.effective_password_hash() == stored_hash
        assert admin_settings.read()["password_hash"] == stored_hash


def test_branding_read_does_not_retire_the_override(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
    })
    _stamp(store, 9, 25, 42)
    assert client.get("/api/branding").status_code == 200
    assert admin_settings.read()["password_hash"].startswith("pbkdf2_sha256$")


def test_non_ascii_hash_does_not_crash_login(client, monkeypatch, tmp_path):
    import os
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    env_hash = os.environ["APP_ADMIN_PASSWORD_HASH"]
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": "ü" + env_hash[1:],
    })
    _stamp(store, 10, 0)
    response = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers={"Origin": "https://webapp.example"})
    assert response.status_code == 401


def test_non_utf8_settings_fall_back_to_env_login(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    store.write_bytes(b"\xff\xfe")
    store.chmod(0o600)
    response = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers={"Origin": "https://webapp.example"})
    assert response.status_code == 200, response.text
    assert store.read_bytes() == b"\xff\xfe"


def test_invalid_schema_is_not_rewritten_by_login_or_rename(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    body = json.dumps({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
        "extra": "keep",
    })
    store.write_text(body, encoding="utf-8")
    store.chmod(0o600)
    with pytest.raises(ValueError, match="Invalid settings"):
        admin_settings.read()
    origin = {"Origin": "https://webapp.example"}
    assert client.get("/api/branding").status_code == 503
    login = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin)
    assert login.status_code == 200, login.text
    renamed = client.post("/api/v1/account/settings", headers={
        **origin, "X-CSRF-Token": login.json()["csrf_token"]
    }, json={"workspace_name": "Renamed Title", "reference_name": "Renamed Title"})
    assert renamed.status_code == 422
    assert store.read_text(encoding="utf-8") == body


def test_rename_after_retirement_keeps_the_cleared_hash(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
    })
    _stamp(store, 9, 25, 42)
    origin = {"Origin": "https://webapp.example"}
    login = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers=origin)
    assert login.status_code == 200, login.text
    renamed = client.post("/api/v1/account/settings", headers={
        **origin, "X-CSRF-Token": login.json()["csrf_token"]
    }, json={"workspace_name": "Renamed Title", "reference_name": "Renamed Title"})
    assert renamed.status_code == 200, renamed.text
    stored = admin_settings.read()
    assert stored["password_hash"] == ""
    assert stored["workspace_name"] == "Renamed Title"
    assert stored["reference_name"] == "Renamed Title"


def test_retire_write_failure_still_accepts_env_password(client, monkeypatch, tmp_path):
    from app import admin_settings
    store = tmp_path / "admin-settings.json"
    monkeypatch.setattr(admin_settings, "SETTINGS", store)
    admin_settings.save({
        "schema": 1,
        "workspace_name": "Web App Foundation",
        "reference_name": "Web App Foundation",
        "password_hash": hash_password("Override-strong-password-789"),
    })
    _stamp(store, 9, 25, 42)

    def fail_write(_obj):
        raise OSError("disk full")

    monkeypatch.setattr(admin_settings, "_write", fail_write)
    response = client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123"
    }, headers={"Origin": "https://webapp.example"})
    assert response.status_code == 200, response.text
    assert "pbkdf2_sha256$" in store.read_text(encoding="utf-8")


def test_private_settings_rejects_symlink(monkeypatch, tmp_path):
    from app import admin_settings
    actual = tmp_path / "real.json"
    actual.write_text('{"schema":1}')
    shortcut = tmp_path / "shortcut.json"
    shortcut.symlink_to(actual)
    monkeypatch.setattr(admin_settings, "SETTINGS", shortcut)
    import pytest
    with pytest.raises(ValueError):
        admin_settings.read()


def test_shared_connection_login_is_visible_before_commit():
    """One SQLite connection has one transaction.

    A session lookup on that connection sees the login row before commit and
    loses it if the login rolls back. That is the 401 race. Independent
    connections must not observe the uncommitted row, and a new connection
    must observe it after commit.
    """
    from datetime import timedelta
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool, StaticPool
    from app.models import AdminSession, utcnow

    shared = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(shared)
    Shared = sessionmaker(bind=shared, expire_on_commit=False)
    reader = Shared()
    writer = Shared()
    assert reader.connection().connection.dbapi_connection is writer.connection().connection.dbapi_connection
    now = utcnow()
    writer.add(AdminSession(token_hash="a" * 64, csrf_hash="b" * 64, username="admin", expires_at=now + timedelta(hours=1)))
    writer.flush()
    leaked = reader.scalar(select(AdminSession).where(AdminSession.token_hash == "a" * 64))
    assert leaked is not None and leaked.username == "admin"
    writer.rollback()
    assert reader.scalar(select(AdminSession).where(AdminSession.token_hash == "a" * 64)) is None
    reader.close()
    writer.close()
    shared.dispose()


def test_independent_connection_login_is_hidden_until_commit(tmp_path):
    from datetime import timedelta
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool
    from app.models import AdminSession, utcnow

    engine = create_engine(
        f"sqlite:///{tmp_path / 'auth.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    from sqlalchemy import event
    @event.listens_for(engine, "connect")
    def _wal(dbapi, _record):
        cursor = dbapi.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    writer = Session()
    reader = Session()
    assert writer.connection().connection.dbapi_connection is not reader.connection().connection.dbapi_connection
    now = utcnow()
    writer.add(AdminSession(token_hash="c" * 64, csrf_hash="d" * 64, username="admin", expires_at=now + timedelta(hours=1)))
    writer.flush()
    assert reader.scalar(select(AdminSession).where(AdminSession.token_hash == "c" * 64)) is None
    writer.commit()
    reader.close()
    fresh = Session()
    found = fresh.scalar(select(AdminSession).where(AdminSession.token_hash == "c" * 64))
    assert found is not None and found.username == "admin"
    fresh.close()
    writer.close()
    engine.dispose()


def test_branding_default_and_control_characters(monkeypatch, tmp_path):
    from app import admin_settings
    monkeypatch.setattr(admin_settings, "SETTINGS", tmp_path / "brand.json")
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    assert admin_settings.public()["reference_name"] == "基座验收中心"
    import pytest
    with pytest.raises(ValueError):
        admin_settings.validate_name("Title\nInjected")
    with pytest.raises(ValueError):
        admin_settings.validate_name(" ")


def test_failed_preview_deploy_exposes_disabled_automatic_replacement(client, monkeypatch):
    from app import operations, preview_macci_target

    monkeypatch.setattr(operations, "deploy_status", lambda _: {"state": "update_held"})
    monkeypatch.setattr(preview_macci_target, "rollback_observer_status", lambda: "verified")
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    path = "/api/v1/deploy/status"
    assert client.get(path).status_code == 401
    assert client.post("/api/login", json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    }, headers={"Origin": "https://webapp.example"}).status_code == 200
    body = client.get(path).json()
    assert body["state"] == "initializing"
    assert body["snapshot_state"] == "initializing" and body["stale"] is True
    monkeypatch.delenv("APP_BASE_PREVIEW")
    assert "automatic_deployment_replacement" not in client.get(path).json()


def test_active_refresh_spawn_error_returns_unavailable(client, monkeypatch, tmp_path):
    from app import development_tasks, pr_tracking
    from scripts import sync_development_tasks

    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "enabled", lambda: True)

    def fail(*args, **kwargs):
        raise OSError("private worker startup details")

    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", fail)
    origin = {"Origin": "https://webapp.example"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "A-very-strong-passphrase-123",
    })
    assert login.status_code == 200
    response = client.post("/api/v1/development-tasks/active-refresh", headers={
        **origin, "X-CSRF-Token": login.json()["csrf_token"],
    })
    assert response.status_code == 503
    assert response.json() == {"detail": "活跃PR同步进程启动失败"}
    assert sync_development_tasks.active_refresh_status()["reason"] == "WorkerStartFailed"
