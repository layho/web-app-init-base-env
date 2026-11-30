"""Regression checks for MacCI manual test lock handoff (offline)."""
import fcntl
import importlib.util
from pathlib import Path
import os
import subprocess
import sys
import pytest


SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "macci_worker_lock_test", SOURCE / "deploy/macci/runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def test_inherited_lock_keeps_exclusivity_until_child_closes(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    lock = tmp_path / "worker.lock"
    lock.touch(mode=0o600)
    with lock.open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        inherited = os.dup(owner.fileno())
        with runner.inherited_lock(inherited):
            with lock.open("a") as competing:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The web handler still owns the lock after worker's fd closes.
        with lock.open("a") as competing:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with lock.open("a") as competing:
        fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_rejects_non_worker_lock_fd(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    (tmp_path / "worker.lock").write_text("")
    other = tmp_path / "other.lock"
    other.write_text("")
    fd = os.open(other, os.O_RDWR)
    try:
        with pytest.raises(ValueError, match="Unsafe inherited"):
            with runner.inherited_lock(fd):
                pass
    finally:
        os.close(fd)


def test_rejects_invalid_file_descriptor(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="Invalid inherited"):
        with runner.inherited_lock(2):
            pass


def test_unlocked_inherited_fd_acquires_exclusive_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    lock = tmp_path / "worker.lock"
    lock.touch(mode=0o600)
    fd = os.open(lock, os.O_RDWR)
    try:
        with runner.inherited_lock(fd):
            with lock.open("a") as competing:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    with lock.open("a") as competing:
        fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_inherited_fd_rejects_competing_process_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    lock = tmp_path / "worker.lock"
    lock.touch(mode=0o600)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl,sys; f=open(sys.argv[1],'a'); "
         "fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); "
         "print('locked',flush=True); sys.stdin.readline()", str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        contender_fd = os.open(lock, os.O_RDWR)
        with pytest.raises(ValueError, match="lock is busy"):
            with runner.inherited_lock(contender_fd):
                pytest.fail("must not run without exclusive worker lock")
    finally:
        holder.stdin.write("stop\n")
        holder.stdin.flush()
        holder.wait(timeout=5)


def test_db19bff_legacy_web_cli_is_rejected_before_runner_side_effects(monkeypatch, tmp_path):
    import sys

    monkeypatch.setattr(runner, "ROOT", tmp_path / "not-created")
    monkeypatch.setattr(sys, "argv", ["runner.py", "--repo", "layho/web-app-init-base-env",
                                      "--pr", "227", "--force"])
    with pytest.raises(SystemExit) as stopped:
        runner.main()
    assert stopped.value.code == 2
    assert not runner.ROOT.exists()
