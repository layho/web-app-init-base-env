"""W13 network center tests: classification, history, queue and read-only view."""
import json
import ssl
import threading
import time
import urllib.error
from pathlib import Path

import pytest

from app import network_center as nc


@pytest.fixture(autouse=True)
def _isolate_network_store(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "HISTORY", tmp_path / "history.json")
    monkeypatch.setattr(nc, "LATEST", tmp_path / "latest.json")
    monkeypatch.setattr(nc, "ALERTS", tmp_path / "alerts.json")
    monkeypatch.setattr(nc, "REPAIRS", tmp_path / "repairs.json")
    nc.reset_runtime()
    yield
    nc.reset_runtime()


def test_probe_classifies_http_and_unknown(monkeypatch):
    class FakeResponse:
        def getcode(self):
            return 403

        def read(self, size):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class FakeOpener:
        def open(self, request, timeout):
            return FakeResponse()

    monkeypatch.setattr(nc.urllib.request, "build_opener", lambda *a, **k: FakeOpener())
    result = nc._probe("https://example.invalid/", None)
    assert result["state"] == "ok" and result["code"] == 403
    assert result["classification"] == "auth"


def test_probe_classifies_timeout(monkeypatch):
    class TimeoutOpener:
        def open(self, request, timeout):
            raise urllib.error.URLError(TimeoutError("slow"))

    monkeypatch.setattr(nc.urllib.request, "build_opener", lambda *a, **k: TimeoutOpener())
    outcome = nc._probe("https://example.invalid/", None)
    assert outcome["state"] == "timeout" and outcome["classification"] == "timeout"


def test_probe_classifies_tls(monkeypatch):
    class TlsOpener:
        def open(self, request, timeout):
            raise urllib.error.URLError(ssl.SSLError("verify failed"))

    monkeypatch.setattr(nc.urllib.request, "build_opener", lambda *a, **k: TlsOpener())
    assert nc._probe("https://example.invalid/", None)["state"] == "tls"


def test_history_bounded_and_persisted(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "HISTORY", tmp_path / "network-center.json")
    for index in range(5):
        nc.record_probe({"observed_at": 1000 + index, "proxy": None,
                         "targets": {"github-api": {"state": "ok"}}})
    entries = nc.read_history()["entries"]
    assert [entry["at"] for entry in entries] == [1000, 1001, 1002, 1003, 1004]
    for index in range(nc.MAX_HISTORY + 10):
        nc.record_probe({"observed_at": 2000 + index, "proxy": None,
                         "targets": {"github-api": {"state": "ok"}}})
    entries = nc.read_history()["entries"]
    assert len(entries) <= nc.MAX_HISTORY
    assert entries[-1]["at"] == 2000 + nc.MAX_HISTORY + 9


def test_snapshot_returns_latest_and_history(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "HISTORY", tmp_path / "network-center.json")
    monkeypatch.setattr(nc, "LATEST", tmp_path / "latest.json")
    monkeypatch.setattr(nc, "probe_local", lambda: {})
    monkeypatch.setattr(nc, "probe_all", lambda *args, **kwargs: {"observed_at": 42, "proxy": None,
                                                  "targets": {"github-api": {"state": "ok"}}})
    snapshot = nc.snapshot()
    assert snapshot["latest"]["observed_at"] == 42
    assert snapshot["history"][-1]["summary"]["github-api"] == "ok"
    assert snapshot["latest"]["registry_generation"] == nc.registry_generation()


def test_probe_results_never_contain_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(nc, "probe_all", lambda *args, **kwargs: {"observed_at": 1, "proxy": "http://127.0.0.1:7897",
                                                  "targets": {"x": {"state": "ok", "detail": "Authorization: secret"}}})
    monkeypatch.setattr(nc, "probe_local", lambda: {})
    monkeypatch.setattr(nc, "HISTORY", tmp_path / "h.json")
    monkeypatch.setattr(nc, "LATEST", tmp_path / "l.json")
    snapshot = nc.snapshot()
    assert "secret" not in json.dumps(snapshot.get("history"))
    assert "secret" not in (tmp_path / "l.json").read_text(encoding="utf-8")
    assert "Authorization" not in (tmp_path / "l.json").read_text(encoding="utf-8")


def test_consumer_probe_classifies_real_tool_exit_codes(monkeypatch):
    class Result:
        returncode = 0
        stdout = ""
        stderr = ""
    seen = {}
    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Result()
    monkeypatch.setattr(nc.subprocess, "run", fake_run)
    outcome = nc.consumer_probe("git", ["ls-remote", "x", "HEAD"], None)
    assert seen["argv"][:2] == ["git", "ls-remote"]
    assert outcome["state"] == "ok" and outcome["code"] == 0
    Result.returncode = 128
    outcome = nc.consumer_probe("git", ["ls-remote", "x", "HEAD"], None)
    assert outcome["state"] == "failed" and outcome["code"] == 128
    nc.consumer_probe("pip", ["download", "--dest", "/tmp/unused", "six==1.16.0"], None)
    assert seen["argv"][:3] == [nc.sys.executable, "-m", "pip"]


def test_consumer_probe_timeout_and_env_modes(monkeypatch):
    import subprocess as sp
    seen = {}
    def fake_run(argv, capture_output, text, timeout, stdin, env, check):
        seen["env"] = env
        raise sp.TimeoutExpired(argv, timeout)
    monkeypatch.setattr(nc.subprocess, "run", fake_run)
    outcome = nc.consumer_probe("npm", ["ping"], "http://127.0.0.1:7897")
    assert outcome["state"] == "timeout"
    assert seen["env"]["https_proxy"] == "http://127.0.0.1:7897"
    assert seen["env"]["HTTP_PROXY"] == "http://127.0.0.1:7897"
    nc.consumer_probe("npm", ["ping"], None)
    assert "https_proxy" not in seen["env"]
    assert "HTTP_PROXY" not in seen["env"]
    assert "ALL_PROXY" not in seen["env"]


def test_probe_all_runs_each_consumer_direct_and_proxy(monkeypatch):
    calls = []
    monkeypatch.setattr(nc, "_probe", lambda url, proxy, timeout=8: {"state": "ok", "code": 200, "latency_ms": 1})
    def fake_consumer(tool, argv, proxy, timeout=15):
        calls.append((tool, argv[0], proxy))
        return {"state": "ok", "code": 0, "latency_ms": 1}
    monkeypatch.setattr(nc, "consumer_probe", fake_consumer)
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")
    result = nc.probe_all()
    assert ("git", "ls-remote", None) in calls
    assert ("git", "ls-remote", "http://127.0.0.1:7897") in calls
    assert ("npm", "ping", None) in calls
    assert ("pip", "download", "http://127.0.0.1:7897") in calls
    assert result["targets"]["git-direct"]["mode"] == "direct"
    assert result["targets"]["git-direct"]["diagnosis"] is True
    assert result["targets"]["pip-proxy"]["mode"] == "proxy"
    assert result["targets"]["pip-proxy"]["diagnosis"] is False


def test_probe_classifies_rate_limit(monkeypatch):
    import io

    class RateOpener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError("https://example.invalid/", 429, "rate", None, io.BytesIO(b""))

    monkeypatch.setattr(nc.urllib.request, "build_opener", lambda *args, **kwargs: RateOpener())
    outcome = nc._probe("https://example.invalid/", None)
    assert outcome["state"] == "http" and outcome["classification"] == "rate_limit" and outcome["code"] == 429


def test_view_is_read_only_and_disables_route_changes(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("probed")

    monkeypatch.setattr(nc, "probe_all", boom)
    monkeypatch.setattr(nc, "probe_local", boom)
    monkeypatch.setattr(nc, "run_target", boom)
    payload = nc.view()
    assert payload["latest"] is None and payload["freshness"] == "unknown"
    assert payload["clash"]["operable"] is False and payload["notification"] == "unknown"
    assert {row["id"] for row in payload["registry"]} >= {"uid", "container", "buildkit", "tunnel", "internal-web", "clash-listener"}
    disabled = {row["id"] for row in payload["actions"] if not row["enabled"]}
    assert {"clash-switch", "tunnel-route"} <= disabled


def test_direct_github_requires_an_explicit_diagnosis():
    rejected = nc.enqueue(target="git", mode="direct", diagnosis=False, start_worker=False)
    assert rejected["accepted"] is False and rejected["http_status"] == 409
    assert nc.queue_snapshot()["pending"] == 0
    accepted = nc.enqueue(target="git", mode="direct", diagnosis=True, start_worker=False)
    assert accepted["accepted"] is True
    ticket = nc.queue_snapshot()["tickets"][0]
    assert ticket["target"] == "git" and ticket["mode"] == "direct" and ticket["started"] is False


def test_retest_keeps_the_original_proxy_context(monkeypatch):
    monkeypatch.setattr(nc, "probe_all", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("full probe")))
    seen = {}

    def fake_consumer(tool, argv, proxy, timeout=15):
        seen["tool"] = tool
        seen["proxy"] = proxy
        return {"state": "ok", "code": 0, "latency_ms": 1, "classification": "reachable"}

    monkeypatch.setattr(nc, "consumer_probe", fake_consumer)
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")
    queued = nc.enqueue(target="pip", mode="proxy", start_worker=False)
    nc.execute({"id": queued["ticket"], "kind": "retest", "target": "pip", "mode": "proxy", "diagnosis": False})
    assert seen == {"tool": "pip", "proxy": "http://127.0.0.1:7897"}
    assert nc.read_latest()["targets"]["pip-proxy"]["state"] == "ok"


def test_direct_diagnosis_does_not_attach_a_proxy(monkeypatch):
    seen = {}

    def fake_consumer(tool, argv, proxy, timeout=15):
        seen["proxy"] = proxy
        return {"state": "failed", "code": 1, "latency_ms": 1, "classification": "failed"}

    monkeypatch.setattr(nc, "consumer_probe", fake_consumer)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["git"], "direct", diagnosis=True)
    assert seen["proxy"] is None and outcome["diagnosis"] is True and outcome["proxy"] is False


def test_rollback_removes_only_a_queued_ticket(monkeypatch):
    monkeypatch.setattr(nc, "consumer_probe", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("probed")))
    queued = nc.enqueue(target="npm", mode="direct", start_worker=False)
    result = nc.rollback(queued["ticket"])
    assert result["rolled_back"] is True and result["applied"] is False
    assert nc.queue_snapshot()["pending"] == 0
    assert nc.rollback("ab" * 8)["rolled_back"] is False
    assert nc.rollback("../ticket")["http_status"] == 400


def test_repair_retries_are_bounded_to_the_failed_context():
    result = {"targets": {"pip-proxy": {"state": "failed", "mode": "proxy", "consumer": "pip", "classification": "failed"}}}
    for _ in range(3):
        assert len(nc.schedule_repairs(result)) == 1
        nc.reset_runtime()
    assert nc.schedule_repairs(result) == []
    assert nc.read_repairs()["pip-proxy"]["attempts"] == 3
    assert any(item["reason"] == "attempts-exhausted" and item["notification"] == "unknown" for item in nc.read_alerts())


def test_direct_github_and_auth_failures_are_not_retried():
    nc.schedule_repairs({"targets": {
        "git-direct": {"state": "failed", "mode": "direct", "consumer": "git", "diagnosis": True,
                       "classification": "failed"},
        "github-api": {"state": "http", "mode": "proxy", "consumer": "github", "classification": "auth", "code": 401},
    }})
    assert nc.queue_snapshot()["pending"] == 0
    reasons = {item["reason"] for item in nc.read_alerts()}
    assert reasons == {"direct-diagnosis-not-retried", "not-retriable"}


def test_missing_docker_is_unconfigured(monkeypatch):
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(nc.subprocess, "run", missing)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["container"], "observe")
    assert outcome["state"] == "unavailable" and outcome["classification"] == "unconfigured"
    assert "FileNotFoundError" not in json.dumps(outcome)


def test_buildkit_probe_is_a_fixed_read_only_command(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["stdin"] = kwargs.get("stdin")

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(nc.subprocess, "run", fake_run)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["buildkit"], "observe")
    assert seen["argv"] == ["docker", "buildx", "ls"]
    assert outcome["state"] == "ok" and "stdout" not in outcome


def test_tunnel_probe_only_reads_the_existing_service(monkeypatch):
    seen = {}

    def fake(labels):
        seen["labels"] = tuple(labels)
        return {"state": "running"}

    monkeypatch.setattr(nc, "_service_probe", fake)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["tunnel"], "observe")
    assert outcome["state"] == "ok" and outcome["detail"] == "running"
    assert "com.cloudflare.cloudflared" in seen["labels"]


def test_internal_web_uses_this_process_port(monkeypatch):
    monkeypatch.setattr(nc.sys, "argv", ["uvicorn", "app.main:app", "--port", "18081"])
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("BASE_PREVIEW_PORT", raising=False)
    monkeypatch.delenv("APP_ACCEPTANCE_PORT", raising=False)

    def refuse(address, timeout):
        assert address == ("127.0.0.1", 18081)
        raise ConnectionRefusedError

    monkeypatch.setattr(nc.socket, "create_connection", refuse)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["internal-web"], "observe")
    assert outcome["state"] == "refused" and outcome["classification"] == "refused"


def test_internal_web_does_not_guess_a_port(monkeypatch):
    monkeypatch.setattr(nc.sys, "argv", ["pytest"])
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("BASE_PREVIEW_PORT", raising=False)
    monkeypatch.delenv("APP_ACCEPTANCE_PORT", raising=False)
    monkeypatch.setattr(nc.socket, "create_connection", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("dialed")))
    outcome = nc.run_target(nc.REGISTRY_BY_ID["internal-web"], "observe")
    assert outcome["state"] == "unavailable" and outcome["classification"] == "unconfigured"


def test_clash_listener_probe_cannot_switch_nodes(monkeypatch):
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")

    def refuse(address, timeout):
        assert address == ("127.0.0.1", 7897)
        raise ConnectionRefusedError

    monkeypatch.setattr(nc.socket, "create_connection", refuse)
    outcome = nc.run_target(nc.REGISTRY_BY_ID["clash-listener"], "observe")
    assert outcome["operable"] is False and outcome["owner"] == "independent-clash"
    assert outcome["state"] == "refused"


def test_uid_probe_reports_this_process():
    outcome = nc.probe_uid()
    assert outcome["code"] == nc.os.getuid() and outcome["state"] == "ok"
    assert outcome["detail"] in ("same", "euid-differs")


def test_stale_snapshot_stays_visible_and_expired():
    nc.write_latest({"observed_at": 1, "proxy": None, "targets": {"uid": {"state": "ok"}},
                     "registry_generation": "old"})
    payload = nc.view()
    assert payload["freshness"] == "expired"
    assert payload["latest"]["targets"]["uid"]["state"] == "ok"


def test_operator_cooldown_and_queue_limit(monkeypatch):
    nc.record_probe({"observed_at": int(time.time()), "proxy": None, "targets": {"uid": {"state": "ok"}}})
    cooled = nc.enqueue(kind="snapshot", start_worker=False)
    assert cooled["http_status"] == 429
    nc.reset_runtime()
    monkeypatch.setattr(nc, "OPERATOR_COOLDOWN", 0)
    monkeypatch.setattr(nc, "MAX_QUEUE", 1)
    assert nc.enqueue(target="npm", mode="direct", start_worker=False)["accepted"] is True
    rejected = nc.enqueue(target="pip", mode="proxy", start_worker=False)
    assert rejected["accepted"] is False and rejected["http_status"] == 429


def test_unknown_target_and_wrong_mode_are_rejected():
    assert nc.enqueue(target="../etc/passwd", mode="proxy", start_worker=False)["http_status"] == 409
    assert nc.enqueue(target="uid", mode="proxy", start_worker=False)["accepted"] is False
    first = nc.enqueue(target="npm", mode="proxy", start_worker=False)
    second = nc.enqueue(target="npm", mode="proxy", start_worker=False)
    assert first["ticket"] == second["ticket"]
    assert nc.queue_snapshot()["pending"] == 1


def test_operator_snapshot_keeps_git_direct_without_starting_a_loop():
    delayed = nc.enqueue(kind="snapshot", automatic=True, repeat=False, not_before=time.time() + 100,
                         start_worker=False)
    accepted = nc.enqueue(kind="snapshot", start_worker=False)
    assert accepted["ticket"] == delayed["ticket"] and accepted["http_status"] == 202
    with nc._WAKE:
        job = nc._PENDING[0]
        assert job["automatic"] is False and job["repeat"] is False and job["not_before"] == 0


def test_operator_snapshot_preserves_an_existing_repeat():
    delayed = nc.enqueue(kind="snapshot", automatic=True, repeat=True, not_before=time.time() + 100,
                         start_worker=False)
    accepted = nc.enqueue(kind="snapshot", start_worker=False)
    assert accepted["ticket"] == delayed["ticket"]
    with nc._WAKE:
        job = nc._PENDING[0]
        assert job["automatic"] is False and job["repeat"] is True and job["not_before"] == 0


def test_running_automatic_snapshot_does_not_satisfy_an_operator():
    with nc._WAKE:
        nc._RUNNING = {"id": "aa" * 8, "kind": "snapshot", "automatic": True, "repeat": True}
    accepted = nc.enqueue(kind="snapshot", start_worker=False)
    assert accepted["accepted"] is True and accepted["ticket"] != "aa" * 8
    with nc._WAKE:
        assert nc._PENDING[0]["automatic"] is False and nc._PENDING[0]["kind"] == "snapshot"
        nc._RUNNING = None


def test_repeat_survives_a_full_repair_queue(monkeypatch):
    monkeypatch.setattr(nc, "MAX_QUEUE", 2)
    monkeypatch.setattr(nc, "snapshot", lambda **kwargs: {"latest": {"targets": {
        "pip-proxy": {"state": "failed", "mode": "proxy", "consumer": "pip", "classification": "failed"},
        "npm-direct": {"state": "failed", "mode": "direct", "consumer": "npm", "classification": "failed"},
        "npm-proxy": {"state": "failed", "mode": "proxy", "consumer": "npm", "classification": "failed"},
    }}})
    nc.execute({"id": "ab" * 8, "kind": "snapshot", "automatic": True, "repeat": True})
    repeats = [job for job in nc._PENDING if job["kind"] == "snapshot" and job.get("repeat")]
    assert len(repeats) == 1 and repeats[0]["automatic"] is True
    assert repeats[0]["not_before"] > time.time()


def test_probe_failure_still_rearms_the_repeat(monkeypatch):
    monkeypatch.setattr(nc, "snapshot", lambda **kwargs: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        nc.execute({"id": "ab" * 8, "kind": "snapshot", "automatic": True, "repeat": True})
    assert len(nc._PENDING) == 1
    assert nc._PENDING[0]["repeat"] is True and nc._PENDING[0]["automatic"] is True


def test_rollback_refuses_the_background_snapshot():
    queued = nc.enqueue(kind="snapshot", automatic=True, repeat=True, not_before=time.time() + 100,
                        start_worker=False)
    refused = nc.rollback(queued["ticket"])
    assert refused["rolled_back"] is False and refused["http_status"] == 409
    assert nc.queue_snapshot()["pending"] == 1
    catalog = {item["id"]: item for item in nc.action_catalog()}
    assert catalog["rollback"]["enabled"] is False


def test_retest_does_not_refresh_the_snapshot_clock(monkeypatch):
    generation = nc.registry_generation()
    nc.write_latest({"schema": 2, "observed_at": 1, "proxy": None, "targets": {"uid": {"state": "ok"}},
                     "registry_generation": generation})
    nc.record_probe({"observed_at": 1, "proxy": None, "targets": {"uid": {"state": "ok"}}})
    before = nc.read_history()["entries"]
    monkeypatch.setattr(nc, "consumer_probe", lambda *args, **kwargs: {
        "state": "ok", "code": 0, "latency_ms": 1, "classification": "reachable"})
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")
    nc.execute({"id": "ab" * 8, "kind": "retest", "target": "pip", "mode": "proxy", "diagnosis": False})
    latest = nc.read_latest()
    assert latest["observed_at"] == 1 and latest["targets"]["pip-proxy"]["state"] == "ok"
    assert nc.read_history()["entries"] == before
    assert nc.view()["freshness"] == "expired"


def test_cooldown_does_not_pull_a_delayed_snapshot_forward():
    nc.record_probe({"observed_at": int(time.time()), "proxy": None, "targets": {"uid": {"state": "ok"}}})
    queued = nc.enqueue(kind="snapshot", automatic=True, not_before=time.time() + 100, start_worker=False)
    rejected = nc.enqueue(kind="snapshot", start_worker=False)
    assert rejected["http_status"] == 429
    with nc._WAKE:
        assert nc._PENDING[0]["id"] == queued["ticket"]
        assert nc._PENDING[0]["not_before"] > time.time()


def test_delayed_snapshot_waits_until_its_time():
    nc.enqueue(kind="snapshot", automatic=True, not_before=time.time() + 100, start_worker=False)
    with nc._WAKE:
        assert nc._pop_ready(time.time()) is None
        ready = nc._pop_ready(time.time() + 200)
    assert ready["kind"] == "snapshot"


def test_local_probes_never_exceed_the_worker_cap(monkeypatch):
    state = {"current": 0, "peak": 0}
    lock = threading.Lock()

    def fake(name):
        with lock:
            state["current"] += 1
            state["peak"] = max(state["peak"], state["current"])
        time.sleep(0.15)
        with lock:
            state["current"] -= 1
        return {"state": "ok", "classification": "reachable"}

    monkeypatch.setattr(nc, "_local_probe", fake)
    result = nc.probe_local()
    assert set(result) == {"uid", "container", "buildkit", "tunnel", "internal-web", "internal-db", "clash-listener"}
    assert 1 < state["peak"] <= nc.PROBE_WORKERS


def test_successful_retest_clears_the_repair_budget(monkeypatch):
    nc.write_repairs({"pip-proxy": {"attempts": 2, "last": 1}})
    monkeypatch.setattr(nc, "consumer_probe", lambda *args, **kwargs: {
        "state": "ok", "code": 0, "latency_ms": 1, "classification": "reachable"})
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")
    nc.execute({"id": "ab" * 8, "kind": "retest", "target": "pip", "mode": "proxy", "diagnosis": False})
    assert "pip-proxy" not in nc.read_repairs()


def test_background_refresh_stays_off_during_pytest(monkeypatch):
    assert nc.start_background() is False
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("NETWORK_CENTER_BACKGROUND", "0")
    assert nc.start_background() is False
    monkeypatch.delenv("NETWORK_CENTER_BACKGROUND", raising=False)
    calls = []
    monkeypatch.setattr(nc, "enqueue", lambda **kwargs: calls.append(kwargs) or {"accepted": True, "ticket": "x"})
    assert nc.start_background() is True
    assert calls[0]["kind"] == "snapshot" and calls[0]["repeat"] is True and calls[0]["automatic"] is True


def test_module_has_no_route_or_node_switch_controls():
    text = Path(nc.__file__).read_text(encoding="utf-8")
    for banned in ("cfd_tunnel", "kickstart", "shell=True", "launchctl"):
        assert banned not in text


def test_automatic_snapshot_keeps_github_on_the_proxy(monkeypatch):
    calls = []

    def fake_consumer(tool, argv, proxy, timeout=15):
        calls.append((tool, proxy))
        return {"state": "ok", "code": 0, "latency_ms": 1, "classification": "reachable"}

    monkeypatch.setattr(nc, "consumer_probe", fake_consumer)
    monkeypatch.setattr(nc, "_probe", lambda url, proxy, timeout=8: {"state": "ok", "code": 200, "latency_ms": 1, "classification": "reachable"})
    monkeypatch.setattr(nc, "probe_local", lambda: {})
    monkeypatch.setattr(nc, "proxy_url", lambda: "http://127.0.0.1:7897")
    nc.execute({"id": "ab" * 8, "kind": "snapshot", "automatic": True, "repeat": False})
    assert ("git", None) not in calls
    assert ("git", "http://127.0.0.1:7897") in calls
    assert ("npm", None) in calls
    calls.clear()
    nc.execute({"id": "cd" * 8, "kind": "snapshot", "automatic": False, "repeat": False})
    assert ("git", None) in calls


def test_status_route_reads_the_view_and_retest_enqueues(monkeypatch):
    from fastapi import HTTPException, Response

    from app.main import NetworkRetestIn, network_retest, network_status

    monkeypatch.setattr(nc, "probe_all", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("probed")))
    payload = network_status(Response())
    assert payload["freshness"] == "unknown" and payload["registry"]
    seen = {}

    def fake_enqueue(**kwargs):
        seen.update(kwargs)
        return {"accepted": False, "http_status": 409, "reason": "GitHub 直连只允许显式只读诊断", "ticket": None}

    monkeypatch.setattr(nc, "enqueue", fake_enqueue)
    with pytest.raises(HTTPException) as caught:
        network_retest(Response(), NetworkRetestIn(target="git", mode="direct", diagnosis=False))
    assert caught.value.status_code == 409
    assert seen["start_worker"] is True and seen["diagnosis"] is False
    monkeypatch.setattr(nc, "enqueue", lambda **kwargs: {
        "accepted": True, "http_status": 202, "reason": "已入队", "ticket": "ab" * 8})
    monkeypatch.setattr(nc, "view", lambda: {"latest": None, "freshness": "unknown", "history": []})
    response = Response()
    accepted = network_retest(response, None)
    assert response.status_code == 202 and accepted["accepted"] is True and accepted["ticket"] == "ab" * 8
