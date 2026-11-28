"""W07 adapter must validate caller and contained entries before execution."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def invoke(root, command, caller="adapter"):
    env = {**os.environ, "V060_JOINT_EXECUTE": "isolated",
           "V060_CONTROL_ROOT": str(root), "V060_JOINT_CALLER": caller}
    return subprocess.run([sys.executable, "-m", "app.control_joint.w07_adapter", command],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)


def test_rejected_record_caller_does_not_create_deploy_state(tmp_path):
    root = (tmp_path / "control").resolve()
    root.mkdir(mode=0o700)
    result = invoke(root, "record", "untrusted")
    assert result.returncode == 2, result.stderr
    assert "caller is not in the isolated allowlist" in result.stderr
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_preexisting_unsafe_journal_lock_is_rejected_before_driver(tmp_path, kind):
    root = (tmp_path / "control").resolve()
    root.mkdir(mode=0o700)
    child = root / "w07"
    child.mkdir(mode=0o700)
    outside = tmp_path / "outside.lock"
    outside.write_bytes(b"unchanged")
    outside.chmod(0o600)
    lock = child / "journal.lock"
    if kind == "symlink":
        lock.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, lock)
    else:
        os.mkfifo(lock, 0o600)
    result = invoke(root, "plan")
    assert result.returncode == 2, result.stderr
    assert "BLOCKED: isolated journal write was refused" in result.stderr
    assert outside.read_bytes() == b"unchanged"
    assert not (child / "deploy.log.jsonl").exists()


def test_nonprivate_deploy_directory_rejected_before_driver(tmp_path):
    root = (tmp_path / "control").resolve()
    root.mkdir(mode=0o700)
    child = root / "w07"
    child.mkdir(mode=0o700)
    child.chmod(0o755)
    result = invoke(root, "plan")
    assert result.returncode == 2, result.stderr
    assert "BLOCKED: isolated journal write was refused" in result.stderr
    assert list(child.iterdir()) == []


def test_directory_scan_error_is_not_ignored(tmp_path, monkeypatch):
    from app.control_joint import w07_adapter

    root = (tmp_path / "control").resolve()
    root.mkdir(mode=0o700)
    child = root / "w07"
    child.mkdir(mode=0o700)
    monkeypatch.setenv("V060_JOINT_EXECUTE", "isolated")
    monkeypatch.setenv("V060_CONTROL_ROOT", str(root))

    def denied_walk(path, *, followlinks, onerror):
        assert path == child and followlinks is False
        onerror(PermissionError("injected directory scan failure"))
        return iter(())

    monkeypatch.setattr(w07_adapter.os, "walk", denied_walk)
    assert w07_adapter.main(["plan"]) == 2
    assert list(child.iterdir()) == []
