"""Feedback API regression: authenticated, CSRF protected, database-backed."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app import feedback_progress
from app.db import Base, get_db
from app.main import app
from app.auth import hash_password
from scripts import sync_feedback

@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_progress, 'CACHE_PATH', tmp_path / 'feedback-progress.json')
    engine=create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session=sessionmaker(bind=engine)
    def override():
        with Session() as db:
            yield db
    app.dependency_overrides[get_db]=override
    monkeypatch.setattr(sync_feedback, "SessionLocal", Session)
    monkeypatch.setenv("APP_ADMIN_USERNAME","admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH",hash_password("secure-password-for-tests-123"))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN","https://app.example.com")
    monkeypatch.setenv("APP_COOKIE_SECURE","true")
    monkeypatch.delenv("APP_API_TOKEN",raising=False)
    with TestClient(app,base_url="https://app.example.com") as c:
        yield c
    app.dependency_overrides.clear()
    engine.dispose()

def test_feedback_requires_login_and_csrf(client):
    payload={"category":"bug","message":"Regression: test feedback submission"}
    origin={"Origin":"https://app.example.com"}
    assert client.post("/api/v1/feedback",json=payload,headers=origin).status_code==401
    login=client.post("/api/login",json={"username":"admin","password":"secure-password-for-tests-123"},headers=origin)
    assert login.status_code==200
    assert client.post("/api/v1/feedback",json=payload,headers=origin).status_code==403
    headers={**origin,"X-CSRF-Token":login.json()["csrf_token"]}
    bad=client.post("/api/v1/feedback",json={"category":"secret","message":"Should reject invalid category"},headers=headers)
    assert bad.status_code==422
    created=client.post("/api/v1/feedback",json=payload,headers=headers)
    assert created.status_code==200
    assert created.json()["status"]=="pending"
    records=client.get("/api/v1/feedback")
    assert records.status_code==200
    assert records.json()[0]["id"]==created.json()["id"]
    assert records.json()[0]["github_issue_number"] is None
    assert records.json()[0]["message"]==payload["message"]
    assert records.json()[0]["created_at"]
    assert records.json()[0]["synced_at"] is None
    assert records.json()[0]["overall_status"] == "pending_sync"
    assert client.post("/api/logout",headers=headers).status_code==200
    assert client.get("/api/v1/feedback").status_code==401


def test_foundation_only_routes_new_explicit_submissions(client, monkeypatch):
    from app import feedback_queue
    from sqlalchemy import select
    from app.models import UserFeedback

    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    headers = {**origin, "X-CSRF-Token": login.json()["csrf_token"]}
    payload = {"category": "suggestion", "message": "Valid suggestion for the queue"}
    assert client.post("/api/v1/feedback", headers=headers, json=payload).json()["status"] == "pending"
    monkeypatch.setenv("APP_PREVIEW_FEEDBACK", "1")
    monkeypatch.setattr(sync_feedback, "REPO", feedback_queue.FOUNDATION_REPOSITORY)
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: (sync_feedback.REPO, "preview"))
    draft = client.post("/api/v1/feedback/drafts", headers=headers, json=payload).json()
    admitted = client.post(f"/api/v1/feedback/drafts/{draft['id']}/submit", headers=headers, json=payload)
    assert admitted.json()["status"] == feedback_queue.PENDING_DEVELOPMENT
    untouched = client.post("/api/v1/feedback/drafts", headers=headers, json=payload).json()["id"]
    labels = []

    def github(method, path, data=None):
        if method == "GET":
            return []
        labels.append(data.get("labels"))
        return {**data, "number": 120 + len(labels), "author_association": "OWNER",
                "labels": [{"name": name} for name in data.get("labels", [])], "state": "open"}

    monkeypatch.setattr(sync_feedback, "github", github)
    monkeypatch.setattr(feedback_queue.agent_pool, "call", lambda *_: {
        "repository": sync_feedback.REPO, "environment": "main",
    })
    assert sync_feedback.main() == 0
    assert labels == [None]
    monkeypatch.setattr(feedback_queue.agent_pool, "call", lambda _, route: {
        "identity": {"repository": sync_feedback.REPO, "environment": "preview"},
        "sources": {"sources": [{"kind": "github", "location": sync_feedback.REPO, "scope": "preview-demand"}]},
    }[route])
    assert sync_feedback.main() == sync_feedback.main() == 0
    assert labels == [None, ["preview-demand"]]
    with sync_feedback.SessionLocal() as db:
        saved = db.scalars(select(UserFeedback).where(UserFeedback.id == untouched)).one()
        assert saved.status == "draft" and saved.github_issue_number is None


def test_feedback_worker_retries_and_reuses_existing_issue(client, monkeypatch):
    from urllib.error import URLError
    from urllib.parse import parse_qs, urlsplit

    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    feedback = client.post(
        "/api/v1/feedback",
        headers={**origin, "X-CSRF-Token": login.json()["csrf_token"]},
        json={"category": "acceptance", "message": "Feedback sync regression"},
    ).json()
    marker = f"[APP-FEEDBACK #{feedback['id']}]"
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    calls = []

    def github(method, path, data=None):
        calls.append(method)
        if method == "GET":
            url = urlsplit(path)
            assert url.path == f"/repos/{sync_feedback.REPO}/issues"
            query = parse_qs(url.query)
            assert query["state"] == ["all"]
            assert query["since"][0].endswith("Z")
            if calls == ["GET"]:
                return []
            if query["page"] == ["1"]:
                pull = {"title": f"{marker} acceptance", "number": 41, "pull_request": {}}
                untrusted = {"title": f"{marker} acceptance", "number": 43,
                             "author_association": "NONE", "body": metadata}
                wrong_link = {**untrusted, "number": 44, "author_association": "OWNER",
                              "body": metadata.replace(f"ID: {feedback['id']}", "ID: 999")}
                return [pull, untrusted, wrong_link] + [{"title": "Unrelated issue"}] * 97
            assert query["page"] == ["2"]
            return [{"title": f"{marker} acceptance", "number": 42, "state": "closed",
                     "author_association": "OWNER", "body": metadata}]
        assert path == f"/repos/{sync_feedback.REPO}/issues"
        assert data["title"] == f"{marker} acceptance"
        assert "Feedback sync regression" in data["body"]
        raise URLError("simulated response lost after issue creation")

    metadata = (f"Source: {sync_feedback.feedback_source()} admin feedback\n"
                f"Internal feedback ID: {feedback['id']}\nCategory: acceptance")
    monkeypatch.setattr(sync_feedback, "github", github)
    sync_feedback.main()
    assert client.get("/api/v1/feedback").json()[0]["status"] == "pending"
    sync_feedback.main()
    result = client.get("/api/v1/feedback").json()[0]
    assert result["status"] == "synced"
    assert result["github_issue_number"] == 42
    sync_feedback.main()
    assert calls == ["GET", "POST", "GET", "GET"]


@pytest.mark.parametrize("mode", ["create", "route", "missing", "invalid", "trusted_login"])
def test_gitea_feedback_routes_bug_using_repository_label_id(client, monkeypatch, capsys, mode):
    from app import feedback_queue

    repo = feedback_queue.FOUNDATION_REPOSITORY
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FEEDBACK_TRUSTED_LOGINS", "preview-test-bot")
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    monkeypatch.setattr(sync_feedback, "REPO", repo)
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: (repo, "preview"))
    monkeypatch.setattr(feedback_queue.agent_pool, "call", lambda _, route: {
        "identity": {"repository": repo, "environment": "preview"},
        "sources": {"sources": [{"kind": "github", "location": repo, "scope": "preview-demand"}]},
    }[route])
    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    feedback = client.post(
        "/api/v1/feedback",
        headers={**origin, "X-CSRF-Token": login.json()["csrf_token"]},
        json={"category": "bug", "message": "Gitea feedback regression"},
    ).json()
    assert feedback["status"] == feedback_queue.PENDING_DEVELOPMENT
    issue = {
        "number": 42, "state": "open", "labels": [], "user": {"id": 10},
        "title": f"[APP-FEEDBACK #{feedback['id']}] bug",
        "body": (f"Source: {sync_feedback.feedback_source()} admin feedback\n"
                 f"Internal feedback ID: {feedback['id']}\nCategory: bug"),
    }
    if mode == "trusted_login":
        issue["user"] = {"id": 11, "login": "Preview-Test-Bot"}
    repo_path = f"/repos/{repo}"
    label = {"id": 17, "name": "preview-demand"}
    posts = []

    def github(method, path, data=None):
        if method == "GET":
            if path == f"{repo_path}/assignees":
                assert mode != "trusted_login"
                return [{"id": 10}]
            if path.startswith(f"{repo_path}/issues?"):
                return [issue] if mode == "route" else []
            if path == f"{repo_path}/labels?limit=50&page=1":
                return [{"id": i, "name": f"other-{i}"} for i in range(100, 150)]
            assert path == f"{repo_path}/labels?limit=50&page=2"
            if mode == "missing":
                return []
            if mode == "invalid":
                return [{**label, "id": "17"}]
            return [label]
        assert method == "POST"
        assert data["labels"] == [17]
        posts.append(path)
        if mode == "route":
            return [label]
        assert data["title"] == issue["title"]
        return {**issue, "body": data["body"], "labels": [label]}

    monkeypatch.setattr(sync_feedback, "github", github)
    error = {"missing": "was not found", "invalid": "has no valid ID"}.get(mode)
    assert sync_feedback.main() == (1 if error else 0)
    saved = client.get("/api/v1/feedback").json()[0]
    if error:
        assert posts == []
        assert saved["status"] == feedback_queue.PENDING_DEVELOPMENT
        assert saved["github_issue_number"] is None
        assert f"Gitea label 'preview-demand' {error}" in capsys.readouterr().out
    else:
        assert posts == [f"{repo_path}/issues/42/labels" if mode == "route" else f"{repo_path}/issues"]
        assert saved["status"] == "synced"
        assert saved["github_issue_number"] == 42


def test_gitea_progress_skips_legacy_links_on_later_runs(client, monkeypatch, capsys):
    from urllib.error import HTTPError
    from app.models import UserFeedback, utcnow

    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    with sync_feedback.SessionLocal() as db:
        legacy_missing, legacy_collision, gitea_feedback = [
            UserFeedback(category="bug", message="Progress check", status="synced",
                         github_issue_number=number, synced_at=utcnow())
            for number in (246, 13, 13)
        ]
        db.add_all([legacy_missing, legacy_collision, gitea_feedback])
        db.commit()
        missing_id, collision_id, active_id = legacy_missing.id, legacy_collision.id, gitea_feedback.id

    repo_path = f"/repos/{sync_feedback.REPO}"
    calls = []

    def read_progress(path):
        calls.append(path)
        if path == f"{repo_path}/issues/246":
            raise HTTPError(path, 404, "Not Found", {}, None)
        if path == f"{repo_path}/issues/13":
            return {
                "number": 13, "user": {"id": 10}, "title": f"[APP-FEEDBACK #{active_id}] bug",
                "body": (f"Source: {sync_feedback.feedback_source()} admin feedback\n"
                         f"Internal feedback ID: {active_id}\nCategory: bug"),
            }
        assert path == f"{repo_path}/issues/13/comments?limit=50&page=1"
        return []

    monkeypatch.setattr(sync_feedback, "read_progress", read_progress)
    monkeypatch.setattr(sync_feedback, "github", lambda method, path: (
        [{"id": 10}] if (method, path) == ("GET", f"{repo_path}/assignees") else pytest.fail(path)
    ))
    assert sync_feedback.refresh_progress() == 0
    assert calls.count(f"{repo_path}/issues/246") == 1
    assert calls.count(f"{repo_path}/issues/13") == 2
    cache = feedback_progress.load_cache()
    assert cache["13"]["feedback_id"] == active_id
    assert cache["246"]["overall_status"] == "legacy_migration_record"
    assert f"legacy:{missing_id}:246" in cache
    assert f"legacy:{collision_id}:13" in cache
    calls.clear()
    assert sync_feedback.refresh_progress() == 0
    assert calls == []
    assert "Feedback progress refresh failed" not in capsys.readouterr().out


def test_feedback_developer_reply_refresh_preserves_last_good_state(client, monkeypatch):
    from datetime import timedelta
    from urllib.error import URLError
    from app.models import UserFeedback, utcnow
    import json

    with sync_feedback.SessionLocal() as db:
        row = UserFeedback(category="bug", message="Check development status", status="synced",
                           github_issue_number=13, synced_at=utcnow())
        db.add(row)
        db.commit()
        feedback_id = row.id
    login = client.post("/api/login", headers={"Origin": "https://app.example.com"}, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    assert login.status_code == 200
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    def github(method, path, data=None):
        assert method == "GET"
        if path == f"/repos/{sync_feedback.REPO}/issues/13":
            return {"number": 13, "title": f"[APP-FEEDBACK #{feedback_id}] bug",
                    "author_association": "OWNER",
                    "body": (f"Source: {sync_feedback.feedback_source()} admin feedback\n"
                             f"Internal feedback ID: {feedback_id}\nCategory: bug")}
        assert path == f"/repos/{sync_feedback.REPO}/issues/13/comments?per_page=100&page=1"
        return [{"id": 1, "author_association": "OWNER",
                 "created_at": "2026-11-22T02:01:00Z", "updated_at": "2026-11-22T02:01:00Z",
                 "body": "[APP_PROGRESS] " + json.dumps({"status": "claimed", "reply": "已领取"})}]
    monkeypatch.setattr(sync_feedback, "github", github)
    assert sync_feedback.refresh_progress() == 0
    before = client.get("/api/v1/feedback").json()[0]
    assert before["overall_status"] == "claimed"
    assert before["claimed_at"] == "2026-11-22T02:01:00+00:00"
    assert before["developer_reply"] == "已领取"
    assert before["synced_at"]
    assert before["development_started_at"] is None
    cache = feedback_progress.load_cache()
    assert cache["13"]["feedback_id"] == feedback_id
    cache["13"]["checked_at"] = (utcnow() - timedelta(minutes=11)).isoformat()
    feedback_progress.save_cache(cache)
    def unavailable(*args, **kwargs):
        raise URLError("simulated unavailable GitHub")
    monkeypatch.setattr(sync_feedback, "github", unavailable)
    assert sync_feedback.refresh_progress() == 1
    after = client.get("/api/v1/feedback").json()[0]
    assert after["overall_status"] == "claimed"
    assert after["developer_reply"] == "已领取"
    assert after["progress_stale"]
    monkeypatch.setattr(sync_feedback, "github", lambda *args: {"number": 13})
    assert sync_feedback.refresh_progress() == 1
    assert "13" not in feedback_progress.load_cache()

def test_private_attachment_roundtrip(client,monkeypatch,tmp_path):
    import base64, io
    from PIL import Image
    from app import feedback_attachments
    monkeypatch.setattr(feedback_attachments,"ROOT",tmp_path/"images")
    out=io.BytesIO()
    Image.new("RGB",(12,12),"red").save(out,"PNG")
    screenshot=base64.b64encode(out.getvalue()).decode()
    origin={"Origin":"https://app.example.com"}
    login=client.post("/api/login",headers=origin,json={"username":"admin","password":"secure-password-for-tests-123"})
    headers={**origin,"X-CSRF-Token":login.json()["csrf_token"]}
    payload={"category":"bug","message":"Screenshot evidence test","screenshots":[screenshot]}
    assert client.post("/api/v1/feedback",headers=headers,json=payload).status_code==200
    url=client.get("/api/v1/feedback").json()[0]["attachments"][0]["url"]
    r=client.get(url)
    assert r.status_code==200 and r.headers["content-type"]=="image/jpeg"
    assert client.post("/api/v1/feedback",headers=headers,json={**payload,"screenshots":["invalid"]}).status_code==422
    client.post("/api/logout",headers=headers)
    assert client.get(url).status_code==401


def test_attachment_rejects_aggregate_before_decode(monkeypatch):
    from app import feedback_attachments as a
    monkeypatch.setattr(a, "MAX_TOTAL", 12)
    monkeypatch.setattr(a, "MAX_ENCODED", 32)
    with pytest.raises(ValueError,match="总大小"):
        a.normalize(["A"*32,"A"*32])

def test_attachment_rejects_oversized_encoded_input(monkeypatch):
    from app import feedback_attachments as a
    monkeypatch.setattr(a,"MAX_ENCODED",16)
    with pytest.raises(ValueError,match="单张"):
        a.normalize(["A"*20])


def test_feedback_prefers_shared_token(monkeypatch):
    monkeypatch.setenv("APP_GITHUB_TOKEN","shared-test-token")
    monkeypatch.setenv("APP_GITHUB_FEEDBACK_TOKEN","legacy-test-token")
    assert sync_feedback.feedback_token()=="shared-test-token"
    monkeypatch.delenv("APP_GITHUB_TOKEN")
    monkeypatch.delenv("APP_GITHUB_PR_TOKEN",raising=False)
    assert sync_feedback.feedback_token()=="legacy-test-token"


def test_draft_is_editable_and_never_synced_until_submit(client, monkeypatch):
    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123"})
    headers = {**origin, "X-CSRF-Token": login.json()["csrf_token"]}
    draft = client.post("/api/v1/feedback/drafts", headers=headers,
                        json={"category":"suggestion","message":""}).json()
    assert draft["status"] == "draft"
    path = f"/api/v1/feedback/drafts/{draft['id']}"
    payload = {"category":"bug","message":"Revised draft content"}
    assert client.put(path, headers=headers, json=payload).status_code == 200
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    calls = []
    def github(method, path, data=None):
        calls.append(method)
        if method == "GET":
            return []
        return {"number": 99, "title": data["title"], "body": data["body"],
                "author_association": "OWNER"}
    monkeypatch.setattr(sync_feedback, "github", github)
    assert sync_feedback.main() == 0
    assert calls == []
    assert client.get("/api/v1/feedback").json()[0]["overall_status"] == "draft"
    assert client.post(path+"/submit", headers=headers, json=payload).json()["status"] == "pending"
    assert client.put(path, headers=headers, json=payload).status_code == 409
    assert client.post(path+"/submit", headers=headers, json=payload).status_code == 409
    assert sync_feedback.main() == 0
    assert calls == ["GET","POST"]
    assert client.get("/api/v1/feedback").json()[0]["github_issue_number"] == 99
