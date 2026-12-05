"""W04-B session index tests: record, checkpoints, takeover summary, isolation."""
import sqlite3
import time
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "agent_service"))
import sessions as s
from deploy.agent_service import store as store_module
from deploy.agent_service import execution, macci, budget


class Principal:
    def __init__(self, agent="agent-1", project="web"):
        self.controller = False
        self.agent = agent
        self.macci = False
        self.project = project
        self.environment = "preview"
        self.enrolled = True
        self.host = "local"


@pytest.fixture
def db(tmp_path):
    database = sqlite3.connect(str(tmp_path / "state.sqlite3"))
    database.row_factory = sqlite3.Row
    for statement in (store_module.SCHEMA + macci.SCHEMA + execution.SCHEMA + budget.SCHEMA + s.SCHEMA).split(";"):
        if statement.strip():
            database.execute(statement)
    database.execute("INSERT INTO host (identity, controller) VALUES ('local', 'd')")
    database.execute("INSERT INTO accounts (id, concurrency) VALUES ('a', 2)")
    database.execute("INSERT INTO projects (id, repository) VALUES ('web', 'r/w')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    database.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'a', 1)")
    database.execute("INSERT INTO events (project, environment, source, event_id, task, document)"
                     " VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    database.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    database.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state)"
                     " VALUES ('web', 'preview', 't1', 1, 'open', 'agent-1', 'leased')")
    database.commit()
    return database


def test_upsert_checkpoint_finish_and_activity(db):
    database = db
    s.upsert_session(database, 1, "sess-abc", "agent-1", head="a" * 40)
    s.checkpoint(database, 1, "claimed", "任务已领取")
    s.checkpoint(database, 1, "turn_started", "第一轮完成，进入核对")
    s.finish_session(database, 1, "completed", "交付完成")
    rows = s.activity(database, Principal())
    assert len(rows) == 1
    row = rows[0]
    assert row["session"] == "sess-abc" and row["outcome"] == "completed"
    assert row["checkpoint"] == "turn_started"
    assert len(row["checkpoints"]) == 2
    assert row["head"] == "a" * 40


def test_takeover_summary_bounds_and_scopes(db):
    database = db
    s.upsert_session(database, 1, "sess-abc", "agent-1")
    for index in range(7):
        s.checkpoint(database, 1, "claimed", f"summary-{index}")
    summary = s.takeover_summary(database, Principal(), 1)
    assert summary["session"] == "sess-abc"
    assert len(summary["recent_checkpoints"]) == 5
    with pytest.raises(s.SessionsError):
        s.takeover_summary(database, Principal("agent-1", "other"), 1)


def test_checkpoint_stage_validation(db):
    database = db
    s.upsert_session(database, 1, "sess-abc", "agent-1")
    with pytest.raises(s.SessionsError, match="unknown"):
        s.checkpoint(database, 1, "sudo_everything", "x")


def test_remote_record_requires_valid_fence(db):
    database = db
    with pytest.raises(ValueError):
        s.record_remote(database, Principal(), 1, 0, "bad-lease", "sess")


def test_re_registration_resets_terminal_lifecycle_fields(db):
    database = db
    s.upsert_session(database, 1, "sess-a", "agent-1")
    s.finish_session(database, 1, "failed", "died")
    row = database.execute("SELECT ended, outcome FROM session_index WHERE execution=1").fetchone()
    assert row["ended"] is not None and row["outcome"] == "failed"
    s.upsert_session(database, 1, "sess-b", "agent-1")
    row = database.execute("SELECT ended, outcome, checkpoint, summary FROM session_index WHERE execution=1").fetchone()
    assert row["ended"] is None and row["outcome"] is None and row["checkpoint"] is None and row["summary"] is None
    assert database.execute("SELECT session FROM session_index WHERE execution=1").fetchone()["session"] == "sess-b"


def test_public_messages_are_bounded_redacted_and_cursored(db):
    database = db
    s.upsert_session(database, 1, "sess-m", "agent-1")
    first = s.message(database, 1, "agent", "reply", "已完成第一批修改 ghp_" + "a" * 30)
    assert first["cursor"] >= 1
    second = s.message(database, 1, "tool", "action", "npm run build")
    assert second["cursor"] > first["cursor"]
    page = s.messages(database, 1)
    assert [item["kind"] for item in page["messages"]] == ["reply", "action"]
    assert "ghp_" not in page["messages"][0]["summary"]
    assert "[redacted]" in page["messages"][0]["summary"]
    later = s.messages(database, 1, after=first["cursor"])
    assert len(later["messages"]) == 1 and later["messages"][0]["kind"] == "action"
    with pytest.raises(s.SessionsError):
        s.message(database, 1, "system", "unknown", "x")


def test_takeover_summary_includes_recent_public_messages(db):
    database = db
    s.upsert_session(database, 1, "sess-t", "agent-1")
    s.message(database, 1, "agent", "reply", "已完成修改，等待测试")
    summary = s.takeover_summary(database, Principal(), 1)
    assert summary["recent_messages"][-1]["kind"] == "reply"
    assert summary["cursor"] >= 1


def test_events_are_idempotent_with_associations(db):
    database = db
    s.upsert_session(database, 1, "sess-e", "agent-1")
    head = "a" * 40
    first = s.message(database, 1, "agent", "reply", "完成", event_id="ev-1", head=head, pull=42, receipt="macci-ok")
    duplicate = s.message(database, 1, "agent", "reply", "完成", event_id="ev-1", head=head, pull=42, receipt="macci-ok")
    assert first["cursor"] == duplicate["cursor"]
    rows = s.messages(database, 1)["messages"]
    assert len(rows) == 1
    assert rows[0]["head"] == head and rows[0]["pull"] == 42 and rows[0]["receipt"] == "macci-ok"
    with pytest.raises(s.SessionsError):
        s.message(database, 1, "agent", "reply", "x", head="not-a-sha")
    with pytest.raises(s.SessionsError):
        s.message(database, 1, "agent", "reply", "x", event_id="")


def test_event_purge_bounds_capacity(db):
    database = db
    s.upsert_session(database, 1, "sess-p", "agent-1")
    for index in range(5):
        s.message(database, 1, "agent", "reply", f"m{index}")
    s.purge_events(database, now=int(time.time()) + 10 * 24 * 3600,
                   retention=s.EVENT_RETENTION_SECONDS, per_execution=3)
    assert len(s.messages(database, 1, limit=100)["messages"]) == 3


def test_event_spool_roundtrip_and_bounds(tmp_path):
    payload = {"role": "agent", "kind": "reply", "summary": "buffered"}
    for index in range(5):
        s.spool_event(tmp_path, 7, payload, limit=3)
    events = s.take_spooled_events(tmp_path, 7)
    assert len(events) == 3 and events[0]["summary"] == "buffered"
    assert s.take_spooled_events(tmp_path, 7) == []


def test_checkpoint_records_workspace_sha_and_next_action(db):
    database = db
    s.upsert_session(database, 1, "sess-cp", "agent-1")
    head = "c" * 40
    s.checkpoint(database, 1, "turn_started", "第一轮完成",
                 head=head, workspace="/tmp/ws/t1", next_action="run macci",
                 external_wait="macci", side_effects="commit "+head, acceptance="exact receipt")
    row = database.execute(
        "SELECT workspace, next_action, external_wait, side_effects, acceptance, head"
        " FROM session_checkpoints").fetchone()
    assert row["workspace"] == "/tmp/ws/t1"
    assert row["next_action"] == "run macci"
    assert row["external_wait"] == "macci"
    assert row["head"] == head
    summary = s.takeover_summary(database, Principal(), 1)
    assert summary["recent_checkpoints"][-1]["next_action"] == "run macci"


def test_checkpoint_fields_are_bounded(db):
    database = db
    s.upsert_session(database, 1, "sess-cp2", "agent-1")
    s.checkpoint(database, 1, "claimed", "x" * 5000, next_action="y" * 5000)
    row = database.execute("SELECT next_action FROM session_checkpoints").fetchone()
    assert len(row["next_action"]) == s.MAX_SUMMARY


def test_takeover_verify_reports_lease_head_and_receipt(db):
    database = db
    s.upsert_session(database, 1, "sess-v", "agent-1", head="a" * 40)
    s.checkpoint(database, 1, "turn_started", "第一轮")
    now = int(time.time())
    database.execute("UPDATE executions SET state='leased', expires=?, generation=2 WHERE id=1",
                     (now + 600,))
    database.commit()
    result = s.takeover_verify(database, Principal(), 1, current_head="a" * 40)
    assert result["ready"] is False and "active lease" in result["reason"]
    assert result["lease"]["active"] is True
    assert result["session"] == "sess-v"
    # Stopped lease, same head: takeover may proceed.
    database.execute("UPDATE executions SET state='stopped', expires=NULL WHERE id=1")
    database.commit()
    result = s.takeover_verify(database, Principal(), 1, current_head="a" * 40)
    assert result["ready"] is True and result["reason"] == ""
    assert result["drift"] is False
    # Head drift blocks the takeover.
    result = s.takeover_verify(database, Principal(), 1, current_head="b" * 40)
    assert result["ready"] is False and "differs" in result["reason"] and result["drift"] is True
    with pytest.raises(s.SessionsError):
        s.takeover_verify(database, Principal(), 1, current_head="not-a-sha")


def test_prompt_and_reply_both_persist_as_public_events(db):
    database = db
    s.upsert_session(database, 1, "sess-pp", "agent-1")
    s.message(database, 1, "system", "prompt", "修复任务 t1：按验收修复失败用例", event_id="p-1")
    s.message(database, 1, "agent", "reply", "已修复并提交", event_id="r-1")
    page = s.messages(database, 1)
    kinds = [(item["role"], item["kind"]) for item in page["messages"]]
    assert kinds == [("system", "prompt"), ("agent", "reply")]


def test_events_carry_project_environment_and_task(db):
    database = db
    s.upsert_session(database, 1, "sess-sd", "agent-1")
    s.message(database, 1, "agent", "reply", "done", event_id="sd-1")
    row = s.messages(database, 1)["messages"][0]
    assert row["project"] == "web" and row["environment"] == "preview"
    assert row["task"] == "t1"
