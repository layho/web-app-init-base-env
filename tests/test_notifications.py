"""W11-A notification core tests: projection, dedupe, policy and isolation."""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "agent_service"))
import notifications as n


class Principal:
    def __init__(self, project, environment):
        self.project = project
        self.environment = environment


def make_db(tmp_path):
    import sqlite3
    from deploy.agent_service import store as store_module
    from deploy.agent_service import execution, macci, budget
    db = sqlite3.connect(str(tmp_path / "state.sqlite3"))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    for statement in (store_module.SCHEMA + macci.SCHEMA + execution.SCHEMA + budget.SCHEMA + n.SCHEMA).split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT INTO host (identity, controller) VALUES ('test-host', 'token-digest')")
    db.execute("INSERT INTO accounts (id, concurrency) VALUES ('acct-1', 2)")
    db.execute("INSERT INTO projects (id, repository) VALUES ('web', 'example/web')")
    db.execute("INSERT INTO projects (id, repository) VALUES ('other', 'example/other')")
    db.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    db.execute("INSERT INTO applications (project, environment) VALUES ('other', 'preview')")
    db.execute("INSERT INTO agents (id, vendor, account, enabled) VALUES ('agent-1', 'codex', 'acct-1', 1)")
    db.execute("INSERT INTO sources (project, id, kind, location, scope, environment)"
               " VALUES ('web', 'issues', 'github', 'example/web', 'ready', 'preview')")
    db.execute("INSERT INTO tasks (project, id) VALUES ('web', 't1')")
    db.execute("INSERT INTO tasks (project, id) VALUES ('other', 't1')")
    db.execute("INSERT INTO source_tasks (project, source, external_id, task) VALUES ('web', 'issues', '1', 't1')")
    db.execute("INSERT INTO events (project, environment, source, event_id, task, document)"
               " VALUES ('web', 'preview', 'issues', 'open', 't1', '{}')")
    db.commit()
    return db


def test_projection_records_real_events(tmp_path):
    db = make_db(tmp_path)
    n.set_subscription(db, Principal("web", "preview"), "task_claimed", enabled=True)
    db.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state)"
               " VALUES ('web', 'preview', 't1', 1, 'open', 'agent-1', 'leased')")
    db.commit()
    count = n.projection(db, "web", "preview", now=int(time.time()))
    assert count >= 1
    rows = n.list_messages(db, Principal("web", "preview"))
    assert any(row["event"] == "task_claimed" for row in rows)


def test_same_root_cause_merges_and_distinct_runs_do_not(tmp_path):
    db = make_db(tmp_path)
    now = int(time.time())
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:r1:same-signature", now=now)
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:r1:same-signature", now=now + 60)
    assert len(n.list_messages(db, Principal("web", "preview"))) == 1
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:r1:different-signature", now=now + 120)
    assert len(n.list_messages(db, Principal("web", "preview"))) == 2
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:r1:same-signature", now=now + 300)
    assert len(n.list_messages(db, Principal("web", "preview"))) == 2  # merged within window
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:r2:same-signature", now=now + 3000)
    assert len(n.list_messages(db, Principal("web", "preview"))) == 3  # outside the window


def test_projection_is_idempotent_across_restarts(tmp_path):
    db = make_db(tmp_path)
    db.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state)"
               " VALUES ('web', 'preview', 't1', 1, 'open', 'agent-1', 'completed')")
    db.commit()
    first = n.sync(db)
    second = n.sync(db)
    assert first >= 1
    assert second == 0
    assert len(n.list_messages(db, Principal("web", "preview"))) >= 1


def test_project_isolation(tmp_path):
    db = make_db(tmp_path)
    db.execute("INSERT INTO executions (project, environment, task, source_sequence, trigger, agent, state)"
               " VALUES ('other', 'preview', 't1', 1, 'open', 'agent-1', 'completed')")
    db.commit()
    n.sync(db)
    assert n.list_messages(db, Principal("web", "preview")) == []
    assert len(n.list_messages(db, Principal("other", "preview"))) >= 1


def test_subscription_policy_and_quiet_hours(tmp_path):
    db = make_db(tmp_path)
    now = int(time.time())
    # Default: optional nodes off until configured.
    assert n.enabled(db, "web", "preview", "task_claimed", now=now) is False
    assert n.enabled(db, "web", "preview", "macci_failed", now=now) is True
    import time as _time
    local = _time.localtime(now)
    minutes = local.tm_hour * 60 + local.tm_min
    n.set_subscription(db, Principal("web", "preview"), "macci_failed", enabled=True,
                       quiet_start=(minutes - 30) % 1_440, quiet_end=(minutes + 30) % 1_440)
    assert n.enabled(db, "web", "preview", "macci_failed", now=now) is False
    # A window that does not contain the current local minute stays enabled.
    n.set_subscription(db, Principal("web", "preview"), "macci_failed", enabled=True,
                       quiet_start=(minutes + 60) % 1_440, quiet_end=(minutes + 120) % 1_440)
    assert n.enabled(db, "web", "preview", "macci_failed", now=now) is True
    n.set_subscription(db, Principal("web", "preview"), "macci_failed", enabled=False)
    assert n.enabled(db, "web", "preview", "macci_failed", now=now) is False
    subs = n.list_subscriptions(db, Principal("web", "preview"))
    assert any(s["event"] == "macci_failed" and s["enabled"] is False for s in subs)


def test_mark_read_scoped_and_missing_refused(tmp_path):
    db = make_db(tmp_path)
    sequence = n.record(db, "web", "preview", "macci_failed", "t", "b", "run:mark", now=int(time.time()))
    n.mark_read(db, Principal("web", "preview"), sequence)
    assert n.list_messages(db, Principal("web", "preview"))[0]["read"] == 1
    with pytest.raises(ValueError):
        n.mark_read(db, Principal("other", "preview"), sequence)
    with pytest.raises(ValueError):
        n.mark_read(db, Principal("web", "preview"), 9999)


def test_quiet_windows_use_local_minutes_and_wrap_midnight():
    n = __import__("deploy.agent_service.notifications", fromlist=["x"])
    assert n.in_quiet_window(22 * 60, 7 * 60, 23 * 60) is True
    assert n.in_quiet_window(22 * 60, 7 * 60, 3 * 60) is True
    assert n.in_quiet_window(22 * 60, 7 * 60, 8 * 60) is False
    assert n.in_quiet_window(9 * 60, 18 * 60, 10 * 60) is True
    assert n.in_quiet_window(0, 0, 10 * 60) is False
    # 23:30–24:00 is stored as end=0. That minute must stay quiet.
    assert n.in_quiet_window(23 * 60 + 30, 0, 23 * 60 + 30) is True
    assert n.in_quiet_window(23 * 60 + 30, 0, 0) is False
    # 00:00–01:00 uses start=0 and must not be treated as unset.
    assert n.in_quiet_window(0, 60, 0) is True
    assert n.in_quiet_window(0, 60, 30) is True
    assert n.in_quiet_window(0, 60, 60) is False


def test_subscription_ending_at_midnight_is_quiet(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    monkeypatch.setattr(
        n.time, "localtime",
        lambda _stamp=None: time.struct_time((2026, 12, 9, 23, 30, 50, 1, 343, 0)))
    n.set_subscription(db, Principal("web", "preview"), "macci_failed", enabled=True,
                       quiet_start=23 * 60, quiet_end=0)
    assert n.enabled(db, "web", "preview", "macci_failed", now=1_700_000_000) is False


def test_quiet_now_returns_minutes_of_day():
    n = __import__("deploy.agent_service.notifications", fromlist=["x"])
    minutes = n.quiet_now()
    assert 0 <= minutes < 1_440


def test_events_bind_task_candidate_and_transition(tmp_path):
    import time as time_module
    now = int(time_module.time())
    db = make_db(tmp_path)
    n.record(db, "web", "preview", "macci_failed", "t", "b", "run:x1", now=now,
             task="t1", candidate=42, transition="failed")
    row = db.execute(
        "SELECT task, candidate, transition FROM notification_messages WHERE event='macci_failed'"
    ).fetchone()
    assert row["task"] == "t1" and row["candidate"] == 42 and row["transition"] == "failed"
    with pytest.raises(ValueError, match="candidate"):
        n.record(db, "web", "preview", "macci_failed", "t", "b", "run:x2", now=now,
                 candidate="not-an-int")


def test_projection_binds_transitions_without_duplicates(tmp_path):
    import time as time_module
    now = int(time_module.time())
    db = make_db(tmp_path)
    db.execute("INSERT INTO tasks (project, id) VALUES ('web', 't9')")
    db.execute("INSERT INTO events (project, environment, source, event_id, task, document)"
               " VALUES ('web', 'preview', 'issues', 'closed', 't9', '{}')")
    sequence = db.execute("SELECT sequence FROM events WHERE task='t9'").fetchone()["sequence"]
    db.execute("""INSERT INTO executions (project, environment, task, source_sequence, trigger,
                  agent, state) VALUES ('web', 'preview', 't9', ?, 'open', 'agent-1', 'completed')""",
               (sequence,))
    db.commit()
    first = n.projection(db, "web", "preview", now=now)
    second = n.projection(db, "web", "preview", now=now)
    assert first >= 1 and second == 0
    row = db.execute("""SELECT transition, body FROM notification_messages
                        WHERE event='task_completed'""").fetchone()
    assert row is not None and row["transition"] == "completed"
    assert "已完成交付" not in row["body"]
    assert "精确候选回执" in row["body"]


def test_projection_reads_delivery_state_from_the_projection_table(tmp_path):
    db = make_db(tmp_path)
    head = "ab" * 20
    base = "cd" * 20
    merge = "ef" * 20
    tree = "12" * 20
    db.execute(
        """INSERT INTO macci_candidates
           (project, environment, task, pr, head, base, merge, tree, current)
           VALUES ('web', 'preview', 't1', 214, ?, ?, ?, ?, 1)""",
        (head, base, merge, tree),
    )
    sequence = db.execute("SELECT sequence FROM macci_candidates").fetchone()["sequence"]
    db.execute("INSERT INTO macci_delivery_slots VALUES ('web', 'preview', 't1', ?)", (sequence,))
    db.execute("INSERT INTO delivery_projection VALUES ('web', 'preview', ?, 'preview')", (merge,))
    db.commit()
    n.set_subscription(db, Principal("web", "preview"), "preview_deployed", enabled=True)
    assert n.projection(db, "web", "preview", now=int(time.time())) >= 1
    row = db.execute(
        "SELECT event FROM notification_messages WHERE event='preview_deployed'"
    ).fetchone()
    assert row is not None


def test_daily_digest_respects_local_hour_and_is_idempotent(tmp_path):
    import time as time_module
    db = make_db(tmp_path)
    now = int(time_module.time())
    local = time_module.localtime(now)
    principal = Principal("web", "preview")
    n.set_subscription(db, principal, "macci_failed", enabled=True, digest=1,
                       digest_hour=local.tm_hour)
    n.record(db, "web", "preview", "macci_failed", "失败1", "b", "run:d1", now=now)
    first = n.digest_pass(db, now=now)
    assert first == 1
    rows = db.execute("SELECT event, dedupe_key FROM notification_messages WHERE event='daily_digest'").fetchall()
    assert len(rows) == 1 and "digest:" in rows[0]["dedupe_key"]
    assert n.digest_pass(db, now=now) == 0  # same local day: idempotent
    # Another hour: nothing is summarised.
    other_hour = (local.tm_hour + 5) % 24
    n.set_subscription(db, principal, "macci_failed", enabled=True, digest=1, digest_hour=other_hour)
    assert n.digest_pass(db, now=now) == 0


def test_list_messages_uses_generated_task_title_instead_of_hash(tmp_path):
    db = make_db(tmp_path)
    task = "7b7e05c866cf48738556682215238571"
    db.execute("INSERT INTO tasks (project, id) VALUES ('web', ?)", (task,))
    db.execute("""INSERT INTO events (project, environment, source, event_id, task, document)
                  VALUES ('web','preview','issues','hash-title',?,?)""",
               (task, json.dumps({"payload": {"title": "[V0.8.1] 全链路自动化开发测试第一版"}})))
    db.execute("""INSERT INTO notification_messages
                  (project, environment, event, severity, title, body, dedupe_key, created, task)
                  VALUES ('web','preview','task_completed','success',? ,? ,'task:t1',?,?)""",
               (f"任务 {task} 完成", f"任务 {task} 已完成交付", int(time.time()), task))
    db.commit()
    row = n.list_messages(db, Principal("web", "preview"))[0]
    assert "7b7e05" not in row["title"] and "7b7e05" not in row["body"]
    assert "[V0.8.1] 全链路自动化开发测试第一版" in row["title"]
    assert row["task_title"] == "[V0.8.1] 全链路自动化开发测试第一版"
