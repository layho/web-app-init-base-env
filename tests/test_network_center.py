"""W13-A network center tests: probe classification, history bounds, no secrets."""
import json
import ssl
import urllib.error
from pathlib import Path

import pytest

from app import network_center as nc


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


def test_probe_classifies_timeout(monkeypatch):
    class TimeoutOpener:
        def open(self, request, timeout):
            raise urllib.error.URLError(TimeoutError("slow"))

    monkeypatch.setattr(nc.urllib.request, "build_opener", lambda *a, **k: TimeoutOpener())
    assert nc._probe("https://example.invalid/", None)["state"] == "timeout"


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
    monkeypatch.setattr(nc, "probe_all", lambda: {"observed_at": 42, "proxy": None,
                                                  "targets": {"github-api": {"state": "ok"}}})
    snapshot = nc.snapshot()
    assert snapshot["latest"]["observed_at"] == 42
    assert snapshot["history"][-1]["summary"]["github-api"] == "ok"


def test_probe_results_never_contain_credentials(monkeypatch):
    monkeypatch.setattr(nc, "probe_all", lambda: {"observed_at": 1, "proxy": "http://127.0.0.1:7897",
                                                  "targets": {"x": {"state": "ok", "detail": "Authorization: secret"}}})
    monkeypatch.setattr(nc, "HISTORY", Path("/tmp/nc-test-history.json"))
    import tempfile
    nc.HISTORY = Path(tempfile.mkdtemp()) / "h.json"
    snapshot = nc.snapshot()
    assert "secret" not in json.dumps(snapshot.get("history"))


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
    assert result["targets"]["pip-proxy"]["mode"] == "proxy"
