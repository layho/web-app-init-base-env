"""Development-document uploads are stored, shown, and given to the agent before coding."""
import base64
import io
import json
import zlib

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import feedback_attachments, feedback_progress, feedback_queue
from app.auth import hash_password
from app.db import Base, get_db
from app.main import app
from deploy.agent_service.executor import task_prompt
from deploy.agent_service.github import event_from_issue
from scripts import sync_feedback


def build_pdf(content, *, flate=False, ascii85=False, extra=b"", fonts=b""):
    stream = zlib.compress(content) if flate else content
    filt = b"/Filter /FlateDecode " if flate else b""
    if ascii85:
        stream = base64.a85encode(stream) + b"~>"
        filt = b"/Filter [/ASCII85Decode /FlateDecode] " if flate else b"/Filter /ASCII85Decode "
    return (
        b"%PDF-1.4\n" + extra +
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R " + fonts + b" >> >> >>\nendobj\n"
        b"4 0 obj\n<< " + filt + b"/Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream\nendobj\n"
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
        b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


def encode(raw):
    return base64.b64encode(raw).decode()


HTML = "<!DOCTYPE html><html><body><main><div>原型卡片</div></main></body></html>".encode()
PDF = build_pdf(b"BT (Use the card layout) Tj ET")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_progress, "CACHE_PATH", tmp_path / "feedback-progress.json")
    monkeypatch.setattr(feedback_attachments, "ROOT", tmp_path / "images")
    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override
    monkeypatch.setattr(sync_feedback, "SessionLocal", Session)
    monkeypatch.setenv("APP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("APP_ADMIN_PASSWORD_HASH", hash_password("secure-password-for-tests-123"))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://app.example.com")
    monkeypatch.setenv("APP_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    monkeypatch.setattr(feedback_queue.pr_tracking, "target", lambda: None)
    with TestClient(app, base_url="https://app.example.com") as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()


def login(client):
    origin = {"Origin": "https://app.example.com"}
    response = client.post("/api/login", headers=origin, json={
        "username": "admin", "password": "secure-password-for-tests-123"})
    assert response.status_code == 200
    return {**origin, "X-CSRF-Token": response.json()["csrf_token"]}


def test_pdf_text_covers_literal_flate_unicode_and_cmap():
    assert feedback_attachments.extract_pdf_text(PDF) == "Use the card layout"
    flate = build_pdf(b"BT (Use the card layout) Tj ET", flate=True)
    assert feedback_attachments.extract_pdf_text(flate) == "Use the card layout"
    spaced = build_pdf(b"BT [(Card) -120 (layout)] TJ ET")
    assert feedback_attachments.extract_pdf_text(spaced) == "Card layout"
    escaped = build_pdf(b"BT (say \\(hello\\)) Tj ET")
    assert feedback_attachments.extract_pdf_text(escaped) == "say (hello)"
    utf16 = b"\xfe\xff" + "卡片".encode("utf-16-be")
    assert feedback_attachments.extract_pdf_text(build_pdf(b"BT (" + utf16 + b") Tj ET")) == "卡片"
    cmap = (
        b"beginbfchar\n<01> <67B6>\n<02> <6784>\nendbfchar\n"
    )
    mapped = build_pdf(b"BT <0102> Tj ET") + b"6 0 obj\n<< /Length " + str(len(cmap)).encode() + b" >>\nstream\n" + cmap + b"\nendstream\nendobj\n"
    assert feedback_attachments.extract_pdf_text(mapped) == "架构"
    assert feedback_attachments.extract_pdf_text(build_pdf(b"BT ET")) == ""


def test_pdf_excerpt_starts_with_ascii85_compressed_chinese_revision(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    heading = "修订基线与复核结论".encode("utf-16-be").hex().encode()
    revision = build_pdf(
        b"BT /F1 12 Tf (Architecture) Tj /F2 12 Tf <" + heading
        + b"> Tj /F1 12 Tf (R04) Tj ET",
        flate=True,
        ascii85=True,
        fonts=b"/F2 6 0 R",
        extra=b"6 0 obj\n<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light "
        b"/Encoding /UniGB-UCS2-H /Name /F2 >>\nendobj\n",
    )
    appendix_text = b"BT (Appendix) Tj ET"
    appendix = (
        f"7 0 obj\n<< /Length {len(appendix_text)} >>\nstream\n".encode()
        + appendix_text + b"\nendstream\nendobj\n"
    )
    pdf = revision.replace(b"trailer\n", appendix + b"trailer\n")
    feedback_attachments.save_documents(18, feedback_attachments.normalize_documents([
        {"name": "架构.pdf", "content": encode(pdf)},
    ]))
    _, block = feedback_attachments.development_document_parts("feedback", 18)
    _, documents = feedback_attachments.split_development_documents(block)
    assert documents[0]["text"] == "Architecture\n修订基线与复核结论\nR04\nAppendix"


def test_feedback_accepts_pdf_and_html_and_serves_them_without_executing_html(client):
    headers = login(client)
    created = client.post("/api/v1/feedback", headers=headers, json={
        "category": "suggestion", "message": "请按附件里的架构和原型实现",
        "task_name": "需求表单附件", "version_enabled": False,
        "documents": [
            {"name": "../../架构设计.PDF", "content": encode(PDF)},
            {"name": "原型.html", "content": encode(HTML)},
        ],
    })
    assert created.status_code == 200
    row = next(item for item in client.get("/api/v1/feedback").json() if item["id"] == created.json()["id"])
    assert [item["name"] for item in row["documents"]] == ["架构设计.pdf", "原型.html"]
    assert [item["kind"] for item in row["documents"]] == ["pdf", "html"]
    pdf = client.get(row["documents"][0]["url"])
    html = client.get(row["documents"][1]["url"])
    assert pdf.status_code == 200 and pdf.content == PDF
    assert pdf.headers["content-type"].startswith("application/pdf")
    assert html.status_code == 200 and html.content == HTML
    assert html.headers["content-type"].startswith("text/plain")
    assert "text/html" not in html.headers["content-type"]
    assert html.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in html.headers["content-disposition"]
    client.post("/api/logout", headers=headers)
    assert client.get(row["documents"][1]["url"]).status_code == 401


def test_feedback_rejects_invalid_documents_without_saving(client):
    headers = login(client)
    before = client.get("/api/v1/feedback").json()
    samples = [
        {"name": "note.js", "content": encode(b"alert(1)")},
        {"name": "图.svg", "content": encode(b"<svg></svg>")},
        {"name": "原型.html", "content": encode(b"<script>alert(1)</script>")},
        {"name": "架构.pdf", "content": encode(b"<html></html>")},
        {"name": "架构.pdf", "content": encode(build_pdf(b"BT ET", extra=b"<< /Encrypt 9 0 R >>\n"))},
        {"name": "架构.pdf", "content": encode(b"%PDF-1.4\ntrailer\n")},
        {"name": "原型.html", "content": encode(b"\xff\xfe not utf-8")},
    ]
    for document in samples:
        response = client.post("/api/v1/feedback", headers=headers, json={
            "category": "suggestion", "message": "无效文档不应保存", "documents": [document],
        })
        assert response.status_code == 422, document["name"]
    too_many = [{"name": f"page{i}.html", "content": encode(HTML)} for i in range(4)]
    assert client.post("/api/v1/feedback", headers=headers, json={
        "category": "suggestion", "message": "文档太多", "documents": too_many,
    }).status_code == 422
    assert client.get("/api/v1/feedback").json() == before


def test_draft_submit_stores_documents_and_failed_save_rolls_back(client, monkeypatch, tmp_path):
    headers = login(client)
    draft = client.post("/api/v1/feedback/drafts", headers=headers, json={
        "category": "suggestion", "message": "草稿正文足够长", "task_name": "草稿附件", "version_enabled": False,
    })
    assert draft.status_code == 200
    submitted = client.post(f"/api/v1/feedback/drafts/{draft.json()['id']}/submit", headers=headers, json={
        "category": "suggestion", "message": "正式提交时带上原型", "task_name": "草稿附件", "version_enabled": False,
        "documents": [{"name": "原型.htm", "content": encode(HTML)}],
    })
    assert submitted.status_code == 200
    row = next(item for item in client.get("/api/v1/feedback").json() if item["id"] == draft.json()["id"])
    assert row["documents"][0]["name"] == "原型.htm"
    assert row["documents"][0]["kind"] == "html"

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(feedback_attachments, "save_documents", fail)
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, "PNG")
    response = client.post("/api/v1/feedback", headers=headers, json={
        "category": "bug", "message": "截图和文档一起失败",
        "screenshots": [encode(image.getvalue())],
        "documents": [{"name": "原型.html", "content": encode(HTML)}],
    })
    assert response.status_code == 503
    assert not list((tmp_path / "images").rglob("*.jpg"))
    assert all(item["message"] != "截图和文档一起失败" for item in client.get("/api/v1/feedback").json())


def test_agent_reads_documents_before_the_long_requirement(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    feedback_attachments.save_documents(16, feedback_attachments.normalize_documents([
        {"name": "架构.pdf", "content": encode(PDF)},
        {"name": "原型.html", "content": encode(HTML)},
    ]))
    message = "请按附件实现。\n" + ("补充说明。" * 900)
    entry = type("Entry", (), {"id": 16, "category": "suggestion", "message": message,
                               "task_name": "需求表单添加开发文档附件上传", "version": "0.8.9"})()
    body = sync_feedback.issue_body(entry, "base.layho.com")
    assert body.splitlines()[:3] == [
        "Source: base.layho.com admin feedback",
        "Internal feedback ID: 16",
        "Category: suggestion",
    ]
    assert body.index("Development documents:") < body.index("请按附件实现")
    assert "Use the card layout" in body and "原型卡片" in body
    assert len(body) > 4200
    event = event_from_issue("layho/web-app-init-base-env", {"id": "issues", "scope": "agent-ready"}, {
        "number": 162, "state": "open", "title": "[V0.8.9] 需求表单添加开发文档附件上传",
        "body": body, "labels": [{"name": "agent-ready"}],
    })
    documents = event["payload"]["documents"]
    assert event["payload"]["body"].index("Development documents:") < 4200
    assert "Use the card layout" not in event["payload"]["body"]
    assert "@@@" not in event["payload"]["body"]
    assert documents[0]["kind"] == "pdf" and documents[0]["text"] == "Use the card layout"
    assert documents[1]["kind"] == "html" and "原型卡片" in documents[1]["text"]
    prompt = task_prompt({"event": {"payload": event["payload"]}, "repair": None})
    assert prompt.index("Read every document before changing code.") < prompt.index("Use the card layout")
    assert prompt.index("Read every document before changing code.") < prompt.index("原型卡片")
    assert len(prompt.encode("utf-8")) <= 32768

    plain = "requirements only"
    untouched = event_from_issue("layho/web-app-init-base-env", {"id": "issues", "scope": "agent-ready"}, {
        "number": 7, "state": "open", "title": "new feature", "body": plain,
        "labels": [{"name": "agent-ready"}],
    })
    assert set(untouched["payload"]) == {"url", "title", "body"}
    assert untouched["payload"]["body"] == plain
    bare = task_prompt({"event": {"payload": untouched["payload"]}, "repair": None})
    assert "requirement.documents" not in bare


def test_document_listing_reports_real_handoff(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    small = b"<!DOCTYPE html><html><body><p>short prototype</p></body></html>"
    feedback_attachments.save_documents(21, feedback_attachments.normalize_documents([
        {"name": "short.html", "content": encode(small)},
    ]))
    assert feedback_attachments.document_listing("feedback", 21)[0]["handoff"] == "complete"
    huge = ("<!DOCTYPE html><html><body><div>" + ("card" * 20000) + "</div></body></html>").encode()
    feedback_attachments.save_documents(22, feedback_attachments.normalize_documents([
        {"name": "long.html", "content": encode(huge)},
    ]))
    assert feedback_attachments.document_listing("feedback", 22)[0]["handoff"] == "excerpt"
    feedback_attachments.save_documents(23, feedback_attachments.normalize_documents([
        {"name": "scan.pdf", "content": encode(build_pdf(b"q 0 0 0 rg Q"))},
    ]))
    assert feedback_attachments.document_listing("feedback", 23)[0]["handoff"] == "no_text"


def test_scanned_pdf_keeps_a_note_and_huge_text_stays_inside_the_prompt(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    scanned = build_pdf(b"q 0 0 0 rg Q")
    huge = ("<!DOCTYPE html><html><body><div>" + ("卡片" * 20000) + "</div></body></html>").encode()
    feedback_attachments.save_documents(4, feedback_attachments.normalize_documents([
        {"name": "扫描.pdf", "content": encode(scanned)},
        {"name": "原型.html", "content": encode(huge)},
    ]))
    message = "说明" * 3000
    body = sync_feedback.issue_body(type("Entry", (), {
        "id": 4, "category": "suggestion", "message": message, "task_name": "大文档", "version": "0.8.9",
    })(), "app.example.com")
    assert "没有可提取的文本层" in body
    event = event_from_issue("example/app", {"id": "issues", "scope": "agent-ready"}, {
        "number": 4, "state": "open", "title": "大文档", "body": body, "labels": [{"name": "agent-ready"}],
    })
    prompt = task_prompt({"event": {"payload": event["payload"]}, "repair": None})
    assert "没有可提取的文本层" in prompt
    assert "卡片" in prompt
    assert len(prompt.encode("utf-8")) <= 32768
    assert len(json.dumps(event["payload"], ensure_ascii=False).encode("utf-8")) <= 30_000


def test_poller_parses_documents_without_the_web_module(monkeypatch, tmp_path):
    """The installed agent has no app.feedback_attachments. Parsing must still work."""
    import sys
    from pathlib import Path

    from deploy.agent_service import github

    monkeypatch.setattr(feedback_attachments, "DOC_ROOT", tmp_path / "docs")
    feedback_attachments.save_documents(18, feedback_attachments.normalize_documents([
        {"name": "架构.pdf", "content": encode(PDF)},
        {"name": "原型.html", "content": encode(HTML)},
    ]))
    body = sync_feedback.issue_body(type("Entry", (), {
        "id": 18, "category": "suggestion", "message": "按架构书实现",
        "task_name": "55 页架构书", "version": "0.8.9",
    })(), "base.layho.com")
    web_visible, web_docs = feedback_attachments.split_development_documents(body)
    agent_visible, agent_docs = github.split_development_documents(body)
    assert agent_visible == web_visible
    assert agent_docs == web_docs
    assert agent_docs[0]["text"] == "Use the card layout"
    assert "原型卡片" in agent_docs[1]["text"]

    source = Path(github.__file__).read_text(encoding="utf-8")
    assert "feedback_attachments" not in source
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setitem(sys.modules, "app.feedback_attachments", None)
    event = event_from_issue("layho/web-app-init-base-env", {"id": "issues", "scope": "preview-demand", "kind": "gitea"}, {
        "number": 198, "state": "open", "title": "[V0.8.9] 55 页架构书和 HTML",
        "body": body, "labels": [{"name": "preview-demand"}], "pull_request": None,
    })
    assert event["payload"]["documents"] == agent_docs
    assert "@@@" not in event["payload"]["body"]
    plain = event_from_issue("layho/web-app-init-base-env", {"id": "issues", "scope": "preview-demand", "kind": "gitea"}, {
        "number": 7, "state": "open", "title": "no documents", "body": "requirements only",
        "labels": [{"name": "preview-demand"}], "pull_request": None,
    })
    assert "documents" not in plain["payload"]
