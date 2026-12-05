"""W04-A recovery index tests: schema, files and offline-safe recovery entry."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FILES = ("docs/PROJECT_CONTEXT.md", "docs/DEV_STATE.json",
         "docs/PROGRESS.md", "docs/AUTOMATION.md")


def test_context_files_exist_and_are_versioned():
    for name in FILES:
        path = REPO / name
        assert path.is_file(), name
        assert path.stat().st_size > 200, name


def test_dev_state_schema():
    data = json.loads((REPO / "docs/DEV_STATE.json").read_text(encoding="utf-8"))
    assert data["schema"] == 1
    assert data["version"] == "V0.8.0"
    assert data["current_task"]
    assert data["next_steps"]
    for key in ("main", "preview"):
        assert len(data["branches"][key]) == 40, key


def test_recovery_entry_offline_runs():
    completed = subprocess.run(
        [sys.executable, str(REPO / "scripts/recover_context.py"), "--offline"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO))
    assert completed.returncode == 0, completed.stderr
    assert "恢复清单" in completed.stdout
    assert "下一步" in completed.stdout
    assert "离线模式" in completed.stdout


def test_recovery_entry_reconciles_refs():
    completed = subprocess.run(
        [sys.executable, str(REPO / "scripts/recover_context.py")],
        capture_output=True, text=True, timeout=120, cwd=str(REPO))
    assert completed.returncode == 0, completed.stderr
    assert "真实引用" in completed.stdout
    assert ("一致" in completed.stdout) or ("漂移" in completed.stdout)
