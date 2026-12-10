"""V0.8.2 notification centre: settings, matrix rules, channel instances, delivery audit."""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "agent_service"))
import notifications as n
import notify_channels as c


class Principal:
    def __init__(self, project, environment):
        self.project = project
        self.environment = environment


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_STATE_DIR", str(tmp_path / "state"))
    from deploy.agent_service import store as store_module
    database = sqlite3.connect(str(tmp_path / "db.sqlite3"))
    database.row_factory = sqlite3.Row
    database.execute("PRAGMA foreign_keys = ON")
    for statement in (store_module.SCHEMA + n.SCHEMA + c.SCHEMA).split(";"):
        if statement.strip():
            database.execute(statement)
    database.execute("INSERT INTO host (identity, controller) VALUES ('h', 'd')")
    database.execute("INSERT INTO projects (id, repository) VALUES ('web', 'r/w')")
    database.execute("INSERT INTO applications (project, environment) VALUES ('web', 'preview')")
    database.commit()
    n.ensure_schema(database)
    c.ensure_schema(database)
    return database, Principal("web", "preview")


def test_settings_severity_policy_and_urgent_break_quiet(db):
    database, web = db
    now = int(time.time())
    assert n.enabled(database, "web", "preview", "macci_failed", now=now) is True
    n.save_settings(database, "web", "preview", severity_urgent=False)
    assert n.enabled(database, "web", "preview", "macci_failed", now=now) is False
    n.save_settings(database, "web", "preview", severity_urgent=True, urgent_break_quiet=True)
    n.save_settings(database, "web", "preview", timezone="UTC")
    minutes, _weekday, _dt = n._minutes_in_zone(now, "UTC")
    n.set_subscription(database, web, "macci_failed", enabled=True,
                       quiet_start=(minutes - 30) % 1_440, quiet_end=(minutes + 30) % 1_440)
    assert n.enabled(database, "web", "preview", "macci_failed", now=now) is True


def test_global_rule_falls_back_when_app_rule_is_deleted(db):
    database, web = db
    n.set_global_subscription(database, "macci_failed", channels=["inapp"], enabled=True)
    rows = {item["event"]: item for item in n.list_subscriptions(database, web)}
    assert rows["macci_failed"]["source"] == "global"
    n.set_subscription(database, web, "macci_failed", enabled=True, channels=["smtp"])
    rows = {item["event"]: item for item in n.list_subscriptions(database, web)}
    assert rows["macci_failed"]["source"] == "app"
    assert rows["macci_failed"]["channels"] == ["smtp"]
    n.delete_subscription(database, web, "macci_failed")
    rows = {item["event"]: item for item in n.list_subscriptions(database, web)}
    assert rows["macci_failed"]["source"] == "global"


def test_channel_instances_and_delete_reference_guard(db):
    database, web = db
    first = c.register(database, web, "smtp", "邮箱一", {
        "host": "smtp.example.com", "port": 587, "username": "u@x.y",
        "from": "u@x.y", "recipients": ["ops@example.com"]}, create_new=True)["id"]
    c.register(database, web, "smtp", "邮箱二", {
        "host": "smtp2.example.com", "port": 587, "username": "u2@x.y",
        "from": "u2@x.y", "recipients": ["ops2@example.com"]}, create_new=True)
    rows = c.list_channels(database, web)
    assert rows[0]["channel"] == "inapp" and rows[0]["builtin"] is True
    assert len([row for row in rows if row["channel"] == "smtp"]) == 2
    n.set_subscription(database, web, "macci_failed", enabled=True, channels=["smtp"])
    n.record(database, "web", "preview", "macci_failed", "失败", "正文", "run:instances",
             now=int(time.time()))
    assert len(database.execute("SELECT 1 FROM notification_outbox").fetchall()) == 2
    references = c.channel_references(database, web, first)
    assert "macci_failed" in references["subscriptions"]
    with pytest.raises(c.ChannelError, match="referenced"):
        c.delete_channel(database, web, first)
    n.delete_subscription(database, web, "macci_failed")
    database.execute("UPDATE notification_outbox SET state='cancelled' WHERE channel_instance=?",
                     (first,))
    database.commit()
    c.delete_channel(database, web, first)


def test_subscription_matrix_drives_channel_and_recipient_selection(db):
    database, web = db
    c.register(database, web, "smtp", "邮箱", {
        "host": "smtp.example.com", "port": 587, "username": "u@x.y",
        "from": "u@x.y", "recipients": ["ops@example.com"]}, create_new=True)
    c.register(database, web, "wecom", "群", {"recipients": ["default"]}, create_new=True)
    n.set_subscription(database, web, "macci_failed", enabled=True,
                       channels=["wecom"], recipients=["boss@example.com"])
    sequence = n.record(database, "web", "preview", "macci_failed", "失败", "正文",
                        "run:matrix", now=int(time.time()))
    rows = database.execute(
        "SELECT channel, recipients FROM notification_outbox WHERE message=?",
        (sequence,)).fetchall()
    assert [row["channel"] for row in rows] == ["wecom"]
    assert json.loads(rows[0]["recipients"]) == ["boss@example.com"]


def test_message_archive_clear_and_delivery_detail(db):
    database, web = db
    sequence = n.record(database, "web", "preview", "macci_failed", "失败", "正文",
                        "run:detail", now=int(time.time()))
    assert sequence and n.today_stats(database, web)["today"] >= 1
    n.archive_messages(database, web, [sequence])
    assert n.list_messages(database, web)[0]["archived"] is True
    detail = n.message_detail(database, web, sequence)
    assert detail["link"]["kind"] == "task"
    n.clear_messages(database, web, [sequence])
    assert n.list_messages(database, web) == []
    assert database.execute("SELECT 1 FROM notification_messages WHERE sequence=?", (sequence,)).fetchone()
