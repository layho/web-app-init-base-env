"""Original development documents are copied beside the task and checked before a turn."""

import hashlib

import pytest

from deploy.agent_service.executor import execute_job, task_prompt
from deploy.agent_service.project import (
    Project, ProjectError, install_task_documents, task_document_directory, verify_task_documents,
)


def _ref(data, kind="pdf", ident=None):
    digest = hashlib.sha256(data).hexdigest()
    return {
        "id": ident or ("ab" * 16),
        "key": "cd" * 8,
        "sha256": digest,
        "version": digest,
        "bytes": len(data),
        "kind": kind,
        "name": "架构.pdf" if kind == "pdf" else "原型.html",
        "text": "excerpt",
    }


def _store(root, item, data):
    folder = root / item["key"]
    folder.mkdir(parents=True, exist_ok=True)
    ext = "pdf" if item["kind"] == "pdf" else "html"
    (folder / f"{item['id']}.{ext}").write_bytes(data)


def _target(checkout, item):
    ext = "pdf" if item["kind"] == "pdf" else "html"
    return task_document_directory(checkout) / f"{item['id']}.{ext}"


def test_checksum_failure_does_not_publish_the_file(tmp_path):
    source = tmp_path / "docs"
    checkout = tmp_path / "work" / ("a" * 32)
    checkout.mkdir(parents=True)
    good = b"A" * 32
    bad = b"B" * 32
    item = _ref(good)
    _store(source, item, bad)
    with pytest.raises(ProjectError, match="checksum"):
        install_task_documents(checkout, [item], source)
    assert not _target(checkout, item).exists()
    assert task_document_directory(checkout).parent == checkout.parent


def test_retry_keeps_the_same_version(tmp_path):
    source = tmp_path / "docs"
    checkout = tmp_path / "work" / ("b" * 32)
    checkout.mkdir(parents=True)
    data = "<!DOCTYPE html><p>prototype</p>".encode()
    item = _ref(data, kind="html", ident="12" * 16)
    _store(source, item, data)
    install_task_documents(checkout, [item], source)
    target = _target(checkout, item)
    inode = target.stat().st_ino
    install_task_documents(checkout, [item], source)
    assert target.stat().st_ino == inode
    assert target.read_bytes() == data
    verify_task_documents(checkout, [item])


def test_changed_bytes_block_the_retry(tmp_path):
    source = tmp_path / "docs"
    checkout = tmp_path / "work" / ("c" * 32)
    checkout.mkdir(parents=True)
    data = b"A" * 32
    item = _ref(data)
    _store(source, item, data)
    install_task_documents(checkout, [item], source)
    _target(checkout, item).write_bytes(b"B" * 32)
    with pytest.raises(ProjectError, match="version changed"):
        install_task_documents(checkout, [item], source)


def test_missing_root_and_bad_checksum_do_not_ack(tmp_path, monkeypatch):
    checkout = tmp_path / "work" / ("d" * 32)
    data = b"C" * 32
    item = _ref(data)
    events = [{"sequence": 4, "task": "d" * 32, "payload": {"documents": [item]}}]
    calls = []

    class Bridge:
        def prepare(self, task):
            checkout.mkdir(parents=True, exist_ok=True)
            return checkout

        def call(self, endpoint, payload=None):
            calls.append(endpoint)
            if endpoint == "events":
                return {"events": events}
            return {}

    monkeypatch.delenv("APP_FEEDBACK_DOCUMENT_ROOT", raising=False)
    with pytest.raises(ProjectError, match="not configured"):
        Project.consume_sources(Bridge())
    assert calls == ["events"]

    source = tmp_path / "docs"
    _store(source, item, b"D" * 32)
    monkeypatch.setenv("APP_FEEDBACK_DOCUMENT_ROOT", str(source))
    calls.clear()
    with pytest.raises(ProjectError, match="checksum"):
        Project.consume_sources(Bridge())
    assert "events/ack" not in calls
    assert "execution/request" not in calls

    _store(source, item, data)
    calls.clear()
    assert Project.consume_sources(Bridge()) == 1
    assert calls == ["events", "execution/request", "events/ack"]
    assert _target(checkout, item).read_bytes() == data
    assert not (checkout / _target(checkout, item).name).exists()


def test_prompt_points_at_the_original_and_keeps_the_excerpt(tmp_path):
    directory = tmp_path / ".documents-task"
    prompt = task_prompt(
        {"event": {"payload": {"documents": [{"name": "架构.pdf", "kind": "pdf", "text": "Use the card layout"}]}},
         "repair": None},
        documents_directory=directory,
    )
    assert "Read every document before changing code." in prompt
    assert str(directory) in prompt
    assert "only an excerpt" in prompt
    assert prompt.index("only an excerpt") < prompt.index("Use the card layout")


def test_undelivered_documents_defer_without_leaving_the_executor(tmp_path, monkeypatch):
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: tmp_path)
    calls = []

    def call(endpoint, payload):
        calls.append(endpoint)
        if endpoint == "defer":
            return {"state": "pending"}
        if endpoint == "heartbeat":
            return {"expires": 10**12}
        return {}

    job = {
        "id": 7, "generation": 1, "lease": "lease", "expires": 10**12, "vendor": "codex",
        "session": None, "model": None, "effort": None, "repair": None,
        "event": {"payload": {"documents": [_ref(b"%PDF-missing-file!!")]}},
    }
    result = execute_job(
        call, job, tmp_path, tmp_path, tmp_path, "codex", tmp_path, None, None, None, None)
    assert result["outcome"] == "deferred"
    assert "defer" in calls
    assert "finish" not in calls
