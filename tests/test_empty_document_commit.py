"""A delivered document task is not complete until the task branch moves."""

import json
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from deploy.agent_service import execution, macci, sessions
from deploy.agent_service.executor import TurnError, check_and_commit, execute_job, session_spool, task_prompt
from deploy.agent_service.project import Project, ProjectError, commit_matches_clone_base
from deploy.agent_service.store import SCHEMA as STORE_SCHEMA
from deploy.agent_service.store import Principal


def _git(path, *args, check=True):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(path), *args],
        check=check, capture_output=True, text=True,
    ).stdout.strip()


def _seed(checkout, task):
    checkout.mkdir()
    _git(checkout, "init", "-b", "preview")
    _git(checkout, "config", "user.name", "Fixture")
    _git(checkout, "config", "user.email", "fixture@localhost")
    _git(checkout, "config", "commit.gpgsign", "false")
    (checkout / "a.txt").write_text("preview\n")
    _git(checkout, "add", "a.txt")
    _git(checkout, "commit", "-m", "preview tip")
    _git(checkout, "switch", "-c", "agent/" + task)
    _git(checkout, "update-ref", "refs/agent/baseline", "HEAD")
    return _git(checkout, "rev-parse", "HEAD")


def _database():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(STORE_SCHEMA + execution.SCHEMA + macci.SCHEMA + sessions.SCHEMA)
    return db


def _document(secret="SECRET-PAGE-TEXT"):
    return json.dumps({
        "payload": {
            "title": "architecture",
            "body": secret,
            "documents": [{"sha256": "ab" * 32, "text": secret}],
        }
    })


def _completed(db, document=None, *, delivered=0, with_check=True):
    db.execute("INSERT INTO projects VALUES ('base', 'layho/web-app-init-base-env')")
    db.execute("INSERT INTO applications VALUES ('base', 'preview', NULL, 1, 1, 0)")
    db.execute("INSERT INTO accounts VALUES ('acct', 1)")
    db.execute("INSERT INTO agents VALUES ('codex', 'codex', 'acct', NULL, NULL, 1, 0)")
    db.execute("INSERT INTO tasks VALUES ('base', 'task1')")
    db.execute(
        """INSERT INTO events (project, environment, source, event_id, task, document, acknowledged)
           VALUES ('base', 'preview', 'issues', 'e1', 'task1', ?, 1)""",
        (document if document is not None else _document(),),
    )
    sequence = db.execute("SELECT sequence FROM events").fetchone()["sequence"]
    db.execute(
        """INSERT INTO executions
           (project, environment, task, source_sequence, trigger, agent, state, session)
           VALUES ('base', 'preview', 'task1', ?, 'development', 'codex', 'completed',
                   '11111111-1111-4111-8111-111111111111')""",
        (sequence,),
    )
    job = db.execute("SELECT id FROM executions").fetchone()["id"]
    if with_check:
        db.execute(
            "INSERT INTO execution_checks (execution, head, delivered) VALUES (?, ?, ?)",
            (job, "cd" * 20, delivered),
        )
    execution.record(db, job, "claimed")
    execution.record(db, job, "completed")
    return job


def test_reflog_identifies_the_cloned_preview_commit(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    assert commit_matches_clone_base(checkout, "agent/task1", base) is True
    (checkout / "b.txt").write_text("work\n")
    _git(checkout, "add", "b.txt")
    _git(checkout, "commit", "-m", "Implement development task task1")
    head = _git(checkout, "rev-parse", "HEAD")
    assert head != base
    assert commit_matches_clone_base(checkout, "agent/task1", head) is False
    assert commit_matches_clone_base(checkout, "agent/task1", base) is False


def test_document_task_without_a_commit_is_not_checked(tmp_path):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    marker = tmp_path / "checks-ran"
    command = [sys.executable, "-c",
               f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"]
    with pytest.raises(TurnError, match="produced no commit") as caught:
        check_and_commit(checkout, "task1", command, tmp_path, Event())
    assert caught.value.category == "no_commit"
    assert not marker.exists()
    (checkout / "b.txt").write_text("work\n")
    head = check_and_commit(
        checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert head == _git(checkout, "rev-parse", "HEAD")
    assert "Implement development task task1" in _git(checkout, "log", "-1", "--format=%s")


def test_execute_job_defers_an_unchanged_document_task(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    monkeypatch.setattr("deploy.agent_service.executor.verify_task_documents", lambda *_args, **_kwargs: None)
    seen = []

    def call(endpoint, payload):
        reason = payload.get("reason") if isinstance(payload, dict) else None
        seen.append((endpoint, reason))
        if endpoint == "defer":
            return {"state": "pending"}
        if endpoint == "heartbeat":
            return {"expires": 10**12}
        return {}

    def run_turn(*_args, **_kwargs):
        return type("Turn", (), {"session": "11111111-1111-4111-8111-111111111111"})()

    job = {
        "id": 103, "generation": 1, "lease": "lease", "expires": 10**12, "vendor": "codex",
        "session": None, "model": None, "effort": None, "repair": None, "task": "task1",
        "event": {"payload": {"documents": [{"sha256": "ab" * 32}]}},
    }
    marker = tmp_path / "checks-ran"
    command = [sys.executable, "-c",
               f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"]
    result = execute_job(
        call, job, tmp_path, tmp_path, tmp_path, "codex", tmp_path, None, run_turn, command, None)
    assert result["outcome"] == "deferred"
    assert ("defer", "no_commit") in seen
    assert not any(endpoint == "checked" for endpoint, _reason in seen)
    assert not any(endpoint == "finish" for endpoint, _reason in seen)
    assert not marker.exists()


def test_reopen_returns_the_empty_document_execution_and_then_fails_closed():
    db = _database()
    job = _completed(db)
    principal = Principal("base", "preview")
    assert execution.reopen_uncommitted(db, principal, job) == {"state": "pending"}
    row = db.execute("SELECT state, reason, preferred_agent FROM executions WHERE id=?", (job,)).fetchone()
    assert row["state"] == "pending"
    assert row["reason"] == "no_commit"
    assert row["preferred_agent"] == "codex"
    assert db.execute("SELECT count FROM execution_retry_counts WHERE execution=?", (job,)).fetchone()["count"] == 1
    assert db.execute("SELECT 1 FROM execution_checks WHERE execution=?", (job,)).fetchone() is None
    assert execution.reopen_uncommitted(db, principal, job) == {"state": "unchanged"}
    for expected in ("pending", "failed"):
        db.execute("UPDATE executions SET state='completed' WHERE id=?", (job,))
        db.execute(
            "INSERT INTO execution_checks (execution, head, delivered) VALUES (?, ?, 0)",
            (job, "cd" * 20),
        )
        assert execution.reopen_uncommitted(db, principal, job)["state"] == expected
    assert db.execute("SELECT state, reason FROM executions WHERE id=?", (job,)).fetchone()["state"] == "failed"
    assert execution.reopen_uncommitted(db, principal, job) == {"state": "unchanged"}


def test_reopen_leaves_a_real_candidate_and_requeues_a_task_without_documents():
    db = _database()
    job = _completed(db)
    principal = Principal("base", "preview")
    db.execute(
        """INSERT INTO macci_candidates
           (project, environment, task, pr, head, base, merge, tree, current)
           VALUES ('base', 'preview', 'task1', 9, ?, ?, ?, ?, 1)""",
        ("b" * 40, "c" * 40, "d" * 40, "e" * 40),
    )
    assert execution.reopen_uncommitted(db, principal, job) == {"state": "unchanged"}
    assert db.execute("SELECT state FROM executions WHERE id=?", (job,)).fetchone()["state"] == "completed"

    bare = _database()
    other = _completed(bare, document=json.dumps({"payload": {"title": "note"}}))
    assert execution.reopen_uncommitted(bare, principal, other) == {"state": "pending"}
    activity = execution.activity(db, principal)
    encoded = json.dumps(activity)
    assert "SECRET-PAGE-TEXT" not in encoded
    assert activity["executions"][0]["documents"] is True
    assert [item["stage"] for item in activity["executions"][0]["timeline"]] == ["claimed", "completed"]


def test_delivered_check_refreshes_onto_a_new_preview_base():
    db = _database()
    job = _completed(db, delivered=1)
    principal = Principal("base", "preview")
    base = "ab" * 20
    created = execution.request_integration(db, principal, job, base)
    integration = created["execution"]
    assert integration != job
    row = db.execute("SELECT delivered FROM execution_checks WHERE execution=?", (job,)).fetchone()
    assert row["delivered"] == 1
    assert db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] == "cd" * 20
    trigger = db.execute("SELECT trigger, state FROM executions WHERE id=?", (integration,)).fetchone()
    assert trigger["trigger"] == "integration-" + base
    assert trigger["state"] == "pending"
    again = execution.request_integration(db, principal, job, base)
    assert again["execution"] == integration


def test_delivered_check_with_a_current_candidate_is_not_refreshed():
    db = _database()
    job = _completed(db, delivered=1)
    principal = Principal("base", "preview")
    db.execute(
        """INSERT INTO macci_candidates
           (project, environment, task, pr, head, base, merge, tree, current)
           VALUES ('base', 'preview', 'task1', 9, ?, ?, ?, ?, 1)""",
        ("b" * 40, "c" * 40, "d" * 40, "e" * 40),
    )
    with pytest.raises(execution.ServiceError, match="already been delivered"):
        execution.request_integration(db, principal, job, "ab" * 20)
    assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1


def test_delivered_refresh_ignores_a_finished_newer_check():
    db = _database()
    job = _completed(db, delivered=1)
    principal = Principal("base", "preview")
    sequence = db.execute("SELECT source_sequence FROM executions WHERE id=?", (job,)).fetchone()["source_sequence"]
    db.execute(
        """INSERT INTO executions (project, environment, task, source_sequence, trigger, state)
           VALUES ('base', 'preview', 'task1', ?, 'integration-old', 'completed')""",
        (sequence,),
    )
    newer = db.execute("SELECT id FROM executions WHERE trigger='integration-old'").fetchone()["id"]
    db.execute(
        "INSERT INTO execution_checks (execution, head, delivered) VALUES (?, ?, 1)",
        (newer, "ef" * 20),
    )
    created = execution.request_integration(db, principal, job, "ab" * 20)
    assert created["execution"] not in {job, newer}
    assert db.execute("SELECT state FROM executions WHERE id=?", (created["execution"],)).fetchone()["state"] == "pending"


def test_finished_integration_for_the_same_base_is_queued_again():
    db = _database()
    job = _completed(db, delivered=1)
    principal = Principal("base", "preview")
    base = "ab" * 20
    created = execution.request_integration(db, principal, job, base)
    db.execute("UPDATE executions SET state='completed' WHERE id=?", (created["execution"],))
    again = execution.request_integration(db, principal, job, base)
    assert again["execution"] == created["execution"]
    assert db.execute("SELECT state FROM executions WHERE id=?", (again["execution"],)).fetchone()["state"] == "pending"


def test_delivered_check_reuses_an_inflight_execution():
    db = _database()
    job = _completed(db, delivered=1)
    principal = Principal("base", "preview")
    sequence = db.execute("SELECT source_sequence FROM executions WHERE id=?", (job,)).fetchone()["source_sequence"]
    db.execute(
        """INSERT INTO executions (project, environment, task, source_sequence, trigger, state)
           VALUES ('base', 'preview', 'task1', ?, 'development-again', 'pending')""",
        (sequence,),
    )
    inflight = db.execute("SELECT id FROM executions WHERE state='pending'").fetchone()["id"]
    again = execution.request_integration(db, principal, job, "ab" * 20)
    assert again["execution"] == inflight
    assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


def test_publish_reopens_the_clone_and_keeps_a_real_commit(tmp_path):
    task = "task1"
    checkout = tmp_path / task
    base = _seed(checkout, task)
    project = Project.__new__(Project)
    project.root = tmp_path
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        return {"state": "pending"}

    project.call = call
    project.forge = None
    assert project.publish({
        "id": 103, "task": task, "checked_head": base, "documents": True,
    }) is None
    assert calls == [("execution/reopen-uncommitted", {"id": 103})]

    (checkout / "b.txt").write_text("work\n")
    _git(checkout, "add", "b.txt")
    _git(checkout, "commit", "-m", "Implement development task task1")
    head = _git(checkout, "rev-parse", "HEAD")
    calls.clear()

    class Forge:
        def find(self, branch):
            raise ProjectError("stop-after-find")

    project.forge = Forge()
    with pytest.raises(ProjectError, match="stop-after-find"):
        project.publish({"id": 103, "task": task, "checked_head": head, "documents": True})
    assert calls == []


def test_checked_publication_retries_when_git_proof_cannot_be_read(tmp_path, monkeypatch):
    from deploy.agent_service import project as bridge

    checkout = tmp_path / "task1"
    head = _seed(checkout, "task1")
    project = Project.__new__(Project)
    project.root = tmp_path
    project.call = lambda *_: pytest.fail("the checked execution must remain unchanged")
    original_git = bridge.git

    def unreadable(path, *args):
        if args[:2] == ("rev-parse", "--verify"):
            raise subprocess.CalledProcessError(128, "git")
        return original_git(path, *args)

    monkeypatch.setattr(bridge, "git", unreadable)
    with pytest.raises(ProjectError, match="retaining publication"):
        project.publish({"id": 147, "task": "task1", "checked_head": head})


def test_recovery_scan_reopens_only_the_unmoved_document_branch(tmp_path):
    task = "task1"
    checkout = tmp_path / task
    base = _seed(checkout, task)
    project = Project.__new__(Project)
    project.root = tmp_path
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 103, "state": "completed", "documents": True, "delivered": 0,
                "task": task, "checked_head": base,
            }]}
        return {"state": "pending"}

    project.call = call
    project._reopen_empty_documents()
    assert calls[0][0] == "execution/activity"
    assert calls[1] == ("execution/reopen-uncommitted", {"id": 103})

    (checkout / "b.txt").write_text("work\n")
    _git(checkout, "add", "b.txt")
    _git(checkout, "commit", "-m", "Implement development task task1")
    head = _git(checkout, "rev-parse", "HEAD")
    calls.clear()

    def moved(endpoint, data=None):
        calls.append((endpoint, data))
        return {"executions": [{
            "id": 103, "state": "completed", "documents": True, "delivered": 0,
            "task": task, "checked_head": head,
        }]}

    project.call = moved
    project._reopen_empty_documents()
    assert calls == [("execution/activity", None)]


def test_retry_prompt_keeps_the_document_requirement():
    prompt = task_prompt({
        "event": {"payload": {"documents": [{"name": "架构.pdf", "text": "Use the card layout"}]}},
        "repair": None,
        "recovered_from": "no_commit",
    })
    assert "Read every document before changing code." in prompt
    assert "Do not commit or update the Git index." in prompt
    assert "cloned Preview commit" in prompt
