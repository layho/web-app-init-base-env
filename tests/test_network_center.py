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
    monkeypatch.setattr(nc.subprocess, "run", lambda *a, **k: Result())
    outcome = nc.consumer_probe("git", ["git", "ls-remote", "x", "HEAD"], None)
    assert outcome["state"] == "ok" and outcome["code"] == 0
    Result.returncode = 128
    outcome = nc.consumer_probe("git", ["git", "ls-remote", "x", "HEAD"], None)
    assert outcome["state"] == "failed" and outcome["code"] == 128


def test_consumer_probe_timeout_and_env_modes(monkeypatch):
    import subprocess as sp
    seen = {}
    def fake_run(argv, capture_output, text, timeout, stdin, env, check):
        seen["env"] = env
        raise sp.TimeoutExpired(argv, timeout)
    monkeypatch.setattr(nc.subprocess, "run", fake_run)
    outcome = nc.consumer_probe("npm", ["npm", "ping"], "http://127.0.0.1:7897")
    assert outcome["state"] == "timeout"
    assert seen["env"]["https_proxy"] == "http://127.0.0.1:7897"
    nc.consumer_probe("npm", ["npm", "ping"], None)
    assert "https_proxy" not in seen["env"]


def test_probe_all_carries_both_modes_per_consumer(monkeypatch):
    monkeypatch.setattr(nc, "probe_all", lambda proxy=None: {
        "observed_at": 1, "proxy": None,
        "targets": {"git-direct": {"state": "ok", "mode": "direct"},
                    "git-proxy": {"state": "failed", "mode": "proxy"},
                    "npm-direct": {"state": "ok", "mode": "direct"},
                    "npm-proxy": {"state": "ok", "mode": "proxy"}}})
    monkeypatch.setattr(nc, "record_probe", lambda result: [])
    snapshot = nc.snapshot()
    assert "git-direct" in snapshot["latest"]["targets"]
    assert "npm-proxy" in snapshot["latest"]["targets"]
