"""Repair must run inside the installed agent artifact, and a finished turn is not delivery."""
import builtins
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.agent_service import execution
from deploy.agent_service.executor import local_test_note, task_prompt


HEAD = "ab" * 20
BASE = "cd" * 20
MERGE = "ef" * 20
TREE = "12" * 20


def make_db():
    from deploy.agent_service import budget, macci, sessions, store
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    for statement in (store.SCHEMA + macci.SCHEMA + execution.SCHEMA + sessions.SCHEMA + budget.SCHEMA).split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT INTO host (identity, controller) VALUES ('test-host', 'token-digest')")
    db.execute("INSERT INTO accounts (id, concurrency) VALUES ('acct-1', 2)")
    db.execute("INSERT INTO projects (id, repository) VALUES ('web', 'example/web')")
    db.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    db.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'acct-1', 1)")
    db.execute("INSERT INTO sources (project, id, kind, location, scope, environment)"
               " VALUES ('web', 'issues', 'gitea', 'example/web', 'preview-demand', 'preview')")
    db.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    db.execute("INSERT INTO events (project, environment, source, event_id, task, document)"
               " VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    sequence = db.execute("SELECT sequence FROM events").fetchone()["sequence"]
    db.execute(
        """INSERT INTO executions
           (project, environment, task, source_sequence, trigger, agent, state, session)
           VALUES ('web', 'preview', 't1', ?, 'development', 'agent-1', 'completed',
                   '01a263fd-9768-7ea1-b76c-beb2ab11ea06')""",
        (sequence,),
    )
    db.commit()
    return db


def receipt(run_id):
    return {
        "state": "failure", "phase": "pytest-failed", "project": "web", "environment": "preview",
        "task": "t1", "run_id": run_id, "pr": 214, "head": HEAD, "base": BASE,
        "merge": MERGE, "tree": TREE,
        "failures": [{"file": "tests/test_auth.py", "test": "Flag::test_pin"}],
    }


def test_request_repair_does_not_import_the_uninstalled_module(monkeypatch):
    source = Path(execution.__file__).read_text(encoding="utf-8")
    assert "app.stop_loss" not in source
    real = builtins.__import__

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "app.stop_loss" or name.startswith("app.stop_loss."):
            raise ImportError("stop_loss is not in the agent artifact")
        return real(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)
    db = make_db()
    execution.request_repair(db, receipt("445"), None)
    row = db.execute(
        "SELECT id, state, reason, preferred_agent FROM executions WHERE trigger='repair-445'"
    ).fetchone()
    assert row["state"] == "pending" and row["reason"] is None
    assert row["preferred_agent"] == "agent-1"
    stage = db.execute(
        "SELECT stage FROM execution_activity WHERE execution=?", (row["id"],)
    ).fetchone()
    assert stage["stage"] == "repair_queued"
    original = db.execute(
        "SELECT session FROM executions WHERE trigger='development'"
    ).fetchone()
    assert original["session"] == "01a263fd-9768-7ea1-b76c-beb2ab11ea06"


def test_same_root_cause_stops_after_two_repairs():
    db = make_db()
    execution.request_repair(db, receipt("1"), None)
    execution.request_repair(db, receipt("2"), None)
    execution.request_repair(db, receipt("3"), None)
    stopped = db.execute(
        "SELECT state, reason FROM executions WHERE trigger='stop-loss-3'"
    ).fetchone()
    assert stopped["state"] == "failed"
    assert stopped["reason"] == "stop_loss_same_root_cause"


def test_activity_names_a_finished_turn_and_a_queued_repair():
    db = make_db()
    execution.request_repair(db, receipt("445"), None)

    class Principal:
        project = "web"
        environment = "preview"

    rows = {row["id"]: row for row in execution.activity(db, Principal())["executions"]}
    finished = next(row for row in rows.values() if row["state"] == "completed")
    repair = next(row for row in rows.values() if row["recovery"] is True)
    assert finished["posture"] == "turn_finished"
    assert repair["posture"] == "recovering"
    assert repair["state"] == "pending"
    assert repair["recovery_count"] == 1
    assert finished["recovery_count"] == 1
    assert "trigger" not in repair


def test_prompt_says_missing_pytest_is_not_delivery(monkeypatch):
    note = local_test_note(importable=False)
    assert "cannot import pytest" in note
    assert "virtualenv" in note
    assert "not a finished delivery" in note
    assert "cannot import pytest" not in local_test_note(importable=True)
    monkeypatch.setattr("deploy.agent_service.executor.local_test_note", lambda: note)
    prompt = task_prompt({"event": {"payload": {"title": "ordinary"}}, "repair": None})
    assert "Do not commit or update the Git index." in prompt
    assert "exact-candidate" in prompt
    assert "cannot import pytest" in prompt


def test_posture_keeps_quota_and_commit_failures_distinct():
    assert execution.execution_posture("pending", "provider_quota", None) == "waiting_retry"
    assert execution.execution_posture("pending", "no_commit", None) == "waiting_commit"
    assert execution.execution_posture("pending", "executor_interrupted", None) == "recovering"
    assert execution.execution_posture("pending", None, "dependency_wait") == "blocked"
    assert execution.execution_posture("pending", None, None) == "waiting"
    assert execution.execution_posture("leased", None, None) == "developing"
    assert execution.execution_posture("completed", None, None) == "turn_finished"
    assert execution.execution_posture("failed", "stop_loss_same_root_cause", None) == "blocked"
    assert execution.execution_posture("stopped", "operator_paused", None) == "stopped"
    assert execution.execution_posture("completed", None, None) != "delivered"
