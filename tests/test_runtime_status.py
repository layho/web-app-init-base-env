"""Daily runtime diagnosis is a staff-readable file, not an interactive sudo."""

import hashlib
import json
import os
import stat
from datetime import datetime, timezone

import pytest

from deploy.agent_service.github import publish_runtime_status, watch
from deploy.agent_service.project import Project, ProjectError, _handoff_code, publish_project_activity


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
    assert status["schema"] == 1
    repo = status["repositories"]["example/a"]
    assert repo["state"] == "polled"
    assert repo["cursors"] == {"issues": "2026-12-10T09:00:00Z"}
    document = repo["issues"][0]["documents"][0]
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
        repo = "example/app"
        identity = {"project": "base", "environment": "preview"}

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
    handoff = status["repositories"]["example/app"]["handoff"][0]
    assert handoff["external_id"] == "198"
    assert handoff["project"] == "base"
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
    copied = status["repositories"]["example/app"]["handoff"][0]
    assert copied["handoff"] == "copied"
    assert copied["checksum_match"] is True


def test_later_watch_state_keeps_the_handoff_result(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    assert publish_runtime_status("project", {
        "handoff": [{"external_id": "198", "handoff": "failed", "reason": "missing",
                     "text": "SECRET-PAGE-TEXT"}],
    }, repository="layho/web-app-init-base-env")
    assert publish_runtime_status("project", {
        "watch": {"state": "blocked", "category": "project_blocked", "attempts": 2},
    }, repository="layho/web-app-init-base-env")
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "SECRET-PAGE-TEXT" not in text
    status = json.loads(text)["repositories"]["layho/web-app-init-base-env"]
    assert status["handoff"][0]["reason"] == "missing"
    assert status["watch"]["state"] == "blocked"
    assert status["watch"]["attempts"] == 2


def test_handoff_codes_match_the_full_message_only():
    assert _handoff_code(ProjectError("development document root is unavailable")) == "root_unavailable"
    assert _handoff_code(ProjectError("development document root is not configured")) == "root_unavailable"
    assert _handoff_code(ProjectError("project git credential is not configured")) == "credential_unconfigured"
    assert _handoff_code(ProjectError("forge token is not configured")) == "forge_unconfigured"
    assert _handoff_code(ProjectError("forge rejected request: 401")) == "forge_rejected"
    assert _handoff_code(ProjectError("forge rejected request: 401 token super-secret")) == "blocked"
    assert _handoff_code(ProjectError("Quality Guard blocked Ready: token super-secret")) == "blocked"


def test_credential_failure_is_not_labeled_as_the_document_root(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)

    class Bridge:
        repo = "layho/web-app-init-base-env"
        identity = {"project": "base", "environment": "preview"}

        def prepare(self, _task):
            raise ProjectError("project git credential is not configured")

        def call(self, endpoint, payload=None):
            if endpoint == "events":
                return {"events": [{
                    "sequence": 32, "task": "e" * 32, "external_id": "198",
                    "payload": {"documents": [], "body": "SECRET-PAGE-TEXT"},
                }]}
            return {}

    with pytest.raises(ProjectError, match="credential"):
        Project.consume_sources(Bridge())
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "SECRET-PAGE-TEXT" not in text
    assert "super-secret" not in text
    handoff = json.loads(text)["repositories"]["layho/web-app-init-base-env"]["handoff"][0]
    assert handoff["reason"] == "credential_unconfigured"
    assert handoff["acked"] is False
    assert handoff["project"] == "base"


def test_unknown_project_error_stays_blocked_and_omits_the_message(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)

    class Bridge:
        repo = "layho/web-app-init-base-env"

        def prepare(self, _task):
            raise ProjectError("Quality Guard blocked Ready: token super-secret")

        def call(self, endpoint, payload=None):
            if endpoint == "events":
                return {"events": [{"sequence": 1, "task": "f" * 32, "external_id": "7", "payload": {}}]}
            return {}

    with pytest.raises(ProjectError):
        Project.consume_sources(Bridge())
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "super-secret" not in text
    handoff = json.loads(text)["repositories"]["layho/web-app-init-base-env"]["handoff"][0]
    assert handoff["reason"] == "blocked"
    assert handoff["acked"] is False


def test_a_second_repository_cannot_replace_the_foundation_handoff(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    assert publish_runtime_status("project", {
        "handoff": [{"external_id": "198", "handoff": "failed", "reason": "credential_unconfigured"}],
        "watch": {"state": "blocked"},
    }, repository="layho/web-app-init-base-env")
    assert publish_runtime_status("project", {
        "watch": {"state": "running"},
        "feedback": [{"external_id": "4", "state": "completed"}],
    }, repository="layho/xz-ti-hunter")
    status = json.loads((tmp_path / "project.json").read_text(encoding="ascii"))
    foundation = status["repositories"]["layho/web-app-init-base-env"]
    hunter = status["repositories"]["layho/xz-ti-hunter"]
    assert foundation["handoff"][0]["reason"] == "credential_unconfigured"
    assert foundation["watch"]["state"] == "blocked"
    assert hunter["watch"]["state"] == "running"
    assert hunter["feedback"][0]["external_id"] == "4"
    assert "handoff" not in hunter


def test_status_lock_symlink_is_not_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    (tmp_path / "poll.json").write_text('{"schema":1,"kind":"poll","state":"polled"}', encoding="ascii")
    os.chmod(tmp_path / "poll.json", 0o640)
    (tmp_path / ".status.lock").symlink_to(tmp_path / "poll.json")
    assert publish_runtime_status("poll", {"state": "retrying", "error": "RuntimeError"}) is False
    assert json.loads((tmp_path / "poll.json").read_text(encoding="ascii"))["state"] == "polled"


def test_poll_failure_is_recorded_on_that_repository_only(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)

    def fake_request(_socket, path, token=None, data=None, **_kwargs):
        if path == "/v1/sources":
            return {"sources": [
                {"id": "a", "kind": "gitea", "enabled": 1, "scope": "preview-demand",
                 "location": "example/a", "since": None},
                {"id": "b", "kind": "gitea", "enabled": 1, "scope": "preview-demand",
                 "location": "example/b", "since": None},
            ]}
        if path == "/v1/sources/cursor":
            return {"source": data["source"]}
        raise AssertionError(path)

    def fetch(location, *_args, **_kwargs):
        if location == "example/b":
            raise RuntimeError("token super-secret")
        return [], False

    monkeypatch.setattr("deploy.agent_service.github.request", fake_request)
    from deploy.agent_service.github import poll

    now = datetime(2026, 12, 10, 11, 30, tzinfo=timezone.utc)
    with pytest.raises(RuntimeError, match="super-secret") as caught:
        poll("sock", "token", fetch=fetch, clock=lambda: now)
    assert caught.value.runtime_repositories == ("example/b",)
    text = (tmp_path / "poll.json").read_text(encoding="ascii")
    assert "super-secret" not in text
    status = json.loads(text)
    assert status["repositories"]["example/a"]["state"] == "polled"
    assert "example/b" not in status["repositories"]

    slept = []

    def poll_once(*_args, **_kwargs):
        raise caught.value

    watch("sock", "token", poll_once=poll_once,
          sleep=lambda delay: slept.append(delay), stop=lambda: len(slept) >= 1)
    text = (tmp_path / "poll.json").read_text(encoding="ascii")
    assert "super-secret" not in text
    status = json.loads(text)
    assert status["repositories"]["example/a"]["state"] == "polled"
    assert status["repositories"]["example/b"] == {"state": "retrying", "error": "RuntimeError"}


def test_execution_status_keeps_the_checked_head_and_drops_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RUNTIME_STATUS_DIR", str(tmp_path))
    _allow(tmp_path)
    head = "ab" * 20

    class Bridge:
        repo = "layho/web-app-init-base-env"

        def call(self, endpoint, payload=None):
            if endpoint == "execution/feedback":
                return {"feedback": []}
            return {"executions": [{
                "id": 103,
                "task": "10a00d00b0fc4ae6bb0ffccb7592610e",
                "state": "completed",
                "reason": None,
                "title": "architecture",
                "checked_head": head,
                "delivered": 0,
                "documents": True,
                "timeline": [
                    {"stage": "claimed", "timestamp": 1},
                    {"stage": "local_checks_passed", "timestamp": 2},
                    {"stage": "Not A Stage", "timestamp": 3},
                ],
                "progress": "SECRET-PROGRESS",
                "progress_summary": "SECRET-PAGE-TEXT",
            }]}

    publish_project_activity(Bridge())
    text = (tmp_path / "project.json").read_text(encoding="ascii")
    assert "SECRET-PROGRESS" not in text
    assert "SECRET-PAGE-TEXT" not in text
    row = json.loads(text)["repositories"]["layho/web-app-init-base-env"]["executions"][0]
    assert row["checked_head"] == head
    assert row["delivered"] is False
    assert row["posture"] == "turn_finished"
    assert row["recovery"] is False
    assert row["documents"] is True
    assert row["timeline"] == ["claimed", "local_checks_passed"]
