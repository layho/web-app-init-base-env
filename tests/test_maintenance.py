UUID_TEXT = "00000000-1111-2222-3333-444444444444"
"""W09-A maintenance service tests: policy, replay ledger, socket identity and dispatch."""
import json
import os
import sqlite3
import sys
import tempfile
import uuid
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import maintenance as m


@pytest.fixture(autouse=True)
def test_mode(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_TEST", "1")


def make_policy(root, uids=()):
    policy = m.default_policy(uids, os.getuid())
    m.bootstrap_state(root, policy)
    return policy


_TID = [0]


def make_request(**overrides):
    _TID[0] += 1
    payload = {"schema": 1,
               "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (123, 456, 789, 0, _TID[0]),
               "action": "diagnostics", "component": "host-services",
               "created_at": int(time.time()) - 10, "expires_at": int(time.time()) + 60,
               "policy_version": 1, "nonce": "n" * 16}
    payload.update(overrides)
    return payload


def test_policy_roundtrip_and_validation(tmp_path):
    root = tmp_path / "state"
    policy = make_policy(root, uids=[os.getuid(), 499])
    assert m.read_policy(root)["version"] == 1
    assert os.getuid() in m.read_policy(root)["authorized_uids"]
    with pytest.raises(m.MaintenanceError):
        m.bootstrap_state(root, policy)  # already initialized
    bad = {**policy, "authorized_uids": []}
    target = root / "policy.json"
    target.write_text(json.dumps(bad))
    with pytest.raises(m.MaintenanceError, match="invalid maintenance policy"):
        m.read_policy(root)


def test_validate_request_rejection_matrix(tmp_path):
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    policy = m.read_policy(root)
    now = int(time.time())
    with pytest.raises(m.MaintenanceError, match="not authorized"):
        m.validate_request(make_request(), 999, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="version mismatch"):
        m.validate_request(make_request(policy_version=2), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="not authorized"):
        m.validate_request(make_request(action="sudo_everything"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="component is not authorized"):
        m.validate_request(make_request(component="web-ui"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="expired"):
        m.validate_request(make_request(expires_at=now - 5), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="invalid or expired"):
        m.validate_request(make_request(expires_at=now + 5000), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="invalid transaction id"):
        m.validate_request(make_request(transaction_id="x"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="invalid nonce"):
        m.validate_request(make_request(nonce="short"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="component is not restartable"):
        m.validate_request(make_request(action="service_restart", component="agent-socket"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="target agent-runtime only"):
        m.validate_request(make_request(action="agent_runtime_switch", component="agent-socket"), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="target host-services only"):
        m.validate_request(make_request(action="health_check", component="agent-socket"), 501, policy, now=now)


def test_serve_request_executes_once_and_blocks_replay(tmp_path, monkeypatch):
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    calls = []
    monkeypatch.setattr(m, "execute", lambda action, component, policy, **kw: calls.append(action) or {"ok": True})
    fixed_id = "%08x-%04x-%04x-%04x-%012x" % (1, 2, 3, 4, 5)
    first = m.serve_request(make_request(transaction_id=fixed_id), 501, root=root)
    assert first["accepted"] is True and first["status"] == "completed"
    with pytest.raises(m.MaintenanceError, match="already used"):
        m.serve_request(make_request(transaction_id=fixed_id), 501, root=root)
    db = sqlite3.connect(str(m.ledger_path(root)))
    assert db.execute("SELECT status FROM transactions").fetchone()[0] == "completed"
    assert db.execute("SELECT COUNT(*) FROM audits").fetchone()[0] == 1
    db.close()


def test_serve_request_refusal_is_audited(tmp_path, monkeypatch):
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    monkeypatch.setattr(m, "execute", lambda *a, **kw: (_ for _ in ()).throw(m.MaintenanceError("nope")))
    response = m.serve_request(make_request(), 501, root=root)
    assert response["accepted"] is False and response["status"] == "refused"
    db = sqlite3.connect(str(m.ledger_path(root)))
    assert db.execute("SELECT status FROM transactions").fetchone()[0] == "refused"
    db.close()


def test_dispatch_uses_fixed_registry_only(tmp_path, monkeypatch):
    # CI containers have no local operator account; act as the fixture user.
    monkeypatch.setattr(m, "_operator_uid", lambda: os.getuid())
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    with pytest.raises(m.MaintenanceError, match="not in the restart whitelist"):
        m._restart_service("web-ui")
    printed = []
    restarted = []
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda label, domain="system": printed.append(label) or {"label": label, "state": "loaded"})
    monkeypatch.setattr(m, "_restart_service", lambda component: restarted.append(component) or {"state": "restarted"})
    policy = m.read_policy(root)
    result = m.execute("diagnostics", "host-services", policy, root=root)
    assert {row["label"] for row in result["services"]} == set(m.SYSTEM_SERVICES.values())
    assert m.execute("service_restart", "macci", policy, root=root)["state"] == "restarted"
    assert restarted == ["macci"]


def test_socket_roundtrip_identity_and_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_operator_uid", lambda: os.getuid())
    root = tmp_path / "state"
    make_policy(root, uids=[os.getuid()])
    # Unix socket paths are limited to ~104 bytes; deep pytest tmp dirs break
    # the bind, so use a short per-process path under TMPDIR.
    short = Path(tempfile.gettempdir()) / f"ba-maint-{os.getpid()}-{uuid.uuid4().hex[:6]}.sock"
    socket_path = short
    thread = threading.Thread(target=m.serve, kwargs={"root": root, "socket_path": socket_path}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not socket_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert socket_path.exists()
    response = m.request("diagnostics", "host-services", socket_path=socket_path,
                         policy_version=1, ttl=60)
    assert response["accepted"] is True, response
    db = sqlite3.connect(str(m.ledger_path(root)))
    peer = db.execute("SELECT peer_uid FROM transactions").fetchone()[0]
    assert peer == os.getuid()
    db.close()


def test_runtime_switch_refuses_without_authorized_digest(tmp_path):
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    policy = m.read_policy(root)
    with pytest.raises(m.MaintenanceError, match="no authorized agent runtime digest"):
        m.execute("agent_runtime_switch", "agent-runtime", policy, root=root)


def test_credential_store_through_daemon_roundtrip(tmp_path, monkeypatch):
    import credentials as vault
    monkeypatch.setenv("CREDENTIAL_TEST", "1")
    monkeypatch.setattr(vault, "SLOT_ROOT", tmp_path / "vault")
    consumer = tmp_path / "web.token"
    vault.initialize({"web_pat": [{"path": str(consumer), "owner_uid": os.getuid(),
                                   "kind": "token_file", "activate": "atomic_replace"}]})
    root = tmp_path / "state"
    make_policy(root, uids=[501])
    token = "github_pat_" + "A" * 82
    stored = m.serve_request(make_request(
        action="credential_store", component="credentials", slot="web_pat",
        value=token, expected_generation=None, source="trusted-entry"), 501, root=root)
    assert stored["accepted"] is True, stored
    assert consumer.read_text() == token
    status = m.serve_request(make_request(
        action="credential_status", component="credentials", slot="web_pat"), 501, root=root)
    assert status["accepted"] is True
    assert status["result"]["web_pat"]["generation"] == 1
    # A credential action outside the credentials component is refused.
    with pytest.raises(m.MaintenanceError, match="target credentials only"):
        m.validate_request(make_request(action="credential_status", component="host-services",
                                        slot="web_pat"), 501, m.read_policy(root))


def test_peer_uid_linux_so_peercred_fallback(monkeypatch):
    import struct
    import socket as socket_module

    class FakeSocket:
        def __init__(self, data):
            self._data = data

        def getsockopt(self, level, option, size):
            return self._data

    cred = struct.pack("<iii", 1234, 501, 20)
    monkeypatch.delattr(socket_module.socket, "getpeereid", raising=False)
    assert m.peer_uid(FakeSocket(cred)) == 501
    with pytest.raises(m.MaintenanceError, match="peer identity unavailable"):
        m.peer_uid(FakeSocket(b"x"))


def test_request_field_mutations_are_rejected_property():
    from app import property_check as pc
    now = int(time.time())

    def make_request():
        return {"schema": 1, "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (1, 2, 3, 4, 5),
                "action": "diagnostics", "component": "host-services",
                "created_at": now - 10, "expires_at": now + 60,
                "policy_version": 1, "nonce": "n" * 16}

    def prop(field_index, mutation_index):
        fields = ("action", "component", "transaction_id", "expires_at", "nonce")
        mutations = ("", "evil", 9999999999, None, {"x": 1}, "x" * 200)
        request = make_request()
        request[fields[field_index % len(fields)]] = mutations[mutation_index % len(mutations)]
        with pytest.raises(m.MaintenanceError):
            m.validate_request(request, 501, m.read_policy(_policy_root()), now=now)

    import tempfile
    from pathlib import Path
    root = Path(tempfile.mkdtemp()) / "state"
    m.bootstrap_state(root, m.default_policy([501], 501))
    import tests.test_maintenance as self_module

    def _policy_root():
        return root

    globals()["_policy_root"] = _policy_root
    pc.check(prop, (pc.integers(0, 5), pc.integers(0, 6)), seed=21, cases=120)


def _environment_request(root, action, **extra):
    now = int(time.time())
    request = {"schema": 1, "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (7, 8, 9, 10, 11),
               "action": action, "component": "app-environments",
               "created_at": now - 10, "expires_at": now + 60,
               "policy_version": 1, "nonce": "n" * 16}
    request.update(extra)
    return request


def test_environment_provision_and_backup(tmp_path, monkeypatch):
    root = tmp_path / "state"
    policy = m.default_policy([501], 501)
    policy["actions"] = sorted(set(policy["actions"]) | {"environment_provision", "environment_backup"})
    m.bootstrap_state(root, policy)
    policy = m.read_policy(root)
    now = int(time.time())
    monkeypatch.setattr(m, "ENVIRONMENT_ROOT", tmp_path / "environments")
    provision = _environment_request(root, "environment_provision",
                                     label="panel", environment="both",
                                     paths=[f"{tmp_path}/environments/panel/panel-preview"])
    action, component, fields = m.validate_request(provision, 501, policy, now=now)
    assert action == "environment_provision"
    result = m._environment_provision(fields)
    assert (tmp_path / "environments/panel/panel-preview").is_dir()
    assert (tmp_path / "environments/panel/environment-plan-both.json").is_file()
    backup = _environment_request(root, "environment_backup",
                                  label="panel", environment="main",
                                  paths=[f"{tmp_path}/environments/panel/panel-preview"])
    _, _, fields = m.validate_request(backup, 501, policy, now=now)
    result = m._environment_backup(fields)
    assert len(result["backups"]) == 1 and ".backup-" in result["backups"][0]


def test_environment_validation_rejects_escapes(tmp_path):
    root = tmp_path / "state"
    policy = m.default_policy([501], 501)
    policy["actions"] = sorted(set(policy["actions"]) | {"environment_provision"})
    m.bootstrap_state(root, policy)
    policy = m.read_policy(root)
    now = int(time.time())
    with pytest.raises(m.MaintenanceError, match="escapes"):
        m.validate_request(_environment_request(
            root, "environment_provision", label="panel", environment="preview",
            paths=["/etc/passwd"]), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="escapes"):
        m.validate_request(_environment_request(
            root, "environment_provision", label="panel", environment="preview",
            paths=["/private/var/db/app-environments/panel/../evil"]), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="invalid application label"):
        m.validate_request(_environment_request(
            root, "environment_provision", label="../x", environment="preview",
            paths=["/private/var/db/app-environments/panel/x"]), 501, policy, now=now)
    with pytest.raises(m.MaintenanceError, match="target app-environments"):
        m.validate_request(_environment_request(
            root, "environment_provision", label="panel", environment="preview",
            paths=["/private/var/db/app-environments/panel/x"]) | {"component": "host-services"},
            501, policy, now=now)


def test_diagnostics_are_redacted_to_fixed_fields(monkeypatch):
    class Result:
        returncode = 0
        stdout = "state = running\npid = 4242\nlast exit code = 0\n  path = /Users/x/.env SECRET\n"

    monkeypatch.setattr(m.subprocess, "run",
                        lambda *a, **k: Result())
    out = m._bounded_launchctl_print("web")
    assert set(out) == {"label", "state", "exit_code", "pid", "last_exit_code"}
    assert out["pid"] == 4242 and out["last_exit_code"] == 0
    assert "SECRET" not in json.dumps(out)


def test_service_restart_targets_are_authorizable(tmp_path):
    policy = m.default_policy([501], 501)
    m.bootstrap_state(tmp_path / "state", policy)
    stored = m.read_policy(tmp_path / "state")
    assert "agent" in stored["components"] and "macci" in stored["components"]
    now = int(time.time())
    request = {"schema": 1, "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (3, 4, 5, 6, 7),
               "action": "service_restart", "component": "macci",
               "created_at": now - 10, "expires_at": now + 60,
               "policy_version": 1, "nonce": "n" * 16}
    action, component, fields = m.validate_request(request, 501, stored, now=now)
    assert (action, component) == ("service_restart", "macci")


def test_non_root_request_requires_explicit_policy_version(monkeypatch):
    monkeypatch.delenv("MAINTENANCE_TEST", raising=False)
    monkeypatch.setattr(m.os, "geteuid", lambda: 501)
    with pytest.raises(m.MaintenanceError, match="policy_version"):
        m.request("diagnostics", "host-services")


def test_authorize_prepares_state_before_the_service_boots(tmp_path, monkeypatch):
    """The LaunchDaemon starts on bootstrap and needs its state root first."""
    calls = []
    monkeypatch.setattr(m, "stage_maintenance", lambda *a, **k: calls.append("stage"))
    monkeypatch.setattr(m, "bootstrap_state", lambda root, policy: calls.append("bootstrap"))
    monkeypatch.setattr(m, "install_service_definition", lambda source: calls.append("service"))
    monkeypatch.setattr(m, "policy_path", lambda root: tmp_path / "missing-policy")
    monkeypatch.setattr(m, "read_policy", lambda root: {})
    monkeypatch.setattr(m, "STATE_ROOT", tmp_path / "state")
    runtime_root = tmp_path / "runtime"
    (runtime_root / "app").mkdir(parents=True)
    (runtime_root / "app" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(m, "_artifact", lambda root, files=None: ("a" * 64, None))
    monkeypatch.setattr(m, "agent_install", object())
    def fake_health(*a, **k):
        calls.append("health")
        return {"accepted": True}
    monkeypatch.setattr(m, "request", fake_health)
    monkeypatch.setattr(m.os, "geteuid", lambda: 0)
    digest = m.authorize([501], 501)
    assert calls[:3] == ["stage", "bootstrap", "service"]
    assert calls.index("service") < calls.index("health")
    assert digest["authorized_uids"][:2] == [0, 501] or 501 in digest["authorized_uids"]


def test_environment_backup_and_restore_drill(tmp_path, monkeypatch):
    """Backup -> mutate -> restore -> verify is the recorded recovery drill."""
    root = tmp_path / "state"
    policy = m.default_policy([501], 501)
    policy["actions"] = sorted(set(policy["actions"]) | {"environment_backup", "environment_restore"})
    m.bootstrap_state(root, policy)
    policy = m.read_policy(root)
    now = int(time.time())
    monkeypatch.setattr(m, "ENVIRONMENT_ROOT", tmp_path / "environments")
    workspace = tmp_path / "environments/panel/panel-main"
    workspace.mkdir(parents=True)
    (workspace / "app.txt").write_text("original")
    backup_request = _environment_request(root, "environment_backup", label="panel",
                                          environment="main", paths=[str(workspace)])
    _, _, fields = m.validate_request(backup_request, 501, policy, now=now)
    backup = m._environment_backup(fields)["backups"][0]
    assert Path(backup).is_dir()
    # Mutate the workspace, then restore the verified backup.
    (workspace / "app.txt").write_text("mutated")
    (workspace / "stray.txt").write_text("x")
    restore_request = _environment_request(root, "environment_restore", label="panel",
                                           environment="main", paths=[str(workspace)],
                                           backup=backup)
    _, _, fields = m.validate_request(restore_request, 501, policy, now=now)
    result = m._environment_restore(fields)
    assert (workspace / "app.txt").read_text() == "original"
    assert not (workspace / "stray.txt").exists()
    assert result["restored"] == [str(workspace)]
    # A restore source outside the application root is refused.
    with pytest.raises(m.MaintenanceError, match="escapes"):
        m.validate_request(_environment_request(root, "environment_restore", label="panel",
                                                environment="main", paths=[str(workspace)],
                                                backup="/etc"), 501, policy, now=now)


def test_runtime_digest_check_fails_closed(monkeypatch):
    policy = {"trusted_digests": {"agent-runtime": "a" * 64}}
    monkeypatch.setattr(m, "_agent_runtime_artifact", lambda root: "b" * 64)
    with pytest.raises(m.MaintenanceError, match="cannot be verified|does not match"):
        m._runtime_digest_check(policy)


def test_runtime_switch_rejects_unknown_generation_and_missing_rollback(monkeypatch):
    policy = {"trusted_digests": {"agent-runtime": "a" * 64}}
    class Installer:
        LABEL = "com.layho.base-agent"
        SOCK = "/tmp/agent.sock"
        @staticmethod
        def reload_launchd_service(label):
            return True
        @staticmethod
        def verify_health(sock, digest):
            return True
    monkeypatch.setattr(m, "agent_install", Installer())
    monkeypatch.setattr(m, "_runtime_digest_check", lambda policy: "a" * 64)
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", __import__("pathlib").Path("/nonexistent-agent-root"))
    with pytest.raises(m.MaintenanceError, match="already at the requested generation"):
        m._runtime_switch(policy, "a" * 64)
    with pytest.raises(m.MaintenanceError, match="known-good"):
        m._runtime_switch(policy, "", rollback=True)


def test_runtime_switch_activates_the_requested_generation(monkeypatch, tmp_path):
    policy = {"trusted_digests": {"agent-runtime": "a" * 64}}
    calls = []
    class Installer:
        LABEL = "com.layho.base-agent"
        SOCK = tmp_path / "agent.sock"
        @staticmethod
        def reload_launchd_service(label):
            calls.append(("reload", label))
        @staticmethod
        def verify_health(sock, digest):
            calls.append(("health", digest))
            return True
        @staticmethod
        def activate(root, generation, reloaded, health):
            calls.append(("activate", generation))
            return health(generation)
    monkeypatch.setattr(m, "agent_install", Installer())
    monkeypatch.setattr(m, "_runtime_digest_check", lambda policy: "a" * 64)
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", tmp_path)
    result = m._runtime_switch(policy, "c" * 64)
    assert result == {"generation": "c" * 64, "rollback": False}
    assert ("reload", "system/com.layho.base-agent") in calls
    assert ("activate", "c" * 64) in calls
    assert ("health", "c" * 64) in calls
def test_cross_uid_denial_is_audited(tmp_path):
    """An unauthorized peer uid is refused and recorded with that uid."""
    root = tmp_path / "state"
    m.bootstrap_state(root, m.default_policy([501], 501))
    policy = m.read_policy(root)
    now = int(time.time())
    request = {"schema": 1, "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (9, 9, 9, 9, 9),
               "action": "diagnostics", "component": "host-services",
               "created_at": now - 10, "expires_at": now + 60,
               "policy_version": policy["version"], "nonce": "n" * 16}
    with pytest.raises(m.MaintenanceError, match="not authorized"):
        m.validate_request(request, 99999, policy, now=now)
    m.audit_denial(99999, "peer uid is not authorized", root=root)
    db = m.open_ledger(root)
    rows = db.execute("SELECT action, status, detail FROM audits WHERE action='denied'").fetchall()
    db.close()
    assert rows and "uid=99999" in rows[0]["detail"]
    assert rows[0]["status"] == "refused"


def test_replay_transaction_id_is_rejected(tmp_path):
    root = tmp_path / "state"
    m.bootstrap_state(root, m.default_policy([501], 501))
    policy = m.read_policy(root)
    now = int(time.time())
    request = {"schema": 1, "transaction_id": UUID_TEXT, "action": "diagnostics",
               "component": "host-services", "created_at": now - 10,
               "expires_at": now + 60, "policy_version": policy["version"],
               "nonce": "n" * 16}
    db = m.open_ledger(root)
    db.execute("INSERT INTO transactions (id, action, component, created, expires, peer_uid, status)"
               " VALUES (?, 'diagnostics', 'host-services', ?, ?, 501, 'completed')",
               (UUID_TEXT, now - 10, now + 60))
    db.commit()
    db.close()
    with pytest.raises(m.MaintenanceError, match="already used"):
        m.serve_request(request, 501, root=root)


def test_service_domain_separates_system_and_operator_agents(monkeypatch):
    monkeypatch.setattr(m, "_operator_uid", lambda: 501)
    assert m._service_domain("agent") == "system"
    assert m._service_domain("codex-executor") == "system"
    assert m._service_domain("macci") == "gui/501"
    assert m._service_domain("preview-merge") == "gui/501"
    monkeypatch.setattr(m, "_operator_uid", lambda: None)
    with pytest.raises(m.MaintenanceError, match="operator identity"):
        m._service_domain("macci")
def test_runtime_digest_check_reads_the_selected_generation(monkeypatch, tmp_path):
    policy = {"trusted_digests": {"agent-runtime": "a" * 64}}
    received = {}
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", tmp_path)
    (tmp_path / ("a" * 64)).mkdir()
    (tmp_path / "current").symlink_to(tmp_path / ("a" * 64), target_is_directory=True)
    monkeypatch.setattr(m, "_agent_runtime_artifact", lambda root: (received.update(root=str(root)), "a" * 64)[1])
    assert m._runtime_digest_check(policy) == "a" * 64
    assert received["root"].endswith("/current")


def test_runtime_digest_check_rejects_a_generation_mismatch(monkeypatch, tmp_path):
    policy = {"trusted_digests": {"agent-runtime": "b" * 64}}
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", tmp_path)
    (tmp_path / ("a" * 64)).mkdir()
    (tmp_path / "current").symlink_to(tmp_path / ("a" * 64), target_is_directory=True)
    monkeypatch.setattr(m, "_agent_runtime_artifact", lambda root: "c" * 64)
    with pytest.raises(m.MaintenanceError, match="does not match its selection"):
        m._runtime_digest_check(policy)


def test_legacy_maintenance_installer_verifies_both_lifecycle_modules(tmp_path, monkeypatch):
    paths = ("app/__init__.py", "deploy/agent_service/application_lifecycle.py",
             "deploy/agent_service/hostops_lifecycle.py")
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# " + name)
    approved = m._artifact(tmp_path, paths)[0]
    monkeypatch.setattr(m.agent_install, "FILES", paths[:1])
    monkeypatch.setattr(m, "_selected_runtime", lambda: (tmp_path, approved))
    policy = {"trusted_digests": {"agent-runtime": approved}}
    assert m._runtime_digest_check(policy) == approved

    (tmp_path / paths[1]).unlink()
    with pytest.raises(m.MaintenanceError, match="does not match its selection"):
        m._runtime_digest_check(policy)


def test_runtime_digest_check_rejects_an_unmanaged_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", tmp_path)
    (tmp_path / "not-a-generation").mkdir()
    with pytest.raises(m.MaintenanceError, match="cannot be verified"):
        m._selected_runtime()


def test_lifecycle_status_is_scoped_to_controller_app_generation_and_service(tmp_path, monkeypatch):
    repository = "owner/sample"
    app_id = m.hashlib.sha256(repository.encode()).hexdigest()
    request = {"schema": 2, "request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.status", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "web", "policy_revision": 2}
    registry = {"revision": 2, "controller_uid": 789, "applications": {
        app_id: {"repository": repository, "environments": {
            "preview": {"generation": 4, "state": "active", "services": ["web"]},
            "main": {"generation": 4, "state": "revoked", "services": ["web"]},
        }}}}
    observed = []
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: registry)
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(tmp_path / "receipts.db"))
    def observe(label, *, strict):
        observed.append((label, strict))
        return {"label": label, "state": "loaded", "pid": 123}
    monkeypatch.setattr(m, "_bounded_launchctl_print", observe)
    expected = (
        ({"environment": "main"}, 789, "RESOURCE_MISMATCH"),
        ({"app_id": "a" * 64}, 789, "RESOURCE_MISMATCH"),
        ({"generation": 3}, 789, "GENERATION_STALE"),
        ({"resource_id": "db"}, 789, "RESOURCE_MISMATCH"),
        ({"policy_revision": 1}, 789, "POLICY_STALE"),
        ({"operation": "service.install"}, 789, "AUTH_DENIED"),
        ({"operation": "shell.execute"}, 789, "OPERATION_UNAVAILABLE"),
        ({"path": "/not/client/controlled"}, 789, "INVALID_REQUEST"),
        ({"uid": 789}, 789, "INVALID_REQUEST"),
        ({}, 501, "AUTH_DENIED"),
    )
    for change, peer, code in expected:
        result = m.serve_request({**request, **change}, peer, root=tmp_path)
        assert result == {"schema": 2, "accepted": False, "code": code}
    assert observed == []
    result = m.serve_request(request, 789, root=tmp_path)
    assert result["accepted"] and result["code"] == "OK"
    assert result["observation"]["pid"] == 123
    assert m.serve_request(request, 789, root=tmp_path) == result
    lookup = {**request, "operation": "request.status", "correlation_id": str(uuid.uuid4())}
    assert m.serve_request(lookup, 789, root=tmp_path)["receipt"] == result
    assert m.serve_request({**request, "correlation_id": str(uuid.uuid4())}, 789, root=tmp_path)["code"] == "REQUEST_CONFLICT"
    assert observed == [(f"com.appinit.{app_id[:12]}.preview.web", True)]
    pending = {**request, "request_id": str(uuid.uuid4())}
    def interrupt(*_args, **_kwargs):
        raise OSError("simulated interruption")
    monkeypatch.setattr(m, "_bounded_launchctl_print", interrupt)
    assert m.serve_request(pending, 789, root=tmp_path)["code"] == "UNKNOWN_OUTCOME"
    assert m.serve_request({**pending, "operation": "request.status"},
                           789, root=tmp_path)["code"] == "UNKNOWN_OUTCOME"
    assert m.serve_request(pending, 789, root=tmp_path)["code"] == "UNKNOWN_OUTCOME"


def test_lifecycle_registry_absent_and_symlink_fail_closed(tmp_path):
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._read_lifecycle_registry(tmp_path / "missing")
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._read_lifecycle_registry(alias)
    with pytest.raises(m.LifecycleRequestError, match="INVALID_REQUEST"):
        json.loads('{"operation":"service.status","operation":"service.install"}',
                   object_pairs_hook=m._strict_object)


def test_application_transport_rejects_legacy_requests_and_inverse(tmp_path, monkeypatch):
    import socket

    calls = []
    monkeypatch.setattr(m, "serve_request", lambda *args, **kw: calls.append(args))
    monkeypatch.setattr(m, "audit_denial", lambda *args, **kw: None)
    for lifecycle, document in ((True, make_request()), (False, {"schema": 2})):
        server, client = socket.socketpair()
        with client:
            client.sendall(json.dumps(document).encode() + b"\n")
            m._handle_connection(server, tmp_path, lifecycle=lifecycle)
            response = json.loads(client.recv(4096))
        assert response["accepted"] is False
        assert response.get("code", response.get("detail")) == "PROTOCOL_UNSUPPORTED"
    assert calls == []


def test_lifecycle_policy_cannot_drop_or_reuse_a_revoked_generation():
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    retired = {"generation": 3, "state": "revoked", "services": ["web"]}
    def registry(env):
        return {"revision": 5, "controller_uid": 789,
                "applications": {app_id: {"repository": repo, "environments": env}}}

    old = m._validate_lifecycle_registry(registry({"preview": retired}))
    for changed in ({}, {"preview": {**retired, "state": "active"}},
                    {"preview": {**retired, "generation": 2}}):
        with pytest.raises(m.LifecycleRequestError, match="GENERATION_STALE"):
            m._check_lifecycle_registry_transition(old, registry(changed))
    m._check_lifecycle_registry_transition(
        old, registry({"preview": {**retired, "generation": 4, "state": "active"}}))
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._validate_lifecycle_registry(registry({"preview": {**retired, "services": ["hostops"]}}))


def test_lifecycle_policy_writer_rejects_nonroot_before_opening_a_file(tmp_path, monkeypatch):
    monkeypatch.setattr(m.os, "geteuid", lambda: 501)
    with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
        m.replace_lifecycle_registry(tmp_path / "missing", root=tmp_path)


def test_lifecycle_restart_receipt_does_not_repeat_the_service_operation(tmp_path, monkeypatch):
    repository = "owner/restartable"
    app_id = m.hashlib.sha256(repository.encode()).hexdigest()
    request = {"schema": 2, "request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.restart", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "web", "policy_revision": 2}
    env = {"generation": 4, "state": "active", "services": ["web"]}
    registry = {"revision": 2, "controller_uid": 789, "applications": {
        app_id: {"repository": repository, "environments": {"preview": env}},
    }}
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: registry)
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(tmp_path / "receipts.db"))
    calls = []
    def restart(*args):
        calls.append(args)
        return {"label": f"com.appinit.{app_id[:12]}.preview.web", "state": "loaded", "pid": 456}
    monkeypatch.setattr(m, "_execute_registered_control", restart)
    assert m.serve_request(request, 789, root=tmp_path)["code"] == "AUTH_DENIED"
    assert not calls
    env["restart"] = {"web": "a" * 64}
    m._validate_lifecycle_registry(registry)
    first = m.serve_request(request, 789, root=tmp_path)
    assert first["accepted"] and first["observation"]["pid"] == 456
    assert m.serve_request(request, 789, root=tmp_path) == first
    assert len(calls) == 1


def test_lifecycle_discovery_distinguishes_absent_from_unsafe(tmp_path, monkeypatch):
    endpoint = tmp_path / "lifecycle.sock"
    monkeypatch.setattr(m, "LIFECYCLE_SOCKET", endpoint)
    assert m.lifecycle_transport_status()["transport"] == "not_installed"
    endpoint.touch()
    assert m.lifecycle_transport_status()["transport"] == "unsafe"


@pytest.mark.parametrize(("operation", "initial", "final", "command", "state"), [
    ("start", {"state": "not_loaded"}, {"state": "loaded", "username": "app", "pid": 2},
     ["bootstrap", "system", "/Library/LaunchDaemons/com.appinit.0123456789ab.web.plist"], "loaded"),
    ("stop", {"state": "loaded", "username": "app", "pid": 1}, {"state": "not_loaded"},
     ["bootout", "system/com.appinit.0123456789ab.web"], "not_loaded"),
    ("restart", {"state": "loaded", "username": "other", "pid": 1}, {}, None, "failed"),
    ("restart", {"state": "loaded", "username": "app", "pid": 1},
     {"state": "loaded", "username": "app", "pid": 1},
     ["kickstart", "-k", "system/com.appinit.0123456789ab.web"], "unknown"),
])
def test_control_uses_fixed_launchd_targets_and_checks_postconditions(
        monkeypatch, operation, initial, final, command, state):
    from types import SimpleNamespace

    readings = iter((initial, final))
    commands = []
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda *_args, **_kwargs: next(readings))
    def launch(args, **_kwargs):
        commands.append(args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(m.subprocess, "run", launch)
    assert m._control_lifecycle_service(operation, "com.appinit.0123456789ab.web", "app")["state"] == state
    assert commands == ([] if command is None else [["/bin/launchctl", *command]])


def test_service_template_uses_registered_nonroot_account_and_fixed_preview_command(monkeypatch):
    import plistlib
    import pwd
    import stat
    from types import SimpleNamespace

    app_id = m.hashlib.sha256(b"owner/sample").hexdigest()
    label = f"com.appinit.{app_id[:12]}.preview.db"
    request = {"app_id": app_id, "environment": "preview", "resource_id": "db"}
    env = {"generation": 1, "state": "active", "services": ["db"],
           "template": {"uid": 501, "port": 22311}, "install": {"db": "template"}}
    registry = {"controller_uid": 789, "revision": 1, "applications": {
        app_id: {"repository": "owner/sample", "environments": {"preview": env}}}}
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(
        pw_uid=uid, pw_name="app-owner", pw_dir="/Users/app-owner"))
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_uid=501, st_mode=stat.S_IFDIR | 0o750))
    raw, account = m._service_template(m._validate_lifecycle_registry(registry), request, label)
    spec = plistlib.loads(raw)
    assert account == spec["UserName"] == "app-owner"
    assert spec["WorkingDirectory"] == "/Users/app-owner/Projects/app-init/owner--sample-preview"
    assert spec["EnvironmentVariables"]["APP_INIT_PORT"] == "22311"
    assert spec["ProgramArguments"][-3:] == ["/private/tmp/" + label.removesuffix(".db"),
                                            "/opt/homebrew/bin/postgres",
                                            spec["WorkingDirectory"] + "/.postgres"]
    assert "StandardOutPath" not in spec and "StandardErrorPath" not in spec
    assert spec["ProgramArguments"][4:6] == [spec["WorkingDirectory"] + "/logs/" + label + suffix
                                             for suffix in (".out", ".err")]
    env["template"]["uid"] = 0
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._validate_lifecycle_registry(registry)


def test_cleanup_only_accepts_the_approved_request_and_exact_revoked_resource():
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    request_id = str(uuid.uuid4())
    request = {"schema": 2, "request_id": request_id, "correlation_id": str(uuid.uuid4()),
               "operation": "resource.cleanup", "app_id": app_id, "environment": "preview",
               "generation": 2, "resource_id": "coordinator-runtime", "policy_revision": 4}
    permit = {"request_id": request_id, "device": 1, "inode": 500, "uid": 501}
    env = {"generation": 2, "state": "revoked", "services": [], "cleanup": permit}
    registry = {"revision": 4, "controller_uid": 789, "applications": {
        app_id: {"repository": repo, "environments": {"preview": env}}}}
    m._validate_lifecycle_registry(registry)
    m._validate_lifecycle_status_request(request)
    assert m._authorized_lifecycle_label(request, 789, registry) == "coordinator-runtime"
    with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
        m._authorized_lifecycle_label({**request, "request_id": str(uuid.uuid4())}, 789, registry)
    with pytest.raises(m.LifecycleRequestError, match="INVALID_REQUEST"):
        m._validate_lifecycle_status_request({**request, "resource_id": "web"})
    env["state"] = "active"
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._validate_lifecycle_registry(registry)


def test_cleanup_preserves_nonempty_and_other_app_directories(tmp_path, monkeypatch):
    from types import SimpleNamespace

    automation = tmp_path / "automation"
    automation.mkdir()
    current = automation / "sample"
    current.mkdir()
    other = automation / "other"
    other.mkdir()
    keep = current / "application-data"
    keep.write_text("preserved")
    (tmp_path / ".lifecycle-policy.lock").touch()
    info = current.stat()
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    request = {"schema": 2, "app_id": app_id, "environment": "preview", "generation": 2,
               "operation": "resource.cleanup", "resource_id": "coordinator-runtime",
               "request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()), "policy_revision": 4}
    permit = {"request_id": request["request_id"], "device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid}
    registry = {"revision": 4, "controller_uid": 789, "applications": {
        app_id: {"repository": repo, "environments": {"preview": {
            "generation": 2, "state": "revoked", "services": [], "cleanup": permit}}}}}
    original_fstat = os.fstat
    monkeypatch.setattr(m, "LIFECYCLE_COORDINATOR_ROOT", automation)
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: registry)
    def fstat(fd):
        real = original_fstat(fd)
        return SimpleNamespace(st_uid=0, st_mode=real.st_mode, st_dev=real.st_dev)
    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fstat", fstat)
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_NOT_EMPTY"):
            m._cleanup_coordinator(request, 789, tmp_path)
        assert keep.read_text() == "preserved"
        keep.unlink()
        assert m._cleanup_coordinator(request, 789, tmp_path)["state"] == "removed"
    assert not current.exists()
    assert other.is_dir()


def test_host_owner_cannot_delegate_a_resource_outside_the_installed_policy():
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    env = {"generation": 3, "state": "active", "services": ["web", "db"],
           "restart": {"web": "a" * 64}}
    registry = {"revision": 11, "controller_uid": 499,
                "applications": {app_id: {"repository": repo, "environments": {"main": env}}}}
    grant = {"fingerprint": "a" * 64, "repository": repo, "environment": "main",
             "generation": 3, "revision": 11, "expires_at": 180,
             "permissions": {"service.restart": ["web"]}}
    assert m._validated_controller_delegations([grant], registry, 100) == [grant]
    for operation, resources in (("service.restart", ["db"]), ("service.install", ["web"]),
                                 ("resource.cleanup", ["coordinator-runtime"])):
        with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
            m._validated_controller_delegations([{**grant, "permissions": {operation: resources}}],
                                                 registry, 100)
    with pytest.raises(m.LifecycleRequestError, match="GENERATION_STALE"):
        m._validated_controller_delegations([{**grant, "generation": 2}], registry, 100)


def test_renewal_only_refreshes_approved_unexpired_owner_scope():
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    now = 300000
    env = {"generation": 2, "state": "active", "services": ["web"]}
    registry = {"revision": 11, "controller_uid": 499, "applications": {
        app_id: {"repository": repo, "environments": {"main": env}}}}
    grant = {"fingerprint": "a" * 64, "repository": repo, "environment": "main",
             "generation": 2, "revision": 11, "expires_at": now - 1,
             "renew_until": now + m.DELEGATION_TTL + 20, "permissions": {"service.status": ["web"]}}
    expected = {**grant, "expires_at": now + m.DELEGATION_TTL}
    legacy = {k: v for k, v in grant.items() if k != "renew_until"}
    assert m._renewal_projection([grant], registry, now) == [expected]
    assert m._renewal_projection([expected], registry, now + 1) == [expected]
    assert m._renewal_projection([legacy], registry, now) == [legacy]
    for change in ({"generation": 1}, {"revision": 10}, {"environment": "preview"},
                   {"repository": "owner/other"}, {"renew_until": now - 1}):
        record = {**grant, **change}
        assert m._renewal_projection([record], registry, now) == [record]
    shortened = {**grant, "renew_until": now + 30}
    assert m._renewal_projection([shortened], registry, now) == [{**shortened, "expires_at": now + 30}]
    with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
        m._renewal_projection([{**grant, "permissions": {"service.status": ["db"]}}], registry, now)
    env["state"] = "revoked"
    assert m._renewal_projection([grant], registry, now) == [grant]


def test_controller_delegation_retry_preserves_previous_snapshot_on_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "grants.json"
    path.write_bytes(b"previous")

    def fail_acl(*args):
        raise m.LifecycleRequestError("UNAVAILABLE")

    monkeypatch.setattr(m, "_set_lifecycle_acl", fail_acl)
    with pytest.raises(m.LifecycleRequestError, match="UNAVAILABLE"):
        m._write_controller_delegations(path, b"updated", "_baseagent")
    assert path.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [path]
    monkeypatch.setattr(m, "_set_lifecycle_acl", lambda *_: None)
    m._write_controller_delegations(path, b"updated", "_baseagent")
    assert path.read_bytes() == b"updated"


def test_daemon_renewal_waits_for_the_host_runtime_trust_cutover(tmp_path, monkeypatch):
    grant_dir = tmp_path / "config"
    grant_dir.mkdir()
    path = grant_dir / "hostops-lifecycle.json"
    path.write_text('[{"expires_at":1}]')
    path.chmod(0o600)
    policy_lock = m._lifecycle_policy_lock(tmp_path)
    policy_lock.touch()
    monkeypatch.setattr(m, "CONTROLLER_DELEGATIONS", path)
    monkeypatch.setattr(m.os, "geteuid", lambda: 0)

    def root_owned(info):
        values = list(info)
        values[4] = 0
        return os.stat_result(values)

    original_lstat, original_fstat = Path.lstat, os.fstat
    monkeypatch.setattr(Path, "lstat", lambda item: root_owned(original_lstat(item)))
    monkeypatch.setattr(os, "fstat", lambda fd: root_owned(original_fstat(fd)))
    monkeypatch.setattr(m, "_effective_lifecycle_registry", lambda root: {"controller_uid": 499})
    monkeypatch.setattr(m, "_renewal_projection", lambda *_: [{"expires_at": 200}])
    policy = {"trusted_digests": {"maintenance-entry": "approved-entry", "agent-runtime": "previous"}}
    monkeypatch.setattr(m, "read_policy", lambda root: policy)
    monkeypatch.setattr(m, "_controller_account", lambda uid: "_baseagent")
    monkeypatch.setattr(m, "_set_lifecycle_acl", lambda *_: None)

    def verify_runtime(policy):
        if policy["trusted_digests"]["agent-runtime"] != "running":
            raise m.MaintenanceError("agent runtime digest does not match the authorized policy")

    monkeypatch.setattr(m, "_runtime_digest_check", verify_runtime)
    with pytest.raises(m.LifecycleRequestError, match="POLICY_STALE"):
        m._renew_controller_delegations(tmp_path, "old-entry")
    with pytest.raises(m.MaintenanceError, match="agent runtime digest"):
        m._renew_controller_delegations(tmp_path, "approved-entry")
    assert json.loads(path.read_text()) == [{"expires_at": 1}]
    policy["trusted_digests"]["agent-runtime"] = "running"
    assert m._renew_controller_delegations(tmp_path, "approved-entry") == 1
    assert m._renew_controller_delegations(tmp_path, "approved-entry") == 0
    assert json.loads(path.read_text()) == [{"expires_at": 200}]


def test_registration_authorization_checks_live_scope_before_business_write(tmp_path, monkeypatch):
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    operation_id = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12
    env = {"generation": 4, "state": "active", "services": [],
           "registration": {"request_id": operation_id, "provider": "gitea",
                            "forge_instance": "http://127.0.0.1:3000/api/v1"}}
    registry = {"revision": 2, "controller_uid": 499, "applications": {
        app_id: {"repository": repo, "environments": {"preview": env}},
    }}
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: m._validate_lifecycle_registry(registry))
    request = {"schema": 2, "request_id": operation_id, "correlation_id": operation_id,
               "operation": "agent.register", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "registration", "policy_revision": 2}
    assert m.serve_request(request, 499, root=tmp_path)["accepted"]
    assert m.serve_request(request, 498, root=tmp_path)["code"] == "AUTH_DENIED"
    assert m.serve_request({**request, "operation": "agent.credential"}, 499, root=tmp_path)["code"] == "AUTH_DENIED"
    assert m.serve_request({**request, "generation": 3}, 499, root=tmp_path)["code"] == "GENERATION_STALE"
    env.pop("registration")
    env["state"] = "revoked"
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "AUTH_DENIED"
    registry["revision"] = 3
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "POLICY_STALE"


def test_detached_controller_cannot_start_a_previously_queued_write(tmp_path, monkeypatch):
    import socket

    (tmp_path / ".lifecycle-policy.lock").touch()
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: pytest.fail("authorization reached"))
    controller, server = socket.socketpair()
    with server, controller:
        server.settimeout(1)
        m._require_lifecycle_connection(server)
        assert server.gettimeout() == 1
        controller.close()
        with pytest.raises(m.LifecycleRequestError, match="CONTROLLER_DISCONNECTED"):
            m._execute_registered_control({}, 499, tmp_path, server)
        with pytest.raises(m.LifecycleRequestError, match="CONTROLLER_DISCONNECTED"):
            m._cleanup_coordinator({}, 499, tmp_path, server)


def test_plan_existing_service_refuses_unmanaged_definition(tmp_path, monkeypatch):
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    label = f"com.appinit.{app_id[:12]}.web"
    policy = {"revision": 2, "controller_uid": 499, "applications": {
        app_id: {"repository": repo, "environments": {"main": {
            "generation": 4, "state": "active", "services": ["web"], "install": {"web": "template"},
            "template": {"uid": 501, "port": 19101},
        }}},
    }}
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: m._validate_lifecycle_registry(policy))
    monkeypatch.setattr(m, "LIFECYCLE_LAUNCHD", tmp_path)
    monkeypatch.setattr(m, "_service_template", lambda *args, **kw: (b"approved", "application"))
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda *args, **kw: {"state": "not_loaded"})
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: pytest.fail("plan wrote a receipt"))
    monkeypatch.setattr(m, "_check_service_binding", lambda *args, **kwargs: None)
    request_id = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12
    request = {"schema": 2, "request_id": request_id, "correlation_id": request_id,
               "operation": "service.plan", "app_id": app_id, "environment": "main",
               "generation": 4, "resource_id": "web", "policy_revision": 2}
    assert m.serve_request(request, 499, root=tmp_path)["observation"] == {
        "label": label, "state": "not_loaded", "uid": 501, "port": 19101, "action": "install"}
    removal = {**request, "operation": "service.uninstall.plan"}
    assert m.serve_request(removal, 499, root=tmp_path)["code"] == "AUTH_DENIED"
    policy["applications"][app_id]["environments"]["main"]["uninstall"] = {"web": "template"}
    assert m.serve_request(removal, 499, root=tmp_path)["observation"]["action"] == "uninstall"
    assert list(tmp_path.iterdir()) == []
    new = tmp_path / (label + ".plist")
    new.write_text("unmanaged")
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "RESOURCE_MISMATCH"
    assert m.serve_request(removal, 499, root=tmp_path)["code"] == "RESOURCE_MISMATCH"
    assert new.read_text() == "unmanaged"
    environments = policy["applications"][app_id]["environments"]
    environments["preview"] = environments["main"]
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "UNAVAILABLE"


def test_service_definition_binding_prevents_next_generation_from_adopting_or_removing_old_job(tmp_path, monkeypatch):
    ledger = tmp_path / "bindings.db"

    def open_ledger(root):
        db = sqlite3.connect(ledger)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(m, "_open_lifecycle_ledger", open_ledger)
    current = {"app_id": "a" * 64, "environment": "preview", "generation": 4}
    successor = {**current, "generation": 5}
    label = "com.appinit.aaaaaaaaaaaa.preview.db"
    digest = "b" * 64
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._bind_template_service(tmp_path, current, label, digest, definition_exists=True, install=True)
    m._bind_template_service(tmp_path, current, label, digest, definition_exists=False, install=True)
    m._bind_template_service(tmp_path, current, label, digest, definition_exists=True, install=True)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._bind_template_service(tmp_path, successor, label, digest, definition_exists=True, install=True)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._bind_template_service(tmp_path, successor, label, digest, definition_exists=False, release=True)
    m._bind_template_service(tmp_path, current, label, digest, definition_exists=False, release=True)
    m._bind_template_service(tmp_path, successor, label, digest, definition_exists=False, install=True)


def test_legacy_automation_jobs_are_preview_only_and_require_an_exact_removal_grant(tmp_path, monkeypatch):
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    env = {"generation": 4, "state": "active", "services": ["agent-poll"],
           "uninstall": {"agent-poll": "b" * 64}}
    app = {"repository": repo, "environments": {"preview": env}}
    registry = {"revision": 2, "controller_uid": 499, "applications": {app_id: app}}
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: m._validate_lifecycle_registry(registry))
    monkeypatch.setattr(m, "LIFECYCLE_LAUNCHD", tmp_path)
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda *args, **kwargs: {"state": "not_loaded"})
    monkeypatch.setattr(m, "_check_service_binding", lambda *args, **kwargs: None)
    request_id = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12
    request = {"schema": 2, "request_id": request_id, "correlation_id": request_id,
               "operation": "service.uninstall.plan", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "agent-poll", "policy_revision": 2}
    assert m.serve_request(request, 499, root=tmp_path)["observation"]["label"] == (
        "com.layho.base-agent.preview-poll.sample")
    assert m.serve_request({**request, "operation": "service.install"}, 499, root=tmp_path)["code"] == "AUTH_DENIED"
    assert m.serve_request({**request, "resource_id": "agent-project"}, 499, root=tmp_path)[
        "code"] == "RESOURCE_MISMATCH"
    env["uninstall"]["agent-poll"] = "template"
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "UNAVAILABLE"
    env["uninstall"]["agent-poll"] = "b" * 64
    app["environments"]["main"] = env
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "UNAVAILABLE"


def test_uninstall_plan_checks_legacy_live_binding_once_with_explicit_requirement(tmp_path, monkeypatch):
    label = "com.appinit.0123456789ab.web"
    (tmp_path / (label + ".plist")).touch()
    request = {"operation": "service.uninstall.plan", "app_id": "a" * 64,
               "environment": "main", "resource_id": "web"}
    digest = "b" * 64
    registry = {"controller_uid": 499, "applications": {request["app_id"]: {
        "environments": {"main": {"uninstall": {"web": digest}}},
    }}}
    calls = []

    def binding(root, actual_request, actual_label, actual_digest, *, require_binding):
        calls.append((root, actual_request, actual_label, actual_digest, require_binding))

    monkeypatch.setattr(m, "LIFECYCLE_LAUNCHD", tmp_path)
    monkeypatch.setattr(m, "_check_service_binding", binding)
    monkeypatch.setattr(m, "_registered_service_user", lambda *_args: "layho")
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda *_args, **_kwargs: {"state": "loaded", "username": "layho"})
    assert m._plan_registered_service(request, label, registry, tmp_path) == {
        "label": label, "state": "loaded", "action": "uninstall",
    }
    assert calls == [(tmp_path, request, label, digest, False)]


@pytest.mark.parametrize(("policy_state", "tracked"), [("active", False), ("revoked", False), ("active", True)])
def test_credential_purge_uses_only_the_approved_file_and_nonroot_execution(tmp_path, monkeypatch, policy_state, tracked):
    import pwd
    import subprocess
    from types import SimpleNamespace

    root = tmp_path.resolve()
    directory = root / "apps"
    directory.mkdir(mode=0o700)
    target = directory / "sample-forge.token"
    other = directory / "other-forge.token"
    for file in (target, other):
        file.touch(mode=0o600)
    repo = "owner/sample"
    app_id = m.hashlib.sha256(repo.encode()).hexdigest()
    request_id = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12
    previous = target.stat()
    permit = {"request_id": request_id, "device": previous.st_dev, "inode": previous.st_ino, "uid": previous.st_uid}
    registry = {"revision": 2, "controller_uid": 499, "applications": {
        app_id: {"repository": repo, "environments": {
            "preview": {"generation": 4, "state": policy_state, "services": [],
                        "purge_resources": {"agent-forge-token": permit}},
        }},
    }}
    request = {"schema": 2, "request_id": request_id, "correlation_id": request_id,
               "operation": "resource.cleanup", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "agent-forge-token", "policy_revision": 2}
    (root / ".lifecycle-policy.lock").touch()
    monkeypatch.setattr(m, "LIFECYCLE_AGENT_FILES", directory)
    monkeypatch.setattr(m, "LIFECYCLE_LAUNCHD", root)
    state = "running"
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda *args, **kwargs: {"state": state})
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(tmp_path / "inventory.db"))
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: m._validate_lifecycle_registry(registry))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    if tracked:
        prepare_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        scope = registry["applications"][app_id]["environments"]["preview"]
        scope["automation"] = {"prepare_id": prepare_id, "runtime": "a" * 64, "material": "b" * 64,
                               "forge_instance": "http://127.0.0.1:3000/api/v1"}
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            m._write_inventory_file(root, fd, target.name, pwd.getpwnam("_basepreview"), b"rotated\n",
                                    0o600, {**request, "request_id": prepare_id},
                                    request["resource_id"], permit)
        finally:
            os.close(fd)
        assert target.stat().st_ino != previous.st_ino
    run = subprocess.run
    calls = []
    def under_same_test_user(args, *, user, group, extra_groups, **kwargs):
        assert user == previous.st_uid and user != 0 and group == os.getgid() and extra_groups == []
        assert args[:4] == ["/usr/bin/python3", "-I", "-B", "-c"]
        calls.append(args[-5])
        return run([sys.executable, *args[1:]], **kwargs)
    monkeypatch.setattr(m.subprocess, "run", under_same_test_user)
    if policy_state == "active":
        with pytest.raises(m.LifecycleRequestError, match="BUSY"):
            m._purge_agent_resource(request, 499, root)
        assert target.exists() and not calls
    state = "not_loaded"
    with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
        m._purge_agent_resource({**request, "resource_id": "agent-app-token"}, 499, root)
    with pytest.raises(m.LifecycleRequestError, match="GENERATION_STALE"):
        m._purge_agent_resource({**request, "generation": 3}, 499, root)
    moved = directory / "old-token"
    target.rename(moved)
    target.symlink_to(other)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._purge_agent_resource(request, 499, root)
    target.unlink()
    moved.rename(target)
    if tracked:
        with sqlite3.connect(tmp_path / "inventory.db") as db:
            db.execute("UPDATE lifecycle_credential_inventory SET committed=0")
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            m._purge_agent_resource(request, 499, root, apply=False)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            m._write_inventory_file(root, fd, target.name, pwd.getpwnam("_basepreview"), b"rotated\n",
                                    0o600, {**request, "request_id": prepare_id},
                                    request["resource_id"], permit)
        finally:
            os.close(fd)
        assert m._purge_agent_resource(request, 499, root, apply=False)["state"] == "present"
    assert m._purge_agent_resource(request, 499, root)["state"] == "removed"
    assert m._purge_agent_resource(request, 499, root)["state"] == "removed"
    assert calls == ["sample-forge.token"]
    assert other.is_file() and not target.exists()


def test_workspace_purge_preflights_the_whole_tree_and_never_follows_symlinks(tmp_path):
    import subprocess

    workspace = tmp_path / "application"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    (other / "keep").write_text("owned by another app")
    nested = workspace / "nested"
    nested.mkdir()
    data = nested / "data"
    data.write_text("application workspace")
    (workspace / "other-link").symlink_to(other)
    pipe = workspace / "blocked-pipe"
    os.mkfifo(pipe)
    info = workspace.stat()
    fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    body = [str(fd), str(info.st_dev), str(info.st_ino), str(os.getuid()), str(os.getuid()), "1"]
    command = [sys.executable, "-I", "-B", "-c", m._CLEAR_SCOPED_WORKSPACE, *body]
    try:
        assert subprocess.run(command, pass_fds=(fd,), check=False).returncode == 3
        assert data.is_file() and (workspace / "other-link").is_symlink()
        pipe.unlink()
        assert subprocess.run(command, pass_fds=(fd,), check=False).returncode == 0
    finally:
        os.close(fd)
    assert list(workspace.iterdir()) == []
    assert (other / "keep").read_text() == "owned by another app"


def test_purge_receipt_recovers_the_same_approved_operation_after_worker_interruption(tmp_path):
    import subprocess

    request_id = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12
    request = {"schema": 2, "request_id": request_id, "correlation_id": request_id,
               "operation": "resource.cleanup", "app_id": "a" * 64, "environment": "preview",
               "generation": 4, "resource_id": "agent-workspace", "policy_revision": 2}
    path = tmp_path / "receipt.db"
    first = sqlite3.connect(path)
    try:
        def interrupted():
            raise subprocess.TimeoutExpired("scoped-workspace", 20)

        with pytest.raises(m.LifecycleRequestError, match="UNKNOWN_OUTCOME"):
            m._record_lifecycle_observation(first, request, 499, interrupted)
    finally:
        first.close()
    restarted = sqlite3.connect(path)
    try:
        with pytest.raises(m.LifecycleRequestError, match="UNKNOWN_OUTCOME"):
            m._record_lifecycle_observation(restarted, {**request, "operation": "request.status"}, 499, interrupted)
        with pytest.raises(m.LifecycleRequestError, match="AUTH_DENIED"):
            m._record_lifecycle_observation(restarted, {**request, "generation": 5}, 499, interrupted)
        result = m._record_lifecycle_observation(
            restarted, request, 499, lambda: {"resource": "agent-workspace", "state": "removed"})
        assert result["accepted"] is True
        assert m._record_lifecycle_observation(restarted, request, 499, interrupted) == result
    finally:
        restarted.close()


@pytest.mark.parametrize("role", ["agent-poll", "agent-project", "agent-coordinator"])
def test_automation_job_templates_use_fixed_nonroot_accounts_and_pinned_runtime(role, monkeypatch, tmp_path):
    import plistlib
    import pwd
    import stat
    from types import SimpleNamespace

    repository = "owner/sample"
    app_id = m.hashlib.sha256(repository.encode()).hexdigest()
    request = {"app_id": app_id, "environment": "preview", "resource_id": role}
    env = {"generation": 4, "state": "active", "services": [role],
           "automation": {"material": "a" * 64, "runtime": "b" * 64,
                          "forge_instance": "http://127.0.0.1:3111/api/v1"},
           "install": {role: "automation-template"}, "uninstall": {role: "automation-template"}}
    registry = m._validate_lifecycle_registry({"revision": 2, "controller_uid": 499, "applications": {
        app_id: {"repository": repository, "environments": {"preview": env}},
    }})
    user = "layho" if role == "agent-coordinator" else "_basepreview"
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(
        pw_uid=501, pw_dir="/var/empty" if name == "_basepreview" else f"/Users/{name}",
        pw_shell="/usr/bin/false" if name == "_basepreview" else "/bin/zsh"))
    monkeypatch.setattr(m, "_open_inventory_parent", lambda path, uid, denied: os.open(tmp_path, os.O_RDONLY))
    monkeypatch.setattr(m, "_approved_automation_material", lambda digest: m.MAINTENANCE_ROOT / "automation-material" / digest)
    # A legacy application pin cannot select the installed runtime.
    monkeypatch.setattr(m, "_approved_agent_job_runtime", lambda: m.AGENT_RUNTIME_ROOT / ("c" * 64))
    directories = {m.LIFECYCLE_AGENT_FILES, m.LIFECYCLE_COORDINATOR_ROOT / "sample"}
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_uid=501, st_mode=(stat.S_IFDIR if path in directories else stat.S_IFREG) | 0o600,
        st_nlink=1, st_size=64))
    label = m.LIFECYCLE_AUTOMATION[role] + "sample"
    raw, account = m._automation_job_template(registry, request, label)
    parsed = plistlib.loads(raw)
    assert parsed["UserName"] == account == user
    assert parsed["EnvironmentVariables"]["HOME"] == f"/Users/{user}"
    assert parsed["Label"] == label
    assert "StandardOutPath" not in parsed
    if role == "agent-coordinator":
        assert "http://127.0.0.1:3111" in parsed["ProgramArguments"]
        assert str(m.MAINTENANCE_ROOT / "automation-material" / ("a" * 64) / "merge_refresh.py") in parsed["ProgramArguments"]
    else:
        assert parsed["WorkingDirectory"] == str(m.AGENT_RUNTIME_ROOT / ("c" * 64))
        assert parsed["EnvironmentVariables"]["APP_FORGE_BASE_URL"] == "http://127.0.0.1:3111/api/v1"
    assert m._automation_job_template(registry, request, label, verify_inputs=False)[0] == raw


def test_automation_removal_uses_the_installed_generation_binding(monkeypatch, tmp_path):
    request = {"app_id": "a" * 64, "environment": "preview", "generation": 1, "resource_id": "agent-project"}
    old = "b" * 64
    monkeypatch.setattr(m, "_read_service_binding", lambda *_: m._service_binding(request, old))
    monkeypatch.setattr(m, "_automation_job_template",
                        lambda *args: pytest.fail("existing bindings must not resolve the new runtime"))
    assert m._automation_service_binding(tmp_path, {}, request, "label", "uninstall", True) == (
        None, old, "_basepreview")
    for changes in ({"generation": 2}, {"app_id": "c" * 64}):
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            m._automation_service_binding(tmp_path, {}, {**request, **changes}, "label", "uninstall", True)


def test_job_runtime_requires_equal_host_pin_and_selected_artifact(monkeypatch, tmp_path):
    from types import SimpleNamespace

    old, new = "a" * 64, "b" * 64
    (tmp_path / old).mkdir()
    (tmp_path / new).mkdir()
    selection = tmp_path / "current"
    selection.symlink_to(old)
    policy = {"trusted_digests": {"agent-runtime": old}}
    original = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_mode=original(path).st_mode, st_uid=0))
    monkeypatch.setattr(m, "AGENT_RUNTIME_ROOT", tmp_path)
    monkeypatch.setattr(m, "read_policy", lambda _: policy)
    monkeypatch.setattr(m, "_agent_runtime_artifact", lambda path: path.name)
    assert m._approved_agent_job_runtime() == tmp_path / old
    selection.unlink()
    selection.symlink_to(new)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._approved_agent_job_runtime()
    policy["trusted_digests"]["agent-runtime"] = new
    assert m._approved_agent_job_runtime() == tmp_path / new
    monkeypatch.setattr(m, "_agent_runtime_artifact", lambda path: old)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._approved_agent_job_runtime()


def test_automation_account_fails_closed_if_fixed_home_is_not_trusted(monkeypatch):
    import pwd
    from types import SimpleNamespace

    monkeypatch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(
        pw_uid=487, pw_dir="/var/empty", pw_shell="/usr/bin/false"))

    def unsafe(path, uid, denied):
        assert (path, uid, denied) == (Path("/Users/_basepreview"), 487, 0o022)
        raise m.LifecycleRequestError("RESOURCE_MISMATCH")

    monkeypatch.setattr(m, "_open_inventory_parent", unsafe)
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._automation_account("_basepreview", 499)


def test_automation_prepare_can_revalidate_original_mismatch_without_accepting_changed_request(tmp_path):
    request_id = str(uuid.uuid4())
    request = {"schema": 2, "request_id": request_id, "correlation_id": request_id,
               "operation": "automation.prepare", "app_id": "a" * 64,
               "environment": "preview", "generation": 4, "resource_id": m.LIFECYCLE_AUTOMATION_INVENTORY,
               "policy_revision": 2, "credentials": {"application": "a" * 43, "forge": "b" * 43}}
    db = sqlite3.connect(tmp_path / "receipt.db")
    def prior_rejection():
        raise m.LifecycleRequestError("RESOURCE_MISMATCH")
    try:
        r = m._record_lifecycle_observation(db, request, 499, prior_rejection)
        assert not r["accepted"] and r["code"] == "RESOURCE_MISMATCH"
        changed = {**request, "credentials": {**request["credentials"], "forge": "c" * 43}}
        with pytest.raises(m.LifecycleRequestError, match="REQUEST_CONFLICT"):
            m._record_lifecycle_observation(db, changed, 499, prior_rejection)
        succeeded = m._record_lifecycle_observation(db, request, 499, lambda: {"state": "prepared"})
        assert succeeded["accepted"] is True
        assert m._record_lifecycle_observation(db, request, 499, prior_rejection) == succeeded
    finally:
        db.close()


def test_automation_inventory_cannot_claim_unmanaged_or_different_project_data(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(tmp_path / "inventory.db"))
    request = {"app_id": "a" * 64, "generation": 1, "request_id": "id"}
    with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
        m._claim_automation_inventory(tmp_path, request, "sample", unapproved_existing=True)
    m._claim_automation_inventory(tmp_path, request, "sample", unapproved_existing=False)
    m._claim_automation_inventory(tmp_path, request, "sample", unapproved_existing=True)
    with pytest.raises(m.LifecycleRequestError, match="GENERATION_STALE"):
        m._claim_automation_inventory(tmp_path, {**request, "app_id": "b" * 64, "generation": 2},
                                     "sample", unapproved_existing=True)
    m._claim_automation_inventory(tmp_path, {**request, "generation": 2, "request_id": "successor"},
                                 "sample", unapproved_existing=True)


def test_legacy_automation_inventory_requires_an_exact_independent_adoption_permit(tmp_path):
    workspace = tmp_path / "legacy"
    workspace.mkdir()
    observed = {"agent-workspace": workspace.stat(), "agent-app-token": None}
    info = observed["agent-workspace"]
    permit = {"adopt": {"agent-workspace": {"device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid}}}
    assert m._unapproved_automation_inventory({}, observed)
    assert not m._unapproved_automation_inventory(permit, observed)
    assert m._unapproved_automation_inventory(permit, {**observed, "agent-app-token": info})
    assert m._unapproved_automation_inventory(permit, {**observed, "agent-workspace": None})


def test_automation_token_files_are_private_atomic_and_never_overwrite_a_symlink(tmp_path):
    from types import SimpleNamespace

    root = tmp_path / "trusted"
    root.mkdir(mode=0o700)
    application = tmp_path / "app"
    application.mkdir(mode=0o700)
    account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    fd = os.open(application, os.O_RDONLY | os.O_DIRECTORY)
    try:
        m._write_inventory_file(root, fd, "token", account, b"scoped\n", 0o600, {"request_id": "approved"})
        target = application / "token"
        assert target.read_bytes() == b"scoped\n"
        assert target.stat().st_mode & 0o777 == 0o600
        assert list(root.iterdir()) == []
        target.unlink()
        other = tmp_path / "other-data"
        other.write_bytes(b"preserve\n")
        target.symlink_to(other)
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            m._write_inventory_file(root, fd, "token", account, b"new\n", 0o600, {"request_id": "approved"})
        assert other.read_bytes() == b"preserve\n"
    finally:
        os.close(fd)


@pytest.mark.parametrize("interruption", ["rename", "fsync"])
def test_scoped_credential_replacement_recovers_without_reauthorizing_a_path(tmp_path, monkeypatch, interruption):
    from types import SimpleNamespace

    root = tmp_path / "trusted"
    root.mkdir(mode=0o700)
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    name = "sample.token"
    target = app / name
    target.write_bytes(b"original\n")
    target.chmod(0o600)
    initial = target.stat()
    permit = {"device": initial.st_dev, "inode": initial.st_ino, "uid": initial.st_uid}
    account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    request = {"app_id": "a" * 64, "policy_revision": 1, "generation": 4, "request_id": "approved"}
    role = "agent-app-token"
    database = root / "identity.db"
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(database))
    fd = os.open(app, os.O_RDONLY | os.O_DIRECTORY)

    def replace(**kwargs):
        return m._write_inventory_file(root, fd, name, account, b"replacement\n", 0o600,
                                       kwargs.get("request", request), role, permit)

    def observed(**updates):
        with sqlite3.connect(database) as db:
            return m._credential_inventory(db, m._credential_inventory_key({**request, **updates}, role))

    try:
        staged = root / ".app-secret-approved-agent-app-token"
        staged.symlink_to(target)
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            replace()
        assert target.read_bytes() == b"original\n" and staged.is_symlink()
        staged.unlink()
        with monkeypatch.context() as interrupted:
            method = os.replace if interruption == "rename" else os.fsync

            def fault(*args, **kwargs):
                if (interruption == "rename" and kwargs.get("dst_dir_fd") == fd
                        or interruption == "fsync" and args[0] == fd):
                    raise OSError("simulated interruption")
                return method(*args, **kwargs)

            interrupted.setattr(m.os, "replace" if interruption == "rename" else "fsync", fault)
            with pytest.raises(OSError, match="simulated interruption"):
                replace()
        assert observed()[3] == 0
        assert observed(generation=3) is None
        assert observed(policy_revision=2) is None
        assert observed(app_id="b" * 64) is None
        assert target.read_bytes() == (b"original\n" if interruption == "rename" else b"replacement\n")
        replace()
        committed = observed()
        assert committed[3] == 1
        assert committed[2] == m._inventory_identity(target.stat())
        assert committed[2] != committed[1]
        replace()
        assert observed() == committed
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            replace(request={**request, "policy_revision": 2, "request_id": "unattested"})
        target.rename(app / "moved")
        target.write_bytes(b"replacement\n")
        target.chmod(0o600)
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            replace()
        with pytest.raises(m.LifecycleRequestError, match="RESOURCE_MISMATCH"):
            replace(request={**request, "generation": 5, "request_id": "successor"})
    finally:
        os.close(fd)


def test_preapproved_successor_cannot_activate_until_the_previous_generation_is_gone(tmp_path, monkeypatch):
    repository = "owner/sample"
    app_id = m.hashlib.sha256(repository.encode()).hexdigest()
    advance_id = "f" * 8 + "-ffff-ffff-ffff-" + "f" * 12
    template = {"uid": 501, "port": 22331}
    next_scope = {"generation": 5, "state": "active", "services": ["web"], "template": template}
    current = {"generation": 4, "state": "active", "services": ["web"], "template": template,
               "successors": [{"request_id": advance_id, "profile": next_scope}]}
    registry = {"revision": 2, "controller_uid": 499, "applications": {
        app_id: {"repository": repository, "environments": {"preview": current}},
    }}
    grant = {"fingerprint": "a" * 64, "repository": repository, "environment": "preview",
             "generation": 5, "revision": 2, "expires_at": 200, "permissions": {"generation.plan": ["generation"]}}
    assert m._validated_controller_delegations([grant], m._validate_lifecycle_registry(registry), 100) == [grant]
    monkeypatch.setattr(m, "LIFECYCLE_LAUNCHD", tmp_path)
    monkeypatch.setattr(m, "_read_lifecycle_registry", lambda root: json.loads(json.dumps(registry)))
    monkeypatch.setattr(m, "_open_lifecycle_ledger", lambda root: sqlite3.connect(tmp_path / "stage.db"))
    (tmp_path / ".lifecycle-policy.lock").touch()
    running = True
    monkeypatch.setattr(m, "_bounded_launchctl_print", lambda label, **_: {
        "state": "loaded" if running and label.endswith(".db") else "not_loaded"})
    request = {"schema": 2, "request_id": advance_id, "correlation_id": advance_id,
               "operation": "generation.advance", "app_id": app_id, "environment": "preview",
               "generation": 4, "resource_id": "generation", "policy_revision": 2}
    planned = {**request, "operation": "generation.plan", "generation": 5}
    assert m.serve_request(planned, 499, root=tmp_path)["observation"]["state"] == "planned"
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "BUSY"
    running = False
    assert m.serve_request(request, 499, root=tmp_path)["observation"]["generation"] == 5
    assert m.serve_request(planned, 499, root=tmp_path)["observation"]["state"] == "active"
    assert m.serve_request(request, 499, root=tmp_path)["code"] == "GENERATION_STALE"
    assert current["generation"] == 4
