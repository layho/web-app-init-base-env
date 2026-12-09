"""Generated application layout exercised in a disposable directory only."""
import hashlib
from importlib import import_module
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def generated(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "deploy/app-init"))
    initializer = import_module("app_init")
    repo = "example/integration-c"
    label = "com.appinit." + hashlib.sha256(repo.encode()).hexdigest()[:12]
    root = tmp_path / "generated"
    root.mkdir()
    source = tmp_path / "foundation"
    if (ROOT / ".git").exists():
        subprocess.run(["/usr/bin/git", "clone", "-q", "--shared", ROOT, source], check=True, timeout=20)
    else:
        # MacCI runs the exact candidate from a Git archive. Give those same
        # tracked bytes a temporary repository for app-init's provenance check.
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", "node_modules", ".macci.Dockerfile", ".venv", ".env", "dist",
        ))
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Integration",
                     "-c", "user.email=integration@example.invalid", "commit", "-qm", "archive fixture")):
            subprocess.run(["/usr/bin/git", "-C", source, *args], check=True, timeout=20)
    initializer.copy_foundation(source, root, repo, "Fixture C", "fixture.example.invalid", 18123, label)
    return initializer, root, json.loads((root / ".app-init.json").read_text())


def test_generated_app_uses_its_own_sqlite_and_existing_module_remains_owned(generated, tmp_path):
    initializer, root, meta = generated
    module = root / "app_modules/registry.py"
    marker = module.read_bytes() + b"\n# application-owned module\n"
    module.write_bytes(marker)
    planner = import_module("upgrade_plan")
    subprocess.run(["/usr/bin/git", "-C", root, "init", "-q"], check=True, timeout=10)
    subprocess.run(["/usr/bin/git", "-C", root, "add", "app_modules/registry.py"], check=True, timeout=10)
    entry = subprocess.check_output(["/usr/bin/git", "-C", root, "ls-files", "-s", "app_modules/registry.py"],
                                    text=True, timeout=10)
    observed = {"app_modules/registry.py": entry.split()[0]}
    assert planner.module_seed_decisions({"app_modules/registry.py": b"# newer template\n"}, observed) == []
    assert module.read_bytes() == marker

    sqlite = tmp_path / "site.sqlite"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "DATABASE_URL": f"sqlite:///{sqlite}", "APP_PUBLIC_ORIGIN": f"https://{meta['domain']}",
           "PYTHONDONTWRITEBYTECODE": "1"}
    child = """
from app.db import Base, engine
from app.main import app
from app.pr_tracking import target
from fastapi.testclient import TestClient
Base.metadata.create_all(engine)
assert target() == ('example/integration-c', 'main')
with TestClient(app) as client:
    response = client.get('/api/health')
    assert response.status_code == 200 and response.json()['status'] == 'ok'
"""
    result = subprocess.run([sys.executable, "-B", "-c", child], cwd=root, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sqlite.is_file()
    with socket.socket() as occupied:
        port = initializer.find_port(28000)
        occupied.bind(("127.0.0.1", port))
        assert initializer.find_port(port) > port


def test_dual_environment_plan_accepts_unmodified_initializer_metadata(generated):
    _, root, metadata = generated
    dual = import_module("dual_environment")
    try:
        plan = dual.environment_plan(metadata)
    except RuntimeError as error:
        assert type(error) is dual.PlanError
        assert str(error) == "invalid application label"
        raise
    values = plan["environments"]
    assert values["preview"]["workspace"] != values["main"]["workspace"]
    assert values["preview"]["database"] != values["main"]["database"]
    assert values["preview"]["port"] != values["main"]["port"]
    initial = (root / ".app-init.json").read_bytes()
    dual.register_plan(root / ".app-init.json", plan)
    installed = (root / ".app-init.json").read_bytes()
    assert installed == initial
    dual.register_plan(root / ".app-init.json", plan)
    assert (root / ".app-init.json").read_bytes() == installed


def test_generated_app_retains_app_contract_tests_and_adapts_base_only_gates(generated):
    _, root, _ = generated
    auth_tests = (root / "tests/test_auth.py").read_text()
    release_tests = (root / "tests/test_release_acceptance.py").read_text()
    task_tests = (root / "tests/test_development_tasks.py").read_text()
    project_info = json.loads((root / "app/project_info.json").read_text(encoding="utf-8"))
    guide = project_info["operating_guide"]
    assert guide["scope"] == "application"
    assert {"start", "feedback", "foundation", "restore", "api-sync"} <= {
        section["id"] for section in guide["sections"]
    }
    assert all(section["steps"] for section in guide["sections"])
    assert "app_development_loop" not in project_info
    assert "def test_project_info_exposes_versioned_design_to_signed_in_users(" in auth_tests
    assert "test_application_rejects_foundation_release_acceptance" in release_tests
    assert "test_accept_endpoint_persists_exact_sha_before_refresh" not in release_tests
    assert "test_refresh_recovers_despite_fresh_snapshot" in task_tests
