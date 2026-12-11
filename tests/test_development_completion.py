"""Completion is one contract for every development task.

A task is complete only with an effective tree change past the trusted baseline
plus a passing evidence command, or with a legal no-change record. Guard copies
and the no-change marker do not count, even when an older commit already
recorded them or they were staged ahead of the executor. An unconfirmed IPC
reply is not success, and an older lease cannot write onto a newer one.
"""

import json
import sqlite3
import subprocess
import sys
import time
from threading import Event

import pytest

from deploy.agent_service import execution, hosts
from deploy.agent_service.client import RequestError, ServiceUnavailable
from deploy.agent_service.codex import provider_path
from deploy.agent_service.executor import (
    NoChange,
    TurnError,
    acknowledge_execution,
    check_and_commit,
    execute_job,
    flush_terminal_acknowledgements,
    install_provider_git,
    integration_context,
    run_once,
    session_spool,
    task_prompt,
    terminal_ack_directory,
)
from deploy.agent_service.project import Project, development_is_unproven, guard_evidence_directory
from deploy.agent_service.store import SCHEMA as STORE_SCHEMA
from deploy.agent_service.store import Principal, ServiceError, digest
from deploy.agent_service import macci, sessions


TOKEN = "A" * 43
OTHER = "B" * 43
HEAD = "ab" * 20


def _git(path, *args, check=True):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(path), *args],
        check=check, capture_output=True, text=True,
    ).stdout.strip()


def _seed(checkout, task, *, baseline=True):
    checkout.mkdir()
    _git(checkout, "init", "-b", "preview")
    _git(checkout, "config", "user.name", "Fixture")
    _git(checkout, "config", "user.email", "fixture@localhost")
    _git(checkout, "config", "commit.gpgsign", "false")
    (checkout / "a.txt").write_text("preview\n")
    _git(checkout, "add", "a.txt")
    _git(checkout, "commit", "-m", "preview tip")
    _git(checkout, "switch", "-c", "agent/" + task)
    if baseline:
        _git(checkout, "update-ref", "refs/agent/baseline", "HEAD")
    return _git(checkout, "rev-parse", "HEAD")


def _database():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(STORE_SCHEMA + execution.SCHEMA + macci.SCHEMA + sessions.SCHEMA + hosts.SCHEMA)
    db.execute("INSERT INTO projects VALUES ('base', 'layho/web-app-init-base-env')")
    db.execute("INSERT INTO applications VALUES ('base', 'preview', NULL, 1, 1, 0)")
    db.execute("INSERT INTO accounts VALUES ('acct', 1)")
    db.execute("INSERT INTO agents VALUES ('codex', 'codex', 'acct', NULL, NULL, 1, 0)")
    db.execute("INSERT INTO tasks VALUES ('base', 'task1')")
    db.execute(
        """INSERT INTO events (project, environment, source, event_id, task, document, acknowledged)
           VALUES ('base', 'preview', 'issues', 'e1', 'task1', ?, 1)""",
        (json.dumps({"payload": {"title": "ordinary"}}),),
    )
    sequence = db.execute("SELECT sequence FROM events").fetchone()["sequence"]
    db.execute(
        """INSERT INTO executions
           (project, environment, task, source_sequence, trigger, agent, state)
           VALUES ('base', 'preview', 'task1', ?, 'development', 'codex', 'completed')""",
        (sequence,),
    )
    db.execute("INSERT INTO executor_grants VALUES ('codex', 'base', 'preview')")
    return db


def _job_id(db):
    return db.execute("SELECT id FROM executions").fetchone()["id"]


def _lease(db, job, token=TOKEN, *, generation=1, state="leased", reason=None):
    db.execute(
        """UPDATE executions SET state=?, generation=?, lease=?, expires=?, reason=? WHERE id=?""",
        (state, generation, digest(token), int(time.time()) + 3600, reason, job),
    )


def _principal():
    return Principal(agent="codex")


def _turn(checkout, writer):
    def run(*_args, **_kwargs):
        writer(checkout)
        return type("Turn", (), {"session": "11111111-1111-4111-8111-111111111111"})()

    return run


def _call(db, seen, *, fail=None):
    def call(endpoint, payload):
        seen.append((endpoint, payload.get("reason") if isinstance(payload, dict) else None))
        if fail is not None and endpoint == fail:
            raise ServiceUnavailable("lost")
        if endpoint == "heartbeat":
            return {"expires": 10**12}
        if endpoint == "defer":
            return execution.defer(
                db, _principal(), payload["id"], payload["generation"], payload["lease"], payload["reason"])
        if endpoint == "checked":
            return execution.checked(
                db, _principal(), payload["id"], payload["generation"], payload["lease"], payload["head"])
        if endpoint == "no-change":
            return execution.accept_no_change(
                db, _principal(), payload["id"], payload["generation"], payload["lease"], payload["reason"])
        if endpoint == "finish":
            return execution.finish(
                db, _principal(), payload["id"], payload["generation"], payload["lease"], payload["outcome"])
        return {}

    return call


def _run(tmp_path, checkout, call, run, command, job_id):
    job = {
        "id": job_id, "generation": 1, "lease": TOKEN, "expires": 10**12, "vendor": "codex",
        "session": None, "model": None, "effort": None, "repair": None, "task": "task1",
        "project": "base", "environment": "preview",
        "event": {"payload": {"title": "ordinary"}},
    }
    return execute_job(
        call, job, tmp_path, tmp_path, tmp_path, "codex", tmp_path, None, run, command, None)


def test_ordinary_task_without_a_commit_is_not_complete(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    seen = []
    marker = tmp_path / "checks-ran"
    command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"]
    result = _run(tmp_path, checkout, _call(db, seen), _turn(checkout, lambda _path: None), command, job)
    assert result["outcome"] == "deferred"
    assert ("defer", "no_commit") in seen
    assert not any(endpoint == "checked" for endpoint, _reason in seen)
    assert not marker.exists()
    assert db.execute("SELECT state FROM executions WHERE id=?", (job,)).fetchone()["state"] == "pending"


def test_real_commit_and_evidence_command_completes(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    seen = []

    def write(path):
        (path / "b.txt").write_text("work\n")

    command = [sys.executable, "-c", "raise SystemExit(0)"]
    result = _run(tmp_path, checkout, _call(db, seen), _turn(checkout, write), command, job)
    assert result["outcome"] == "completed"
    assert any(endpoint == "checked" for endpoint, _reason in seen)
    head = _git(checkout, "rev-parse", "HEAD")
    assert head != base
    assert db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] == head


def test_missing_evidence_command_does_not_complete(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    seen = []

    def write(path):
        (path / "b.txt").write_text("work\n")

    result = _run(tmp_path, checkout, _call(db, seen), _turn(checkout, write), None, job)
    assert result["outcome"] == "deferred"
    assert ("defer", "no_evidence") in seen
    assert not any(endpoint == "checked" for endpoint, _reason in seen)
    assert db.execute("SELECT 1 FROM execution_checks WHERE execution=?", (job,)).fetchone() is None


def test_missing_baseline_does_not_complete(tmp_path):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1", baseline=False)
    (checkout / "b.txt").write_text("work\n")
    marker = tmp_path / "checks-ran"
    command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"]
    with pytest.raises(TurnError, match="baseline is missing") as caught:
        check_and_commit(checkout, "task1", command, tmp_path, Event())
    assert caught.value.category == "no_evidence"
    assert not marker.exists()


def test_legal_no_change_completes_without_a_new_commit(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    seen = []

    def write(path):
        (path / "AGENT_NO_CHANGE.json").write_text(
            json.dumps({"outcome": "no_change", "reason": "requirement already implemented"}))

    command = [sys.executable, "-c", "raise SystemExit(0)"]
    result = _run(tmp_path, checkout, _call(db, seen), _turn(checkout, write), command, job)
    assert result["outcome"] == "completed"
    assert ("no-change", "requirement already implemented") in seen
    assert not any(endpoint == "checked" for endpoint, _reason in seen)
    assert _git(checkout, "rev-parse", "HEAD") == base
    assert db.execute("SELECT reason FROM executions WHERE id=?", (job,)).fetchone()["reason"] == "no_change"
    assert db.execute("SELECT 1 FROM execution_checks WHERE execution=?", (job,)).fetchone() is None
    assert execution.reopen_uncommitted(db, Principal("base", "preview"), job) == {"state": "unchanged"}


def test_no_change_marker_with_a_real_diff_is_committed_without_the_marker(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    (checkout / "b.txt").write_text("work\n")
    (checkout / "AGENT_NO_CHANGE.json").write_text(
        json.dumps({"outcome": "no_change", "reason": "requirement already implemented"}))
    head = check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert head != base
    names = _git(checkout, "show", "--name-only", "--format=", "HEAD").split()
    assert names == ["b.txt"]


def test_guard_evidence_in_the_worktree_is_not_the_commit(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    (checkout / "b.txt").write_text("work\n")
    evidence = checkout / ".verify"
    evidence.mkdir()
    (evidence / "evidence-abc.json").write_text("{}\n")
    # An older integration already tracked one copy. A later edit stays out.
    _git(checkout, "add", "--", ".verify/evidence-abc.json")
    _git(checkout, "commit", "-m", "tracked guard copy")
    (evidence / "evidence-abc.json").write_text('{"changed": true}\n')
    (evidence / "evidence-new.json").write_text("{}\n")
    head = check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert head != base
    names = _git(checkout, "show", "--name-only", "--format=", "HEAD").split()
    assert names == ["b.txt"]
    net = _git(checkout, "diff", "--name-only", base, "HEAD", "--", ".", ":!.verify", ":!AGENT_NO_CHANGE.json")
    assert net.split() == ["b.txt"]
    assert _git(checkout, "diff", "--cached", "--name-only", "--", ".verify") == ""
    assert development_is_unproven(checkout, "task1") is False
    assert (evidence / "evidence-new.json").is_file()


def test_guard_evidence_alone_is_not_a_development_result(tmp_path):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    evidence = checkout / ".verify"
    evidence.mkdir()
    (evidence / "evidence-abc.json").write_text("{}\n")
    with pytest.raises(TurnError, match="no commit") as caught:
        check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert caught.value.category == "no_commit"


def test_guard_evidence_does_not_block_a_legal_no_change(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    evidence = checkout / ".verify"
    evidence.mkdir()
    (evidence / "evidence-abc.json").write_text("{}\n")
    (checkout / "AGENT_NO_CHANGE.json").write_text(
        json.dumps({"outcome": "no_change", "reason": "requirement already implemented"}))
    with pytest.raises(NoChange):
        check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert _git(checkout, "rev-parse", "HEAD") == base


def _commit_guard_only(checkout):
    evidence = checkout / ".verify"
    evidence.mkdir()
    (evidence / "evidence-old.json").write_text("{}\n")
    _git(checkout, "add", "--", ".verify/evidence-old.json")
    _git(checkout, "commit", "-m", "tracked guard copy")
    return _git(checkout, "rev-parse", "HEAD")


def test_historical_guard_only_commit_is_not_a_development_result(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    evidence_head = _commit_guard_only(checkout)
    assert evidence_head != base
    with pytest.raises(TurnError, match="no commit") as caught:
        check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert caught.value.category == "no_commit"
    assert _git(checkout, "rev-parse", "HEAD") == evidence_head
    assert development_is_unproven(checkout, "task1") is True


def test_historical_guard_only_commit_can_record_a_legal_no_change(tmp_path):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    evidence_head = _commit_guard_only(checkout)
    (checkout / "AGENT_NO_CHANGE.json").write_text(
        json.dumps({"outcome": "no_change", "reason": "requirement already implemented"}))
    with pytest.raises(NoChange):
        check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert _git(checkout, "rev-parse", "HEAD") == evidence_head
    assert _git(checkout, "status", "--porcelain", "--", ":!.verify") == "?? AGENT_NO_CHANGE.json"


def test_prestaged_guard_evidence_does_not_enter_the_commit(tmp_path):
    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    evidence = checkout / ".verify"
    evidence.mkdir()
    (evidence / "evidence-staged.json").write_text("{}\n")
    _git(checkout, "add", "--", ".verify/evidence-staged.json")
    (checkout / "b.txt").write_text("work\n")
    (checkout / "AGENT_NO_CHANGE.json").write_text(
        json.dumps({"outcome": "no_change", "reason": "requirement already implemented"}))
    _git(checkout, "add", "--", "AGENT_NO_CHANGE.json")
    head = check_and_commit(checkout, "task1", [sys.executable, "-c", "raise SystemExit(0)"], tmp_path, Event())
    assert head != base
    names = _git(checkout, "show", "--name-only", "--format=", "HEAD").split()
    assert names == ["b.txt"]
    net = _git(checkout, "diff", "--name-only", base, "HEAD", "--", ".", ":!.verify", ":!AGENT_NO_CHANGE.json")
    assert net.split() == ["b.txt"]
    assert _git(checkout, "diff", "--cached", "--name-only") == ""
    assert (evidence / "evidence-staged.json").is_file()
    assert development_is_unproven(checkout, "task1") is False


def test_evidence_only_completion_is_reopened(tmp_path):
    project = Project.__new__(Project)
    project.root = tmp_path
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    evidence_head = _commit_guard_only(checkout)
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        return {"executions": [{
            "id": 7, "state": "completed", "documents": False, "delivered": 0,
            "task": "task1", "checked_head": evidence_head, "reason": None,
        }]}

    project.call = call
    project._reopen_empty_documents()
    assert ("execution/reopen-uncommitted", {"id": 7}) in calls


def test_guard_evidence_directory_is_outside_the_checkout(tmp_path):
    checkout = tmp_path / "task1"
    checkout.mkdir()
    target = guard_evidence_directory(checkout)
    assert target == tmp_path / ".verify" / "task1"
    assert checkout not in target.parents


def test_checked_replay_is_idempotent_and_an_old_generation_cannot_write(tmp_path):
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    principal = _principal()
    execution.checked(db, principal, job, 1, TOKEN, HEAD)
    assert execution.checked(db, principal, job, 1, TOKEN, HEAD) == {"head": HEAD}
    with pytest.raises(ServiceError) as changed:
        execution.checked(db, principal, job, 1, TOKEN, "cd" * 20)
    assert changed.value.status == 409
    assert db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] == HEAD
    _lease(db, job, OTHER, generation=2)
    with pytest.raises(ServiceError) as stale:
        execution.checked(db, principal, job, 1, TOKEN, "ef" * 20)
    assert stale.value.status == 409
    row = db.execute("SELECT generation, lease FROM executions WHERE id=?", (job,)).fetchone()
    assert row["generation"] == 2
    assert row["lease"] == digest(OTHER)
    assert db.execute("SELECT head FROM execution_checks WHERE execution=?", (job,)).fetchone()["head"] == HEAD


def test_defer_replay_does_not_consume_another_attempt_and_old_lease_cannot_write():
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    principal = _principal()
    assert execution.defer(db, principal, job, 1, TOKEN, "no_evidence") == {"state": "pending"}
    assert execution.defer(db, principal, job, 1, TOKEN, "no_evidence") == {"state": "pending"}
    assert db.execute("SELECT count FROM execution_retry_counts WHERE execution=?", (job,)).fetchone()["count"] == 1
    assert db.execute("SELECT lease FROM executions WHERE id=?", (job,)).fetchone()["lease"] == digest(TOKEN)
    _lease(db, job, OTHER, generation=2)
    with pytest.raises(ServiceError) as stale:
        execution.defer(db, principal, job, 1, TOKEN, "no_evidence")
    assert stale.value.status == 409
    row = db.execute("SELECT generation, state, lease FROM executions WHERE id=?", (job,)).fetchone()
    assert (row["generation"], row["state"], row["lease"]) == (2, "leased", digest(OTHER))


def test_lost_checked_reply_is_not_success_and_replays_once(tmp_path, monkeypatch):
    checkout = tmp_path / "task1"
    _seed(checkout, "task1")
    monkeypatch.setattr("deploy.agent_service.executor.executor_session_spool", lambda: session_spool(tmp_path))
    monkeypatch.setattr("deploy.agent_service.executor.task_checkout", lambda _root, _job: checkout)
    db = _database()
    job = _job_id(db)
    _lease(db, job)
    seen = []

    def write(path):
        (path / "b.txt").write_text("work\n")

    result = _run(
        tmp_path, checkout, _call(db, seen, fail="checked"), _turn(checkout, write),
        [sys.executable, "-c", "raise SystemExit(0)"], job)
    assert result["outcome"] == "unconfirmed"
    assert not any(endpoint == "sessions/finish" for endpoint, _reason in seen)
    assert db.execute("SELECT state FROM executions WHERE id=?", (job,)).fetchone()["state"] == "leased"
    directory = terminal_ack_directory(tmp_path)
    stored = list(directory.glob("terminal-*.json"))
    assert len(stored) == 1
    replayed = []

    def replay(endpoint, payload):
        replayed.append(endpoint)
        return _call(db, [])(endpoint, payload)

    assert flush_terminal_acknowledgements(replay, directory) is False
    assert replayed == ["checked"]
    assert list(directory.glob("terminal-*.json")) == []
    assert db.execute("SELECT state FROM executions WHERE id=?", (job,)).fetchone()["state"] == "completed"
    assert flush_terminal_acknowledgements(replay, directory) is False
    assert replayed == ["checked"]


def test_unconfirmed_ack_blocks_the_next_claim(tmp_path, monkeypatch):
    monkeypatch.setattr("deploy.agent_service.executor.flush_terminal_acknowledgements", lambda *_args: True)
    monkeypatch.setattr("deploy.agent_service.executor.terminal_ack_directory", lambda _root: tmp_path)

    def claim(*_args, **_kwargs):
        raise AssertionError("claimed while an acknowledgement was unconfirmed")

    monkeypatch.setattr("deploy.agent_service.executor.request", claim)
    result = run_once(
        tmp_path / "sock", TOKEN, workspace_root=tmp_path, binary=tmp_path, home=tmp_path,
        codex_home=tmp_path, vendor="codex")
    assert result == {"assignment": None, "reason": "terminal_ack_unconfirmed"}


def test_old_terminal_file_cannot_check_a_newer_lease(tmp_path):
    db = _database()
    job = _job_id(db)
    _lease(db, job, OTHER, generation=2)
    directory = terminal_ack_directory(tmp_path)
    payload = {"id": job, "generation": 1, "lease": TOKEN, "kind": "checked", "head": HEAD}
    (directory / f"terminal-{job}-1.json").write_text(json.dumps(payload))

    def call(endpoint, body):
        try:
            return execution.checked(db, _principal(), body["id"], body["generation"], body["lease"], body["head"])
        except ServiceError as error:
            raise RequestError(error.status, str(error)) from error

    assert flush_terminal_acknowledgements(call, directory) is False
    assert list(directory.glob("terminal-*.json")) == []
    row = db.execute("SELECT generation, state FROM executions WHERE id=?", (job,)).fetchone()
    assert (row["generation"], row["state"]) == (2, "leased")
    assert db.execute("SELECT 1 FROM execution_checks WHERE execution=?", (job,)).fetchone() is None


def test_integration_git_pins_the_project_owned_checkout(tmp_path, monkeypatch):
    """The executor integrates a checkout it does not own.

    Commit already pins safe.directory. The integration merge and the ancestry
    check must use the same pin, or Git rejects the worktree before the model
    starts and the bridge queues that failure again.
    """
    from deploy.agent_service.project import integration_ref

    checkout = tmp_path / "work"
    checkout.mkdir()

    def g(*args):
        subprocess.run(["/usr/bin/git", "-C", str(checkout), *args], check=True, capture_output=True, text=True)

    g("init", "-b", "agent/task")
    for key, value in (("user.name", "Fixture"), ("user.email", "fixture@localhost"), ("commit.gpgsign", "false")):
        g("config", key, value)
    (checkout / "note.txt").write_text("task\n")
    g("add", "note.txt")
    g("commit", "-m", "task")
    head = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    g("switch", "-c", "preview")
    (checkout / "other.txt").write_text("preview\n")
    g("add", "other.txt")
    g("commit", "-m", "preview")
    base = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    g("update-ref", integration_ref(base), base)
    g("switch", "agent/task")
    recorded = []
    real_run = subprocess.run

    def record(args, **kwargs):
        if isinstance(args, (list, tuple)) and args and str(args[0]).endswith("git"):
            recorded.append(list(args))
        return real_run(args, **kwargs)

    monkeypatch.setattr("deploy.agent_service.executor.subprocess.run", record)
    monkeypatch.setattr("deploy.agent_service.project.subprocess.run", record)
    observed = integration_context(
        checkout, {"base": base, "head": head}, [sys.executable, "-c", "pass"], tmp_path, None)
    pin = "safe.directory=" + str(checkout)
    assert observed["conflicts"] == []
    assert recorded
    assert all(pin in command for command in recorded)


def test_provider_git_wrapper_reads_history_and_refuses_metadata_writes(tmp_path):
    wrapper = install_provider_git(tmp_path)
    denied = subprocess.run([str(wrapper), "commit", "-m", "x"], capture_output=True, text=True)
    assert denied.returncode == 75
    assert "read-only" in denied.stderr
    indexed = subprocess.run([str(wrapper), "apply", "--index"], capture_output=True, text=True)
    assert indexed.returncode == 75
    status = subprocess.run([str(wrapper), "status", "--short"], cwd=tmp_path, capture_output=True, text=True)
    assert status.returncode != 75
    assert str(tmp_path / "bin") + ":" in provider_path(tmp_path)


def test_ordinary_prompt_forbids_index_writes_and_names_the_no_change_file():
    prompt = task_prompt({"event": {"payload": {"title": "ordinary"}}, "repair": None})
    assert "Do not commit or update the Git index." in prompt
    assert "AGENT_NO_CHANGE.json" in prompt
    assert "requirement.documents" not in prompt


def test_missing_checkout_reopens_and_a_real_commit_is_left_for_publish(tmp_path):
    project = Project.__new__(Project)
    project.root = tmp_path
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 7, "state": "completed", "documents": False, "delivered": 0,
                "task": "task1", "checked_head": None, "reason": None,
            }]}
        return {"state": "pending"}

    project.call = call
    project._reopen_empty_documents()
    assert ("execution/reopen-uncommitted", {"id": 7}) in calls

    checkout = tmp_path / "task1"
    base = _seed(checkout, "task1")
    (checkout / "b.txt").write_text("work\n")
    _git(checkout, "add", "b.txt")
    _git(checkout, "commit", "-m", "Implement development task task1")
    head = _git(checkout, "rev-parse", "HEAD")
    assert head != base
    assert development_is_unproven(checkout, "task1") is False
    calls.clear()

    def moved(endpoint, data=None):
        calls.append((endpoint, data))
        return {"executions": [{
            "id": 7, "state": "completed", "documents": False, "delivered": 0,
            "task": "task1", "checked_head": head, "reason": None,
        }]}

    project.call = moved
    project._reopen_empty_documents()
    assert calls == [("execution/activity", None)]


def test_acknowledge_keeps_a_lost_defer_for_retry(tmp_path):
    directory = session_spool(tmp_path)
    ack = terminal_ack_directory(tmp_path)

    def fail(endpoint, payload):
        raise ServiceUnavailable("down")

    outcome, confirmed = acknowledge_execution(
        fail, {"id": 7, "generation": 1, "lease": TOKEN}, directory, 7,
        deferral="no_commit", checked_head=None, outcome="failed", workspace="/work",
        terminal_directory=ack)
    assert confirmed is False
    assert outcome == "failed"
    assert list(ack.glob("terminal-7-1.json"))
    assert flush_terminal_acknowledgements(fail, ack) is True
