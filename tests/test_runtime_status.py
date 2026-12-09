"""Daily runtime diagnosis is a staff-readable file, not an interactive sudo."""

import hashlib
import json
import os
import stat
from datetime import datetime, timezone

import pytest

from deploy.agent_service.github import publish_runtime_status, watch
from deploy.agent_service.project import Project, ProjectError


def _allow(path):
    os.chmod(path, 0o750)


def _document_issue():
    digest = hashlib.sha256(b"pdf-bytes").hexdigest()
    block = {
        "schema": 1,
        "files": [{
            "name": "架构.pdf",
            "kind": "pdf",
            "text": "SECRET-PAGE-TEXT",
            "id": "ab" * 16,
            "key": "12",
            "sha256": digest,
            "version": digest,
            "bytes": 9,
        }],
    }
    body = ("请实现\n@@@BASE-DEVELOPMENT-DOCUMENTS-V1\n"
            + json.dumps(block, ensure_ascii=True)
            + "\n@@@END-BASE-DEVELOPMENT-DOCUMENTS-V1")
    issue = {
        "number": 198, "state": "open", "title": "55 页架构书", "body": body,
        "labels": [{"name": "agent-ready"}],
    }
    return digest, issue


def test_pytest_does_not_publish_into_the_shared_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("APP_RUNTIME_STATUS_DIR", raising=False)
    called = []
    monkeypatch.setattr(
        "deploy.agent_service.github.runtime_status_directory",
        lambda: called.append("looked") or tmp_path,
    )
    assert publish_runtime_status("poll", {"state": "polled"}) is False
    assert called == []
    assert not (tmp_path / "poll.json").exists()


def test_unsafe_status_directories_are_refused(tmp_path, monkeypatch):
    missing = tmp_path / "missing"
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(missing))
    assert publish_runtime_status("poll", {"state": "polled"}) is False

    world = tmp_path / "world"
    world.mkdir()
    os.chmod(world, 0o777)
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(world))
    assert publish_runtime_status("poll", {"state": "polled"}) is False
    assert not (world / "poll.json").exists()

    real = tmp_path / "real"
    real.mkdir()
    _allow(real)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(link))
    assert publish_runtime_status("poll", {"state": "polled"}) is False
    assert not (real / "poll.json").exists()


def test_poll_records_file_identity_without_document_text(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    digest, issue = _document_issue()
    calls = []

    def fake_request(_socket, path, token=None, data=None, **_kwargs):
        calls.append(path)
        if path == "/v1/sources":
            return {"sources": [{
                "id": "issues", "kind": "github", "enabled": 1, "scope": "agent-ready",
                "location": "example/a", "since": None,
            }]}
        if path == "/v1/events":
            assert "SECRET-PAGE-TEXT" in json.dumps(data)
            return {"sequence": 1, "task": "abc"}
        if path == "/v1/sources/cursor":
            return {"source": "issues"}
        raise AssertionError(path)

    monkeypatch.setattr("deploy.agent_service.github.request", fake_request)
    from deploy.agent_service.github import poll

    now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    assert poll("sock", "token", fetch=lambda *_args: ([issue], False), clock=lambda: now) == {"issues": 1}
    text = (tmp_path / "poll.json").read_text(encoding="ascii")
    assert "SECRET-PAGE-TEXT" not in text
    assert "\\u8bf7" not in text
    status = json.loads(text)
    assert status["schema"] == 1 and status["state"] == "polled"
    assert status["cursors"] == {"issues": "2026-12-10T09:00:00Z"}
    document = status["issues"][0]["documents"][0]
    assert document["sha256"] == digest
    assert document["id"] == "ab" * 16
    assert document["bytes"] == 9
    assert "text" not in document
    assert stat.S_IMODE((tmp_path / "poll.json").stat().st_mode) == 0o640
    assert calls == ["/v1/sources", "/v1/events", "/v1/sources/cursor"]


def test_poll_failure_records_only_the_error_class(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    sleeps = []

    def poll_once(*_args, **_kwargs):
        raise RuntimeError("token super-secret")

    watch("sock", "token", poll_once=poll_once,
          sleep=lambda delay: sleeps.append(delay), stop=lambda: len(sleeps) >= 1)
    text = (tmp_path / "poll.json").read_text(encoding="ascii")
    assert "super-secret" not in text
    status = json.loads(text)
    assert status["state"] == "retrying" and status["error"] == "RuntimeError"


def test_failed_handoff_stays_unacked_and_readable(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    data = b"C" * 32
    digest = hashlib.sha256(data).hexdigest()
    item = {
        "id": "cd" * 16, "key": "ef" * 8, "sha256": digest, "version": digest,
        "bytes": len(data), "kind": "pdf", "name": "架构.pdf", "text": "SECRET-PAGE-TEXT",
    }
    source = tmp_path / "docs"
    folder = source / item["key"]
    folder.mkdir(parents=True)
    (folder / f"{item['id']}.pdf").write_bytes(b"D" * 32)
    checkout = tmp_path / "work" / ("d" * 32)
    calls = []

    class Bridge:
        def prepare(self, task):
            checkout.mkdir(parents=True, exist_ok=True)
            return checkout

        def call(self, endpoint, payload=None):
            calls.append(endpoint)
            if endpoint == "events":
                return {"events": [{
                    "sequence": 4, "task": "d" * 32, "external_id": "198",
                    "payload": {"documents": [item], "body": "SECRET-PAGE-TEXT"},
                }]}
            return {}

    monkeypatch.setenv("APP_FEEDBACK_DOCUMENT_ROOT", str(source))
    with pytest.raises(ProjectError, match="checksum"):
        Project.consume_sources(Bridge())
    assert calls == ["events"]
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "SECRET-PAGE-TEXT" not in text
    status = json.loads(text)
    handoff = status["handoff"][0]
    assert handoff["external_id"] == "198"
    assert handoff["handoff"] == "failed"
    assert handoff["reason"] == "checksum_mismatch"
    assert handoff["acked"] is False
    assert handoff["documents"][0]["sha256"] == digest
    assert stat.S_IMODE((tmp_path / "project.json").stat().st_mode) == 0o640

    (folder / f"{item['id']}.pdf").write_bytes(data)
    calls.clear()
    assert Project.consume_sources(Bridge()) == 1
    assert calls == ["events", "execution/request", "events/ack"]
    status = json.loads((tmp_path / "project.json").read_text(encoding="ascii"))
    assert status["handoff"][0]["handoff"] == "copied"
    assert status["handoff"][0]["checksum_match"] is True


def test_later_watch_state_keeps_the_handoff_result(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    assert publish_runtime_status("project", {
        "handoff": [{"external_id": "198", "handoff": "failed", "reason": "missing",
                     "text": "SECRET-PAGE-TEXT"}],
    })
    assert publish_runtime_status("project", {
        "watch": {"state": "blocked", "category": "project_blocked", "attempts": 2},
    })
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "SECRET-PAGE-TEXT" not in text
    status = json.loads(text)
    assert status["handoff"][0]["reason"] == "missing"
    assert status["watch"]["state"] == "blocked"
    assert status["watch"]["attempts"] == 2
