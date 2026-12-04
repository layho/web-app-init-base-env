"""PlatformAdapter tests: Soak A reproduction, classification and drift contracts."""
import os
import stat as stat_module
import subprocess
import sys

import pytest

from app.platform_adapter import (
    CommandFailure, process_identity, ps_snapshot, run, validate_ps_fields,
)


def test_soak_a_real_bsd_ps_reproduction():
    """The exact Soak A incident form fails on the real Darwin ps."""
    if sys.platform != "darwin":
        pytest.skip("BSD ps reproduction requires Darwin")
    result = subprocess.run(["/bin/ps", "axww", "-o", "user:32=,command="],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "user:32" in result.stderr


def test_gnu_width_ps_fields_are_rejected_before_execution():
    with pytest.raises(CommandFailure) as info:
        validate_ps_fields(["user:32=", "command"])
    assert info.value.classification == "parse"
    assert "user:32" in info.value.stderr
    with pytest.raises(CommandFailure):
        validate_ps_fields(["pid;"])
    with pytest.raises(CommandFailure):
        validate_ps_fields([])


def test_portable_ps_snapshot_lists_processes():
    rows = ps_snapshot(fields=("user", "command"))
    assert rows
    for row in rows[:5]:
        assert row["user"]
        assert row["command"]


def test_ps_snapshot_numeric_uid_for_current_process():
    rows = ps_snapshot(pid=os.getpid(), fields=("uid", "pid", "command"), all_processes=False)
    assert len(rows) == 1
    assert rows[0]["uid"] == os.getuid()
    assert rows[0]["pid"] == str(os.getpid())


def test_process_identity_returns_uid_and_started():
    uid, started = process_identity(os.getpid())
    assert uid == os.getuid()
    assert started


def test_invalid_pid_is_rejected():
    with pytest.raises(CommandFailure) as info:
        ps_snapshot(pid=-1, fields=("uid",), all_processes=False)
    assert info.value.classification == "parse"


def test_run_classifies_missing_executable(tmp_path):
    missing = tmp_path / "not-there"
    with pytest.raises(CommandFailure) as info:
        run([str(missing)], timeout=5)
    assert info.value.classification == "os_error"


def test_run_classifies_permission(tmp_path):
    script = tmp_path / "denied.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(stat_module.S_IRUSR | stat_module.S_IWUSR)  # no exec bit
    with pytest.raises(CommandFailure) as info:
        run([str(script)], timeout=5)
    assert info.value.classification == "permission"


def test_run_classifies_nonzero_and_bounds_stderr():
    with pytest.raises(CommandFailure) as info:
        run(["/usr/bin/false"], timeout=5)
    assert info.value.classification == "nonzero"
    assert info.value.returncode == 1
    with pytest.raises(CommandFailure) as info:
        run(["/bin/sh", "-c", "echo secret-never-return; echo more; exit 7"], timeout=5)
    assert info.value.classification == "nonzero"
    assert info.value.returncode == 7
    assert len(info.value.stderr) <= 400


def test_run_classifies_timeout():
    with pytest.raises(CommandFailure) as info:
        run(["/bin/sleep", "30"], timeout=0.3)
    assert info.value.classification == "timeout"


def test_ps_output_drift_is_classified(monkeypatch):
    class Fake:
        returncode = 0
        stdout = "root 1 launchd\nroot 90\n"
        stderr = ""
    monkeypatch.setattr("app.platform_adapter.run", lambda *a, **k: Fake())
    with pytest.raises(CommandFailure) as info:
        ps_snapshot(fields=("user", "pid", "command"))
    assert info.value.classification == "parse"
