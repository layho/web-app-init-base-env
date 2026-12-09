"""IPC failures spool the session event and a later call replays it once."""

import os
from pathlib import Path
import subprocess
import sys

from deploy.agent_service.client import RequestError, ServiceUnavailable
from deploy.agent_service.executor import (
    TurnError, account_home, acknowledge_execution, execute_job, executor_session_spool,
    remember_session_event, replay_spooled_events, session_spool,
)
from deploy.agent_service.sessions import spool_event, take_spooled_events

ROOT = Path(__file__).resolve().parents[1]

FENCE = {"id": 7, "generation": 1, "lease": "lease"}
PROMPT = {"role": "system", "kind": "prompt", "summary": "implement the task"}


def test_ipc_failure_spools_one_event_and_replays_it_once(tmp_path):
    directory = session_spool(tmp_path)
    sent = []

    def fail(endpoint, payload):
        raise RequestError(503, "down")

    assert remember_session_event(fail, FENCE, directory, 7, "sessions/message", PROMPT) is False
    assert remember_session_event(fail, FENCE, directory, 7, "sessions/message", PROMPT) is False

    def succeed(endpoint, payload):
        sent.append((endpoint, payload))

    assert replay_spooled_events(succeed, FENCE, directory, 7) is True
    assert sent == [("sessions/message", {**FENCE, **PROMPT})]
    assert take_spooled_events(directory, 7) == []
    assert replay_spooled_events(succeed, FENCE, directory, 7) is True
    assert len(sent) == 1


def test_replay_keeps_the_unsent_tail(tmp_path):
    directory = session_spool(tmp_path)

    def fail_checkpoint(endpoint, payload):
        if endpoint == "sessions/checkpoint":
            raise ServiceUnavailable("later")

    assert remember_session_event(lambda *_: None, FENCE, directory, 7, "sessions/message", PROMPT) is True
    assert remember_session_event(
        fail_checkpoint, FENCE, directory, 7, "sessions/checkpoint", {"stage": "turn"}) is False
    kept = take_spooled_events(directory, 7)
    assert kept == [{"endpoint": "sessions/checkpoint", "payload": {"stage": "turn"}}]


def test_session_spool_rejects_a_symlink(tmp_path):
    link = tmp_path / "session-spool"
    link.symlink_to(tmp_path)
    try:
        session_spool(tmp_path)
    except TurnError as error:
        assert "symlink" in str(error)
    else:
        raise AssertionError("symlink spool was accepted")


def test_replay_uses_the_current_fence(tmp_path):
    directory = session_spool(tmp_path)
    spool_event(directory, 7, {
        "endpoint": "sessions/message",
        "payload": {**PROMPT, "id": 1, "lease": "old-lease"},
    })
    sent = []

    def succeed(endpoint, payload):
        sent.append(payload)

    assert replay_spooled_events(succeed, FENCE, directory, 7) is True
    assert sent == [{**FENCE, **PROMPT}]


def test_permanent_rejection_does_not_block_later_events(tmp_path):
    directory = session_spool(tmp_path)

    def down(endpoint, payload):
        raise RequestError(503, "down")

    assert remember_session_event(down, FENCE, directory, 7, "sessions/message", PROMPT) is False
    assert remember_session_event(
        down, FENCE, directory, 7, "sessions/checkpoint", {"stage": "turn_started"}) is False
    sent = []

    def selective(endpoint, payload):
        if endpoint == "sessions/message":
            raise RequestError(400, "bad")
        sent.append(endpoint)

    assert replay_spooled_events(selective, FENCE, directory, 7) is True
    assert sent == ["sessions/checkpoint"]
    assert take_spooled_events(directory, 7) == []


def test_lease_conflict_keeps_the_event(tmp_path):
    directory = session_spool(tmp_path)

    def down(endpoint, payload):
        raise RequestError(503, "down")

    assert remember_session_event(down, FENCE, directory, 7, "sessions/message", PROMPT) is False

    def conflict(endpoint, payload):
        raise RequestError(409, "superseded")

    assert replay_spooled_events(conflict, FENCE, directory, 7) is False
    assert take_spooled_events(directory, 7) == [
        {"endpoint": "sessions/message", "payload": PROMPT}]


def test_spool_follows_the_account_home(tmp_path, monkeypatch):
    account = tmp_path / "account"
    provider = tmp_path / "deepseek"
    account.mkdir()
    provider.mkdir()
    monkeypatch.setattr("deploy.agent_service.executor.account_home", lambda: account)
    assert executor_session_spool() == account / "session-spool"
    assert not (provider / "session-spool").exists()


def test_account_home_skips_an_unwritable_passwd_home(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    usable = tmp_path / "account"
    blocked.mkdir()
    usable.mkdir()
    os.chmod(blocked, 0o500)
    monkeypatch.setattr(
        "deploy.agent_service.executor.pwd.getpwuid",
        lambda _uid: type("Entry", (), {"pw_dir": str(blocked)})(),
    )
    monkeypatch.setenv("HOME", str(usable))
    try:
        assert account_home() == usable
    finally:
        os.chmod(blocked, 0o700)


def test_account_home_rejects_the_empty_service_home(tmp_path, monkeypatch):
    usable = tmp_path / "account"
    usable.mkdir()
    monkeypatch.setattr(
        "deploy.agent_service.executor.pwd.getpwuid",
        lambda _uid: type("Entry", (), {"pw_dir": "/var/empty"})(),
    )
    monkeypatch.setenv("HOME", str(usable))
    assert account_home() == usable


def test_missing_account_home_fails_the_job(monkeypatch):
    monkeypatch.setattr(
        "deploy.agent_service.executor.account_home",
        lambda: (_ for _ in ()).throw(TurnError("executor account home is not writable")),
    )
    calls = []

    def call(endpoint, payload):
        calls.append((endpoint, payload["outcome"]))
        return {}

    job = {"id": 7, "generation": 1, "lease": "lease"}
    result = execute_job(call, job, None, None, None, "codex", None, None, None, None, None)
    assert result == {"execution": 7, "outcome": "failed"}
    assert calls == [("finish", "failed"), ("sessions/finish", "failed")]


def test_killed_process_leaves_a_replayable_event(tmp_path):
    code = """
import os, sys
from deploy.agent_service.client import RequestError
from deploy.agent_service.executor import remember_session_event, session_spool
directory = session_spool(sys.argv[1])
def fail(endpoint, payload):
    raise RequestError(503, "down")
remember_session_event(
    fail, {"id": 7, "generation": 1, "lease": "lease"}, directory, 7,
    "sessions/message", {"role": "system", "kind": "prompt", "summary": "after kill"})
os._exit(86)
"""
    completed = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert completed.returncode == 86
    sent = []

    def succeed(endpoint, payload):
        sent.append(payload["summary"])

    assert replay_spooled_events(succeed, FENCE, session_spool(tmp_path), 7) is True
    assert sent == ["after kill"]


def test_quota_defer_ipc_failure_stays_in_process(tmp_path):
    directory = session_spool(tmp_path)

    def fail(endpoint, payload):
        raise RequestError(503, "down")

    outcome, confirmed = acknowledge_execution(
        fail, FENCE, directory, 7, deferral="provider_quota", checked_head=None,
        outcome="failed", workspace="/work")
    assert confirmed is False
    assert outcome == "failed"
    kept = take_spooled_events(directory, 7)
    assert kept[0]["endpoint"] == "sessions/checkpoint"
    assert kept[0]["payload"]["stage"] == "repair"
