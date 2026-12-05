"""W09-C trusted entry tests: stdin-only secrets, no leakage, refusal paths."""
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import maintenance
import trusted_entry
import credentials


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("MAINTENANCE_TEST", "1")
    monkeypatch.setenv("CREDENTIAL_TEST", "1")
    root = tmp_path / "state"
    policy = maintenance.default_policy([os.getuid()], os.getuid())
    maintenance.bootstrap_state(root, policy)
    monkeypatch.setattr(credentials, "SLOT_ROOT", tmp_path / "vault")
    credentials.initialize({slot: [] for slot in credentials.EXTERNAL_SLOTS})
    # Unix socket paths are limited to ~104 bytes; deep pytest tmp dirs break the bind.
    socket_path = Path(tempfile.gettempdir()) / f"ba-entry-{os.getpid()}-{uuid.uuid4().hex[:6]}.sock"
    thread = threading.Thread(target=maintenance.serve,
                              kwargs={"root": root, "socket_path": socket_path}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not socket_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert socket_path.exists()
        yield {"root": root, "policy": maintenance.read_policy(root), "socket": socket_path}
    finally:
        try:
            socket_path.unlink()
        except OSError:
            pass
        thread.join(timeout=1)


def test_policy_status_is_readable_by_authorized_caller(service):
    version = trusted_entry.policy_version(maintenance, service["socket"])
    assert version == service["policy"]["version"]


def test_store_reads_stdin_only_and_never_echoes(service, monkeypatch, capsys):
    monkeypatch.setenv("MAINTENANCE_TEST_SOCKET", str(service["socket"]))
    secret = "github_pat_" + "a" * 40
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: False,
                                                    "readline": lambda self: secret + "\n"})())
    code = trusted_entry.main(["store", "--slot", "web_pat", "--source", "test",
                              "--expected-generation", "0"])
    assert code == 0
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err
    stored = json.loads(out.out)
    assert stored["slot"] == "web_pat" and stored["generation"] >= 1
    # The vault holds the secret privately; status never returns it.
    info = trusted_entry.status(maintenance, service["socket"], "web_pat")
    assert secret not in json.dumps(info)


def test_store_rejects_short_secret(service, monkeypatch):
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: False,
                                                    "readline": lambda self: "short\n"})())
    with pytest.raises(trusted_entry.EntryError, match="length"):
        trusted_entry.store(maintenance, service["socket"], "web_pat", "test", 0)


def test_entry_requires_a_socket():
    with pytest.raises(SystemExit):
        trusted_entry.main(["status", "--slot", "web_pat",
                           "--socket", "/nonexistent/base-maintenance.sock"])


def test_status_requires_a_policy_version_from_non_root(service, monkeypatch):
    monkeypatch.delenv("MAINTENANCE_TEST", raising=False)
    monkeypatch.setattr(maintenance.os, "geteuid", lambda: 501)
    with pytest.raises(maintenance.MaintenanceError, match="policy_version"):
        maintenance.request("policy_status", "host-services", socket_path=service["socket"])


def test_notification_slots_store_and_deploy_to_the_agent_consumer(tmp_path, monkeypatch):
    """Notification credentials live in the vault and reach the agent service
    through a deployed consumer file, never through the web or the config."""
    monkeypatch.setenv("CREDENTIAL_TEST", "1")
    consumer_dir = tmp_path / "agent-state"
    consumer_dir.mkdir(mode=0o700)
    consumer = consumer_dir / "notify-smtp"
    monkeypatch.setattr(credentials, "SLOT_ROOT", tmp_path / "vault")
    credentials.initialize({"notify_smtp": [{
        "kind": "token_file", "path": str(consumer), "activate": "atomic_replace",
        "owner_uid": os.getuid()}]})
    result = credentials.store("notify_smtp", "smtp-app-password-123", 0, "trusted-entry")
    assert result["generation"] == 1
    assert consumer.read_text(encoding="utf-8").strip() == "smtp-app-password-123"
    assert oct(consumer.stat().st_mode & 0o777) == "0o600"
    status = credentials.status("notify_smtp")["notify_smtp"]
    assert status["generation"] == 1
    assert "smtp-app-password-123" not in json.dumps(status)
