from datetime import datetime, timezone
import fcntl
import json
import os

import pytest

from deploy.hostops import preview_observer as observer


FAILED = "a" * 40
RESTORED = "b" * 40
OPERATION = "c" * 64
BEFORE = "d" * 32
AFTER = "e" * 32


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def rollback(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    root = tmp_path / "web-app-init-base-env-preview"
    root.mkdir(mode=0o700)
    state = tmp_path / "run"
    state.mkdir()
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(observer, "STATE", state)
    monkeypatch.setattr(observer, "CONFIG", etc)
    monkeypatch.setattr(observer, "protected_directory", lambda _: None)
    real_read = observer.read
    monkeypatch.setattr(observer, "read", lambda path, owner, *args, **kwargs:
                        real_read(path, os.getuid() if kwargs.get("protected") else owner, *args, **kwargs))
    scope = {"checkout": str(root), "host_id": "preview-isolated", "service_uid": os.getuid()}
    target = {"schema": 1, "repository": observer.REPO, "environment": "preview",
              "reader_uid": os.getuid() + 1, **scope}
    (etc / "macci-target.json").write_text(json.dumps(target))
    (etc / "host-id").write_text(target["host_id"])
    approval = {"repository": observer.REPO, "environment": "preview", "host_id": target["host_id"],
                "executor_uid": os.getuid(), "expires_at": 140,
                "candidate": {"merge": FAILED, "base": RESTORED}}
    (etc / "deployment.json").write_text(json.dumps(approval))
    (root / ".webapp-failed-sha").write_text(FAILED + "\n")
    (root / ".webapp-failed-sha").chmod(0o600)
    (root / "logs").mkdir(mode=0o700)
    (root / "logs/operations.tsv").write_text("\n".join(
        f"{stamp(at)}\t{event}\t{sha}" for at, event, sha in [
            (100, "update_started", RESTORED), (101, "update_candidate", FAILED),
            (112, "rollback_ok", RESTORED), (114, "update_restart_failed", FAILED)]
    ))
    (root / "logs/operations.tsv").chmod(0o600)
    monkeypatch.setattr(observer, "checkout_sha", lambda *_: FAILED)
    (etc / "deployment.json").chmod(0o400)
    observer.record_start(target, BEFORE, 104)
    monkeypatch.setattr(observer, "checkout_sha", lambda *_: RESTORED)
    observer.record_start(target, AFTER, 110)
    monkeypatch.setattr(observer, "service_identity", lambda _: (42, AFTER, "5000"))
    monkeypatch.setattr(observer, "healthy", lambda: True)
    monkeypatch.setattr(observer, "transaction", lambda *_: OPERATION)
    return root, target, approval


def test_observer_restart_and_web_restart_preserve_real_rollback(rollback, monkeypatch):
    _, target, _ = rollback
    first = observer.observe(target, 120)
    assert first["transaction"] == OPERATION
    assert first["running_sha"] == RESTORED
    assert first["held_sha"] == FAILED
    observer.record_start(target, "1" * 32, 122)
    monkeypatch.setattr(observer, "service_identity", lambda _: (43, "1" * 32, "6000"))
    assert observer.observe(target, 125) == {**first, "observed_at": 125}


@pytest.mark.parametrize("problem", ["unhealthy", "wrong-sha", "wrong-host", "normal",
                                    "no-witness", "expired-approval", "concurrent", "pid-changed",
                                    "old-attempt", "offline"])
def test_observer_rejects_unproven_current_state(rollback, monkeypatch, problem):
    root, target, approval = rollback
    if problem == "unhealthy":
        monkeypatch.setattr(observer, "healthy", lambda: False)
    elif problem == "wrong-sha":
        monkeypatch.setattr(observer, "checkout_sha", lambda *_: FAILED)
    elif problem == "wrong-host":
        target = {**target, "host_id": "other"}
    elif problem == "normal":
        (root / ".webapp-failed-sha").unlink()
    elif problem == "no-witness":
        path = observer.STATE / "launch.json"
        launch = json.loads(path.read_bytes())
        path.chmod(0o600)
        path.write_text(json.dumps({**launch, "previous": None}))
        path.chmod(0o400)
    elif problem == "expired-approval":
        path = observer.CONFIG / "deployment.json"
        path.chmod(0o600)
        path.write_text(json.dumps({**approval, "expires_at": 120}))
        path.chmod(0o400)
    elif problem == "concurrent":
        (root / ".webapp-deploy.lock").mkdir()
    elif problem == "pid-changed":
        changes = iter([(42, AFTER, "5000"), (42, AFTER, "6000")])
        monkeypatch.setattr(observer, "service_identity", lambda _: next(changes))
    elif problem == "old-attempt":
        log = root / "logs/operations.tsv"
        log.write_text(log.read_text().replace(stamp(114), stamp(103)))
    elif problem == "offline":
        (observer.STATE / "launch.json").unlink()
    with pytest.raises((OSError, ValueError)):
        observer.observe(target, 120)


def test_forged_symlink_and_wrong_owner_fail(tmp_path):
    data = tmp_path / "input"
    data.write_text("test")
    data.chmod(0o444)
    link = tmp_path / "link"
    link.symlink_to(data)
    with pytest.raises(OSError):
        observer.read(link, os.getuid(), 10, protected=True)
    with pytest.raises(PermissionError):
        observer.read(data, os.getuid() + 1, 10, protected=True)


def test_transaction_fence_refuses_concurrent_writer(tmp_path):
    tmp_path = tmp_path.resolve()
    ledger = tmp_path / ".basepreview-transactions"
    ledger.mkdir(mode=0o700)
    path = ledger / "deploy.lock"
    path.touch(mode=0o600)
    target = {"checkout": str(tmp_path / "web-app-init-base-env-preview"), "service_uid": os.getuid()}
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError), observer.transaction_fence(target):
            pytest.fail("concurrent transaction entered")
    with observer.transaction_fence(target):
        pass


def test_macos_launch_never_enters_preview_checkout_before_drop(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    target = {"service_uid": 487, "checkout": "/Users/_basepreview/web-app-init-base-env-preview"}
    account = SimpleNamespace(pw_name="_basepreview", pw_dir="/Users/_basepreview", pw_gid=20)
    calls = []
    monkeypatch.setattr(observer.pwd, "getpwuid", lambda uid: account)
    monkeypatch.setattr(observer, "macos_process", lambda _: (0, BEFORE))
    monkeypatch.setattr(observer, "record_start", lambda *_: calls.append(("record",)))
    monkeypatch.setattr(observer.os, "setgroups", lambda groups: calls.append(("groups", groups)))
    monkeypatch.setattr(observer.os, "setgid", lambda gid: calls.append(("gid", gid)))
    monkeypatch.setattr(observer.os, "setuid", lambda uid: calls.append(("uid", uid)))
    monkeypatch.setattr(observer.os, "getuid", lambda: 487)
    monkeypatch.setattr(observer.os, "geteuid", lambda: 487)
    monkeypatch.setattr(observer.os, "getgid", lambda: 20)
    monkeypatch.setattr(observer.os, "getegid", lambda: 20)
    monkeypatch.setattr(observer.os, "getgroups", lambda: [20])
    monkeypatch.setattr(observer.os, "chdir", lambda path: calls.append(("cwd", path)))
    monkeypatch.setattr(observer.os, "umask", lambda mode: None)
    monkeypatch.setattr(observer.os, "execve", lambda exe, argv, env: calls.append(("exec", exe, argv[-1], env["HOME"])))
    observer.launch_macos(target)
    assert calls == [
        ("record",), ("groups", []), ("gid", 20), ("uid", 487),
        ("cwd", Path(target["checkout"])), ("exec", "/bin/bash", "serve", account.pw_dir),
    ]
    calls.clear()
    monkeypatch.setattr(observer.os, "geteuid", lambda: 0)
    with pytest.raises(PermissionError, match="drop privileges"):
        observer.launch_macos(target)
    assert not any(step[0] in {"cwd", "exec"} for step in calls)


def test_ledger_child_reads_bounded_snapshot_with_system_sqlite(tmp_path, monkeypatch, capsys):
    import io
    import sqlite3
    from types import SimpleNamespace

    path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE deploy (operation, binding, expected, previous, state)")
        db.execute("INSERT INTO deploy VALUES (?, ?, ?, ?, ?)", (OPERATION, "[]", FAILED, RESTORED, "ROLLED_BACK"))
    monkeypatch.setattr(observer.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(path.read_bytes())))
    assert observer.ledger() == 0
    assert json.loads(capsys.readouterr().out) == [OPERATION, "[]", FAILED, RESTORED, "ROLLED_BACK"]


def test_checkout_ref_reader_rejects_linked_metadata_and_accepts_packed_refs(tmp_path):
    tmp_path = tmp_path.resolve()
    root = tmp_path / "preview"
    git = root / ".git"
    heads = git / "refs" / "heads"
    heads.mkdir(parents=True)
    for directory in (root, git, heads.parent, heads):
        directory.chmod(0o755)
    (git / "HEAD").write_text("ref: refs/heads/preview\n")
    (git / "packed-refs").write_text(f"{RESTORED} refs/heads/preview\n")
    for path in (git / "HEAD", git / "packed-refs"):
        path.chmod(0o644)
    assert observer.checkout_sha(root, os.getuid()) == RESTORED
    (heads / "preview").write_text(FAILED + "\n")
    (heads / "preview").chmod(0o644)
    assert observer.checkout_sha(root, os.getuid()) == FAILED
    (heads / "preview").unlink()
    linked = tmp_path / "other-heads"
    heads.rename(linked)
    heads.symlink_to(linked, target_is_directory=True)
    with pytest.raises(OSError):
        observer.checkout_sha(root, os.getuid())


@pytest.mark.parametrize("name", ["logs", ".basepreview-transactions"])
def test_observer_rejects_symlinked_intermediate_directory(tmp_path, name):
    parent = tmp_path.resolve()
    root = parent / "web-app-init-base-env-preview"
    root.mkdir(mode=0o700)
    real = parent / "other"
    real.mkdir(mode=0o700)
    uid = os.getuid()
    if name == "logs":
        (real / "operations.tsv").write_text("old\n")
        (root / name).symlink_to(real)
        with pytest.raises(OSError):
            observer.read_operations(root, uid)
    else:
        (real / "deploy.lock").touch(mode=0o600)
        (parent / name).symlink_to(real)
        target = {"checkout": str(root), "service_uid": uid}
        with pytest.raises(OSError), observer.transaction_fence(target):
            pytest.fail("symlinked ledger directory accepted")


def test_observer_rejects_intermediate_directory_replaced_during_read(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "web-app-init-base-env-preview"
    logs = root / "logs"
    logs.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    (logs / "operations.tsv").write_text("old\n")
    (logs / "operations.tsv").chmod(0o600)
    read = observer.read

    def swap(*args, **kwargs):
        logs.rename(root / "previous")
        logs.mkdir(mode=0o700)
        (logs / "operations.tsv").write_text("new\n")
        return read(*args, **kwargs)
    monkeypatch.setattr(observer, "read", swap)
    with pytest.raises(PermissionError, match="directory changed"):
        observer.read_operations(root, os.getuid())


def test_observer_rejects_transaction_lock_replaced_during_observation(tmp_path):
    parent = tmp_path.resolve()
    ledger = parent / ".basepreview-transactions"
    ledger.mkdir(mode=0o700)
    lock = ledger / "deploy.lock"
    lock.touch(mode=0o600)
    target = {"checkout": str(parent / "web-app-init-base-env-preview"), "service_uid": os.getuid()}
    with pytest.raises(PermissionError, match="lock changed"), observer.transaction_fence(target) as verify:
        lock.rename(ledger / "old.lock")
        lock.touch(mode=0o600)
        verify()


def test_observer_rejects_nonregular_input_without_waiting(tmp_path):
    pipe = tmp_path / "operations.tsv"
    os.mkfifo(pipe)
    with pytest.raises(PermissionError):
        observer.read(pipe, os.getuid(), 128)


def test_observer_loader_environment_is_defense_in_depth():
    from pathlib import Path

    units = Path(observer.__file__).parent / "preview-observer-systemd"
    required = {"LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "GLIBC_TUNABLES", "GCONV_PATH"}
    for file in ("10-observer.conf", "basepreview-observer.service"):
        line, = [entry for entry in (units / file).read_text().splitlines()
                 if entry.startswith("UnsetEnvironment=")]
        assert required <= set(line.split("=", 1)[1].split())
    assert all(observer.loader_environment_present({name: ""}) for name in required)
    assert observer.loader_environment_present({"LD_FUTURE_LOADER_VARIABLE": "1"})
    assert not observer.loader_environment_present({"INVOCATION_ID": AFTER})
