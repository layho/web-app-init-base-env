import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import agent_pool, auth, host_service_console as console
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


def test_delivery_services_show_the_current_label_before_the_legacy_name():
    assert console.SERVICES["preview"][1] == (
        "com.layho.delivery.preview-merge", "com.layho.macci-preview-merge")
    assert console.SERVICES["publish"][1] == (
        "com.layho.delivery.main-publish", "com.layho.macci-main-publish")
    assert console.SERVICES["receipts"][1] == (
        "com.layho.delivery.receipts", "com.layho.macci-receipt-delivery")
    shown = [label for row in console.SERVICES.values() for label in row[1]]
    assert "com.layho.macci" not in shown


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


def test_web_logs_expose_only_allowlisted_snapshot_worker_and_api_timing(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    logs = root / "logs"
    logs.mkdir()
    snapshot = {"generation":"a"*32,"synced_at":"2026-12-12T01:00:00+00:00",
        "running_sha":"b"*40,"sync_state":"degraded","stale":True,
        "tasks":[{"body":"private task body must not be exposed"}],
        "module_statuses":{"feedback_issue_states":{"state":"degraded","stale":True,
            "last_attempt_at":"2026-12-12T00:59:00+00:00","last_success_at":"2026-12-11T23:59:00+00:00",
            "last_failure_at":"2026-12-12T00:59:00+00:00","consecutive_failures":2,
            "next_retry_at":"2026-12-12T01:04:00+00:00","sanitized_error":"ForgeIssueStatusUnavailable"}}}
    (logs / "api-query-snapshot.json").write_text(__import__("json").dumps(snapshot))
    (logs / "task-sync-status.json").write_text(__import__("json").dumps({
        "state":"failed","phase":"feedback_states","updated_at":"2026-12-12T01:00:00+00:00",
        "reason":"Authorization: private-token","requests":4,"elapsed_seconds":12.5,
        "private_body":"must not be exposed"}))
    (logs / "api-performance.log").write_text(__import__("json").dumps({
        "request_id":"private-request-id","route":"/api/v1/development-tasks","status":200,
        "total_ms":32.5,"forge_requests":0,"forge_ms":0,"git_subprocesses":0,"git_ms":0,
        "file_ms":1.5,"aggregation_ms":2.0,"lock_wait_ms":0,"Authorization":"private-token"})+"\n")
    monkeypatch.setattr(console, "ROOT", root)
    monkeypatch.setattr(console, "log_paths", lambda service: [])

    sources = console.logs("web")["sources"]
    by_name = {source["name"]:source for source in sources}
    assert set(by_name) == {"api-query-snapshot (allowlisted module status)",
                            "task-sync-status (allowlisted worker state)",
                            "api-performance.log (sampled allowlist summary)"}
    rendered = "\n".join(line for source in sources for line in source["lines"])
    assert "feedback_issue_states" in rendered and '"consecutive_failures":2' in rendered
    assert '"p95_ms":32.5' in rendered and '"samples":1' in rendered
    assert "private task body" not in rendered and "private body" not in rendered
    assert "private-token" not in rendered and "private-request-id" not in rendered


def test_local_api_requires_session_and_rejects_unknown_operations(monkeypatch):
    client = TestClient(app)
    url = "/api/hostops/v1/local-services"
    assert client.get(url).status_code == 401
    assert client.get(url+"/publish/logs").status_code == 401
    assert client.post(url+"/publish/action", json={"action":"run"}).status_code == 401
    monkeypatch.setattr(auth, "authorize_session", lambda *args: "admin")
    monkeypatch.setattr(agent_pool, "scope_available", lambda scope: scope == "controller")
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


def test_receipt_failure_reason_exposes_existing_trusted_log_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(console, "enabled", lambda: True)
    log = tmp_path.resolve() / "receipt-delivery.log"
    log.write_text("Administrator-pinned Preview evidence target is unavailable; will retry\n")
    monkeypatch.setattr(console, "log_paths", lambda service: [log])
    monkeypatch.setattr(console, "probe", lambda labels: {
        "state":"last_exit_failed","target":f"gui/{os.getuid()}/"+labels[0],
        "label":labels[0],"last_exit_code":1})
    row = console.inventory_row("receipts")
    assert row["state"] == "last_exit_failed"
    assert row["name"] == "部署状态回执"
    assert "delivery-ci/exact-candidate" in row["duty"]
    assert "可信 Preview 证据目标不可用" in row["failure_reason"]
    assert row["action"] == "run"
    assert "不保证为本轮退出原因" in row["failure_reason"]


def test_missing_independent_preview_service_not_reported_as_healthy(monkeypatch):
    monkeypatch.setattr(console, "enabled", lambda: True)
    monkeypatch.setattr(console, "log_paths", lambda service: [])
    monkeypatch.setattr(console, "probe", lambda labels: {"state":"not_visible","label":labels[0],"target":None})
    row = console.inventory_row("preview")
    assert row["state"] == "not_visible"
    assert row["interval_seconds"] is None
    assert "测试通过后直接触发" in row["action_reason"]
    assert row["action"] is None


def test_retired_macci_worker_is_outside_the_default_inventory():
    assert "macci" not in console.SERVICES
    assert "publish" in console.SERVICES
    assert "部署" in console.SERVICES["receipts"][0]
    assert "delivery-ci/exact-candidate" in console.DUTY["receipts"]
    assert "macmini/deployment-v1" in console.DUTY["receipts"]
    assert "不跑测试" in console.DUTY["receipts"]


def test_foreign_console_domain_is_diagnostic_only(monkeypatch):
    uid = os.getuid()
    other = uid + 1000
    monkeypatch.setattr(console, "diagnostic_domains", lambda: [f"gui/{uid}", "system", f"user/{uid}", f"gui/{other}"])
    def probe(*args):
        if args[1] == f"gui/{other}/com.layho.macci-main-publish":
            return SimpleNamespace(returncode=0, stdout="state = running\npid = 42", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="could not find service")
    monkeypatch.setattr(console, "run_launchctl", probe)
    row = console.probe(("com.layho.macci-main-publish",))
    assert row["state"] == "running"
    assert console.action_for("publish", row)[0] is None
