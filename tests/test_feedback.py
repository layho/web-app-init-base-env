"""Feedback API regression: authenticated, CSRF protected, database-backed."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app import feedback_progress, feedback_queue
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
    # A generated-app TestClient resolves its own signed repository; tests that
    # exercise the default unconfigured path must start detached from it.
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: None)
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
        "execution/feedback": {"feedback": []},
    }[route])
    assert sync_feedback.main() == sync_feedback.main() == 0
    assert labels == [None, ["preview-demand"]]
    with sync_feedback.SessionLocal() as db:
        saved = db.scalars(select(UserFeedback).where(UserFeedback.id == untouched)).one()
        assert saved.status == "draft" and saved.github_issue_number is None


@pytest.mark.parametrize("existing_login, expected_issue", [
    (None, 122),
    ("layho", 121),
    ("basepreview-web", 121),
    ("FEEDBACK-BOT", 121),
    ("untrusted-user", 122),
])
def test_gitea_feedback_routes_bug_using_repository_label_id(
    client, monkeypatch, existing_login, expected_issue,
):
    from app import feedback_queue

    repo = feedback_queue.FOUNDATION_REPOSITORY
    label = feedback_queue.DEVELOPMENT_LABEL
    label_id = 27
    issues_path = f"/repos/{repo}/issues"
    labels_path = f"/repos/{repo}/labels"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_PREVIEW_FEEDBACK", "1")
    monkeypatch.setenv("APP_FEEDBACK_TRUSTED_LOGINS", "basepreview-web, feedback-bot")
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    monkeypatch.setattr(sync_feedback, "REPO", repo)
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: (repo, "preview"))
    monkeypatch.setattr(feedback_queue.pr_tracking, "snapshot", lambda: {"prs": []})
    routes = {
        "identity": {"repository": repo, "environment": "preview"},
        "sources": {"sources": [{"kind": "github", "location": repo, "scope": label}]},
        "execution/feedback": {"feedback": []},
    }

    def agent_call(service, route):
        assert service == "application"
        return routes[route]

    monkeypatch.setattr(feedback_queue.agent_pool, "call", agent_call)
    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    assert login.status_code == 200
    created = client.post(
        "/api/v1/feedback",
        headers={**origin, "X-CSRF-Token": login.json()["csrf_token"]},
        json={"category": "bug", "message": "Route a bug through the registered Gitea label"},
    )
    assert created.status_code == 200
    assert created.json()["status"] == feedback_queue.PENDING_DEVELOPMENT
    feedback_id = created.json()["id"]
    title = f"[APP-FEEDBACK #{feedback_id}] bug"
    body = (f"Source: {sync_feedback.feedback_source()} admin feedback\n"
            f"Internal feedback ID: {feedback_id}\nCategory: bug")
    development_label = {"id": label_id, "name": label}
    calls = []

    def forge(method, path, data=None):
        calls.append((method, path.split("?", 1)[0]))
        if method == "GET" and path.startswith(issues_path + "?"):
            if existing_login is None:
                return []
            return [{"number": 121, "title": title, "body": body,
                     "user": {"login": existing_login}, "state": "open", "labels": []}]
        if method == "GET":
            assert path == f"{labels_path}?per_page=100"
            return [{"id": 9, "name": "unrelated"}, development_label]
        assert method == "POST"
        assert data["labels"] == [label_id]
        if path == f"{issues_path}/121/labels":
            return [development_label]
        assert path == issues_path
        assert data["title"] == title
        assert data["body"].startswith(body + "\n\n")
        return {"number": 122, "title": data["title"], "body": data["body"],
                "user": {"login": "basepreview-web"}, "labels": [development_label]}

    monkeypatch.setattr(sync_feedback, "github", forge)
    assert sync_feedback.main() == 0
    post_path = f"{issues_path}/121/labels" if expected_issue == 121 else issues_path
    assert calls == [("GET", issues_path), ("GET", labels_path), ("POST", post_path)]
    listed = client.get("/api/v1/feedback")
    assert listed.status_code == 200
    [record] = listed.json()
    assert record["id"] == feedback_id
    assert record["status"] == "synced"
    assert record["github_issue_number"] == expected_issue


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


def test_closed_issue_does_not_hide_a_failed_delivery_chain(client, monkeypatch):
    """Issue close is not acceptance, and a failed test stays on the list."""
    from app import pr_tracking, release_acceptance
    from app.models import UserFeedback, utcnow

    sha = "a" * 40
    with sync_feedback.SessionLocal() as db:
        row = UserFeedback(category="suggestion", message="链路状态应反映失败测试", status="synced",
                           github_issue_number=167, synced_at=utcnow())
        db.add(row)
        db.commit()
        feedback_id = row.id
    feedback_progress.save_cache({
        "167": {"feedback_id": feedback_id, "checked_at": utcnow().isoformat(),
                "overall_status": "submitted", "developer_pr": 19, "delivered_sha": sha},
    })
    monkeypatch.setattr(feedback_queue, "execution_evidence", lambda: {})
    monkeypatch.setattr(pr_tracking, "enabled", lambda: True)
    monkeypatch.setattr(pr_tracking, "snapshot", lambda: {"stale": False, "synced_at": "2026-12-09T00:00:00+00:00", "prs": [{
        "number": 19, "head": sha, "linked_issues": [167],
        "test": {"state": "failure", "phase": "pytest-failed", "finished_at": "2026-12-09T01:10:00+00:00"},
        "merge_state": "open", "deployment": {"state": "not_merged"},
    }]})
    monkeypatch.setattr(release_acceptance, "forge_provider", lambda: "gitea")
    monkeypatch.setattr("app.main.gitea_issue_states", lambda numbers: {
        167: {"state": "closed", "closed_at": "2026-12-09T02:00:00+00:00"},
    })
    login = client.post("/api/login", headers={"Origin": "https://app.example.com"}, json={
        "username": "admin", "password": "secure-password-for-tests-123",
    })
    assert login.status_code == 200
    record = client.get("/api/v1/feedback").json()[0]
    assert record["overall_status"] == "submitted"
    assert record["phase_text"] == "测试失败 · 等待修复"
    assert record["next_trigger_label"] == "等待修复后重新测试"
    assert record["delivery"]["current_stage"] == "failed"
    assert record["delivery"]["phase_text"] == record["phase_text"]
    accepted = next(step for step in record["delivery"]["steps"] if step["key"] == "accepted")
    assert accepted["state"] == "pending"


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


def test_feedback_task_name_version_and_markdown_are_persisted(client):
    from app import feedback_tasks
    origin = {"Origin": "https://app.example.com"}
    login = client.post("/api/login", json={"username": "admin", "password": "secure-password-for-tests-123"}, headers=origin)
    headers = {**origin, "X-CSRF-Token": login.json()["csrf_token"]}
    payload = {"category": "suggestion", "message": "# 标题\n\n**加粗** 与 - 列表",
               "task_name": "可识别的任务名称", "version_enabled": True}
    created = client.post("/api/v1/feedback", json=payload, headers=headers)
    assert created.status_code == 200
    rows = client.get("/api/v1/feedback").json()
    row = next(item for item in rows if item["id"] == created.json()["id"])
    assert row["task_name"] == "可识别的任务名称"
    assert row["version"] == feedback_tasks.next_version()
    assert row["version_enabled"] is True
    assert row["message"].startswith("# 标题")

    draft = client.post("/api/v1/feedback/drafts", headers=headers,
                        json={"category": "suggestion", "message": "", "task_name": "草稿任务", "version_enabled": False})
    assert draft.status_code == 200
    draft_id = draft.json()["id"]
    edited = client.put(f"/api/v1/feedback/drafts/{draft_id}", headers=headers,
                        json={"category": "suggestion", "message": "草稿正文", "task_name": "草稿任务改名", "version_enabled": True})
    assert edited.status_code == 200
    submitted = client.post(f"/api/v1/feedback/drafts/{draft_id}/submit", headers=headers,
                            json={"category": "suggestion", "message": "草稿正文最终内容", "task_name": "草稿任务改名", "version_enabled": True})
    assert submitted.status_code == 200
    rows = client.get("/api/v1/feedback").json()
    row = next(item for item in rows if item["id"] == draft_id)
    assert row["task_name"] == "草稿任务改名"
    assert row["version"] == feedback_tasks.next_version()


def test_issue_state_sync_exposes_sanitized_gitea_http_failure(monkeypatch):
    from app import main, release_acceptance

    monkeypatch.setattr(release_acceptance, "forge_provider", lambda: "gitea")
    monkeypatch.setattr(release_acceptance, "github_token", lambda: "configured")
    monkeypatch.setattr(main.pr_tracking, "target", lambda: ("layho/app-repo", "main"))
    def missing_issue(*_args, **_kwargs):
        raise release_acceptance.AcceptanceError("GH-REST-404：GitHub 请求失败")
    monkeypatch.setattr(release_acceptance, "github", missing_issue)
    result = main.gitea_issue_states([323], include_status=True)
    assert result["states"] == {}
    assert result["stale"] is True
    assert result["sanitized_error"] == "GiteaIssueStatusUnavailable (HTTP404)"
    assert result["missing_numbers"] == [323]
    assert result["failed_numbers"] == {"323": "HTTP404"}


def test_issue_state_sync_uses_bound_application_repository(monkeypatch):
    from app import main, release_acceptance

    calls = []
    monkeypatch.setattr(release_acceptance, "forge_provider", lambda: "gitea")
    monkeypatch.setattr(release_acceptance, "github_token", lambda: "configured")
    monkeypatch.setattr(main.pr_tracking, "target", lambda: ("layho/issue513-lifecycle-probe", "main"))
    monkeypatch.setattr(release_acceptance, "github", lambda path, **kwargs: (
        calls.append((path, kwargs)) or {"number": 2, "state": "open", "closed_at": None}))

    result = main.gitea_issue_states([2], include_status=True)

    assert calls == [("/repos/layho/issue513-lifecycle-probe/issues/2", {"consumer": "delivery"})]
    assert result["states"] == {2: {"state": "open", "closed_at": None}}
    assert result["stale"] is False


def test_issue_state_sync_without_application_binding_does_not_query_forge(monkeypatch):
    from app import main, release_acceptance

    monkeypatch.setattr(release_acceptance, "forge_provider", lambda: "gitea")
    monkeypatch.setattr(release_acceptance, "github_token", lambda: "configured")
    monkeypatch.setattr(main.pr_tracking, "target", lambda: None)
    monkeypatch.setattr(release_acceptance, "github", lambda *_args, **_kwargs: (
        pytest.fail("unbound app must not query forge")))

    result = main.gitea_issue_states([2], include_status=True)

    assert result["states"] == {}
    assert result["stale"] is True
    assert result["sanitized_error"] == "ForgeUnavailable"


@pytest.mark.parametrize("provider", ["github", "gitea"])
def test_application_feedback_isolation(tmp_path, monkeypatch, provider):
    import json
    from app import pr_tracking, api_query_snapshot
    path = tmp_path / ".app-init.json"
    origin = "https://pre-app.example.com"
    path.write_text(json.dumps({"repository": "example/web-app", "domain": "app.example.com",
        "environments": {"preview": {"domain": "pre-app.example.com", "public_origin": origin}}}))
    monkeypatch.setattr(pr_tracking, "METADATA", path)
    monkeypatch.setenv("APP_FORGE_PROVIDER", provider)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PREVIEW_FEEDBACK", "1")
    for track, source in [("main", "app.example.com"), ("preview", "pre-app.example.com")]:
        monkeypatch.setenv("TRACK_BRANCH", track)
        monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://" + source)
        assert pr_tracking.target() == ("example/web-app", track)
        assert api_query_snapshot.identity()["environment"] == track
        assert sync_feedback.feedback_repository() == "example/web-app"
        assert sync_feedback.feedback_source() == source
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    assert pr_tracking.target() is None
    with pytest.raises(ValueError, match="Unverified"):
        sync_feedback.feedback_repository()
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    assert sync_feedback.feedback_repository() == feedback_queue.FOUNDATION_REPOSITORY
    assert sync_feedback.feedback_source() == "base.layho.com"


def test_single_runtime_labels_only_unclaimed_synced_issues(client, monkeypatch):
    from app.models import UserFeedback

    repo = "layho/xz-ti-hunter"
    monkeypatch.setattr(sync_feedback, "REPO", repo)
    monkeypatch.setattr(sync_feedback, "TOKEN", "local-test-only")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: (repo, "main"))
    monkeypatch.setattr(feedback_queue.pr_tracking, "runtime_mode", lambda: "single")
    claims = {"feedback": []}

    def agent(_service, route):
        if route == "execution/feedback":
            return claims
        return {
            "identity": {"repository": repo, "environment": "main"},
            "sources": {"sources": [{
                "kind": "gitea", "location": repo, "scope": "preview-demand"}]},
        }[route]

    monkeypatch.setattr(feedback_queue.agent_pool, "call", agent)
    with sync_feedback.SessionLocal() as db:
        db.add(UserFeedback(category="suggestion", message="submitted requirement",
                            status="synced", github_issue_number=44, version_enabled=False))
        db.add(UserFeedback(category="acceptance", message="old receipt",
                            status="synced", github_issue_number=41, version_enabled=False))
        db.add(UserFeedback(category="suggestion", message="already closed",
                            status="synced", github_issue_number=34, version_enabled=False))
        db.commit()
    calls = []

    def github(method, path, data=None):
        calls.append((method, path.split("?", 1)[0]))
        if method == "GET" and path.endswith("/labels?per_page=100"):
            return [{"id": 9, "name": "preview-demand"}]
        if method == "GET" and path.endswith("/issues/44"):
            return {"number": 44, "state": "open", "comments": 0, "assignees": [],
                    "body": "Category: suggestion\n", "labels": []}
        if method == "GET" and path.endswith("/issues/34"):
            return {"number": 34, "state": "closed", "comments": 0, "assignees": [],
                    "body": "Category: suggestion\n", "labels": []}
        if method == "POST" and path.endswith("/issues/44/labels"):
            return [{"id": 9, "name": "preview-demand"}]
        raise AssertionError(method + " " + path)

    monkeypatch.setattr(sync_feedback, "github", github)
    assert sync_feedback.main() == 0
    assert ("POST", f"/repos/{repo}/issues") not in calls
    assert ("POST", f"/repos/{repo}/issues/44/labels") in calls
    assert not any(path.endswith("/issues/41/labels") for _method, path in calls)
    assert not any(path.endswith("/issues/34/labels") for _method, path in calls)
    calls.clear()
    claims["feedback"] = [{"external_id": 44}]
    assert sync_feedback.main() == 0
    assert not any(method == "POST" for method, _path in calls)

    def unavailable(_service, route):
        if route == "execution/feedback":
            raise RuntimeError("claim state down")
        return agent(_service, route)

    monkeypatch.setattr(feedback_queue.agent_pool, "call", unavailable)
    calls.clear()
    claims["feedback"] = []
    assert sync_feedback.main() == 0
    assert not any(method == "POST" for method, _path in calls)
