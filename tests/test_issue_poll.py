"""Application poll description stays independent of the host service."""
from pathlib import Path
import re

from app.issue_poll import schedule


def test_application_poll_description_uses_the_existing_intervals(monkeypatch):
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    monkeypatch.delenv("APP_ISSUE_POLL_SECONDS", raising=False)
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    gitea = schedule("gitea", "2026-12-10T00:00:00Z")
    github = schedule("github", None)
    assert gitea["provider"] == "gitea" and gitea["interval_seconds"] == 10
    assert gitea["last_polled_at"] == "2026-12-10T00:00:00Z"
    assert "60" in gitea["next_trigger"] and "900" in gitea["next_trigger"]
    assert github["interval_seconds"] == 60 and github["last_polled_at"] is None
    assert schedule("other", None) is None
    monkeypatch.setenv("APP_GITEA_POLL_SECONDS", "1")
    assert schedule("gitea", None)["interval_seconds"] == 10
    monkeypatch.setenv("APP_GITEA_POLL_SECONDS", "15")
    assert schedule("gitea", None)["interval_seconds"] == 15


def test_issue_poll_status_uses_the_application_module(monkeypatch):
    from app import agent_pool, development_tasks

    text = Path(development_tasks.__file__).read_text(encoding="utf-8")
    assert "deploy.agent_service" not in text
    seen = {}

    def call(scope, endpoint, *_args, **_kwargs):
        seen["call"] = (scope, endpoint)
        return {"sources": [{"kind": "gitea", "enabled": 1, "since": "2026-12-01T00:00:00Z"}]}

    monkeypatch.setattr(agent_pool, "call", call)
    described = development_tasks.issue_poll_status()
    assert seen["call"] == ("application", "sources")
    assert described["provider"] == "gitea"
    assert described["interval_seconds"] == 10


def test_rendered_application_sources_do_not_import_the_host_service():
    root = Path(__file__).resolve().parents[1]
    init = root / "deploy/app-init/app_init.py"
    if not init.is_file():
        return
    text = init.read_text(encoding="utf-8")
    start = text.index("    paths = [")
    stop = text.index("    for package in", start)
    names = re.findall(r'"(app/[^"]+\.py)"', text[start:stop])
    packages = re.findall(r'"(app/control_[a-z0-9_]+)"', text[stop:stop + 600])
    files = [root / name for name in names if name.startswith("app/")]
    for package in packages:
        files.extend(path for path in (root / package).rglob("*.py") if path.is_file())
    pattern = re.compile(r"^\s*(?:from|import) deploy\.(?:agent_service|macci|hostops)\b", re.M)
    assert files
    for path in files:
        assert pattern.search(path.read_text(encoding="utf-8")) is None, path.relative_to(root).as_posix()
