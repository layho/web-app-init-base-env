import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import auth, host_service_console as console
from app.main import app


def test_fixed_service_inventory_ignores_environment_and_distinguishes_idle(monkeypatch):
    monkeypatch.setattr(console, "enabled", lambda: True)
    uid = os.getuid()
    raw = "state = not running\nruns = 7\nlast exit code = 0\nrun interval = 60 seconds\nenvironment = { SECRET = fake-private-value }"
    monkeypatch.setattr(console, "run_launchctl", lambda *args: SimpleNamespace(returncode=0, stdout=raw, stderr=""))
    monkeypatch.setattr(console, "log_paths", lambda service: [])
    row = console.inventory_row("publish")
    assert row["state"] == "loaded_idle"
    assert row["runs"] == 7
    assert row["last_exit_code"] == 0
    assert row["interval_seconds"] == 60
    assert row["action"] == "run"
    assert "fake-private-value" not in str(row)
    assert console.probe(("com.layho.macci-main-publish",))["target"] == f"gui/{uid}/com.layho.macci-main-publish"


def test_fixed_actions_no_shell_no_force_for_periodic_jobs(monkeypatch):
    monkeypatch.setattr(console, "enabled", lambda: True)
    target = f"gui/{os.getuid()}/com.layho.macci-main-publish"
    row = {"target": target, "state": "loaded_idle"}
    calls = []
    monkeypatch.setattr(console, "probe", lambda labels: row)
    monkeypatch.setattr(console, "run_launchctl", lambda *args: calls.append(args) or SimpleNamespace(returncode=0))
    console.trigger("publish", "run")
    assert calls == [("kickstart", target)]
    with pytest.raises(ValueError):
        console.trigger("publish", "restart")
    with pytest.raises(ValueError):
        console.trigger("database", "restart")
    with pytest.raises(ValueError):
        console.trigger("unlisted", "run")
    row["state"] = "running"
    with pytest.raises(ValueError):
        console.trigger("publish", "run")
    row.update(state="loaded_idle", target="system/com.layho.macci-main-publish")
    with pytest.raises(ValueError):
        console.trigger("publish", "run")
    assert len(calls) == 1


def test_updater_uses_existing_local_signal(monkeypatch):
    monkeypatch.setattr(console, "enabled", lambda: True)
    monkeypatch.setattr(console, "probe", lambda labels: {"target":"system/com.layho.basepreview.updater","state":"loaded_idle"})
    monkeypatch.setattr(console.operations, "updater_target", lambda: "local-signal")
    calls = []
    monkeypatch.setattr(console.operations, "request_update", calls.append)
    console.trigger("updater", "run")
    assert calls == ["local-signal"]


def test_bounded_log_extraction_and_symlink_rejection(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    log = root / "main-publish.log"
    log.write_text("TOKEN=never-return-this\n2026-12-01 12:25:00 Main publisher blocked: HTTPError\nHTTP Error 403: private request details\n")
    link = root / "main-publish.stderr.log"
    link.symlink_to(log)
    monkeypatch.setattr(console, "log_paths", lambda service: [log, link])
    result = console.logs("publish")
    assert len(result["sources"]) == 1
    assert result["sources"][0]["lines"] == ["2026-12-01 12:25:00 Main publisher blocked: HTTPError", "HTTP Error 403"]
    assert "never-return-this" not in str(result)
    assert "private request details" not in str(result)
    assert result["sources"][0]["omitted"] == 1


def test_local_api_requires_session_and_rejects_unknown_operations(monkeypatch):
    client = TestClient(app)
    url = "/api/hostops/v1/local-services"
    assert client.get(url).status_code == 401
    assert client.get(url+"/publish/logs").status_code == 401
    assert client.post(url+"/publish/action", json={"action":"run"}).status_code == 401
    monkeypatch.setattr(auth, "authorize_session", lambda *args: "admin")
    monkeypatch.setattr(console, "enabled", lambda: True)
    assert client.get(url+"/unknown/logs").status_code == 404
    assert client.post(url+"/unknown/action", json={"action":"run"}).status_code == 404
    assert client.post(url+"/publish/action", json={"action":"shell"}).status_code == 422
    assert client.post(url+"/publish/action", json={"action":"run","command":"anything"}).status_code == 422
    calls = []
    monkeypatch.setattr(console, "inventory_row", lambda service: {"action":"run", "action_reason":None})
    monkeypatch.setattr(console, "trigger", lambda service, action: calls.append((service,action)))
    response = client.post(url+"/publish/action", json={"action":"run"})
    assert response.status_code == 202
    assert response.json()["state"] == "requested"
    assert calls == [("publish","run")]
