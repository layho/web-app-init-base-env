import importlib.util
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/app-init"))


def load(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    spec = importlib.util.spec_from_file_location("upgrade_pr_gitea", ROOT / "deploy/app-init/upgrade_pr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gitea_scheduler_uses_the_configured_forge(monkeypatch):
    module = load(monkeypatch)
    assert module.forge_settings() == ("gitea", "http://127.0.0.1:3000/api/v1")
    assert module.SOURCE_URL == "http://127.0.0.1:3000/layho/web-app-init-base-env.git"
    assert module.app_git_url("layho/xz-ti-hunter") == "http://127.0.0.1:3000/layho/xz-ti-hunter.git"


def test_github_remains_the_default(monkeypatch):
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    spec = importlib.util.spec_from_file_location("upgrade_pr_github", ROOT / "deploy/app-init/upgrade_pr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.app_git_url("layho/xz-ti-hunter") == "git@github.com:layho/xz-ti-hunter.git"
