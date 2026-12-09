import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("app_init", SOURCE / "deploy/app-init/app_init.py")
app_init = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app_init)


@pytest.mark.parametrize(("provider", "base", "repository", "environment"), [
    ("gitea", "HTTP://127.0.0.1:3000//api/v1/", "Layho/Issue513-Lifecycle-Probe", "main"),
    ("github", "https://API.GITHUB.COM:443/", "Layho/Issue513-Lifecycle-Probe", "preview"),
])
def test_lifecycle_identity_is_provider_instance_repository_and_environment_bound(
        provider, base, repository, environment):
    identity = app_init._lifecycle_identity(repository, environment, provider=provider, forge_instance=base)
    expected_base = "http://127.0.0.1:3000/api/v1" if provider == "gitea" else "https://api.github.com"
    assert identity["forge_instance"] == expected_base
    assert identity["repository"] == repository.lower()
    assert identity["environment"] == environment
    expected_id = hashlib.sha256(
        f"app-init-lifecycle-v1\n{provider}\n{expected_base}\n{repository.lower()}".encode()).hexdigest()
    assert identity["app_id"] == expected_id


@pytest.mark.parametrize("value", ["https://user:pass@example.test/api", "https://example.test/api?x=1",
                                    "https://example.test/a/../b", "https://example.test/%2e%2e/a"])
def test_lifecycle_canonical_forge_rejects_ambiguous_or_unsafe_urls(value):
    with pytest.raises(RuntimeError, match="Forge API base"):
        app_init._canonical_forge_instance(value)


def test_lifecycle_response_requires_exact_identity_and_generation():
    identity = app_init._lifecycle_identity("owner/sample", "preview", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    valid = {"schema": 1, "identity": identity, "registration_generation": 7, "state": "active"}
    assert app_init._validate_lifecycle_response(valid, identity, generation=7,
                                                 expected_states={"active"}) == 7
    with pytest.raises(RuntimeError, match="identity or generation"):
        app_init._validate_lifecycle_response({**valid, "registration_generation": 8}, identity,
                                              generation=7, expected_states={"active"})
    with pytest.raises(RuntimeError, match="identity or generation"):
        app_init._validate_lifecycle_response({**valid, "identity": {**identity, "repository": "owner/other"}},
                                              identity, expected_states={"active"})
    minimal = {"identity": identity, "registration_generation": 7,
               "credential_request_id": "same-request", "code": "already_applied"}
    assert app_init._validate_lifecycle_response(
        minimal, identity, generation=7, expected_states=None,
        request_id_field="credential_request_id", request_id="same-request") == 7
    with pytest.raises(RuntimeError, match="identity or generation"):
        app_init._validate_lifecycle_response(
            {**minimal, "credential_request_id": "different-request"}, identity,
            generation=7, expected_states=None, request_id_field="credential_request_id",
            request_id="same-request")
    with pytest.raises(RuntimeError, match="identity or generation"):
        app_init._validate_lifecycle_response({**minimal, "code": "identity_mismatch"}, identity,
                                              generation=7, expected_states=None)


def test_cloudflare_first_run_prompts_once_and_saves_private_config(tmp_path, monkeypatch):
    values = iter(["a" * 32, "b" * 32, "12345678-abcd-abcd-abcd-123456789abc"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(values))
    monkeypatch.setattr(app_init, "getpass", lambda prompt: "sample_token")
    path = tmp_path / "config" / "cloudflare.json"
    config = app_init.load_cloudflare_config(path)
    assert config["api_token"] == "sample_token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert app_init.load_cloudflare_config(path) == config
    path.chmod(0o644)
    with pytest.raises(RuntimeError, match="权限为 600"):
        app_init.load_cloudflare_config(path)


def test_existing_admin_credentials_reads_private_file_without_echo(tmp_path, monkeypatch):
    credential = tmp_path / "admin.credential"
    credential.write_text("private-password-value\n", encoding="ascii")
    credential.chmod(0o600)
    monkeypatch.setenv("APP_INIT_USERNAME", "issue513admin")
    monkeypatch.setenv("APP_INIT_PASSWORD_FILE", str(credential))
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("unexpected username prompt"))
    monkeypatch.setattr(app_init, "getpass", lambda _prompt: pytest.fail("unexpected password prompt"))

    assert app_init.existing_admin_credentials() == ("issue513admin", "private-password-value")


def test_existing_admin_credentials_rejects_unsafe_file(tmp_path, monkeypatch):
    credential = tmp_path / "admin.credential"
    credential.write_text("private-password-value\n", encoding="ascii")
    credential.chmod(0o640)
    monkeypatch.setenv("APP_INIT_USERNAME", "issue513admin")
    monkeypatch.setenv("APP_INIT_PASSWORD_FILE", str(credential))

    with pytest.raises(RuntimeError, match="私有普通文件"):
        app_init.existing_admin_credentials()


def test_existing_admin_credentials_rejects_symlink(tmp_path, monkeypatch):
    credential = tmp_path / "admin.credential"
    credential.write_text("private-password-value\n", encoding="ascii")
    credential.chmod(0o600)
    link = tmp_path / "credential-link"
    link.symlink_to(credential)
    monkeypatch.setenv("APP_INIT_USERNAME", "issue513admin")
    monkeypatch.setenv("APP_INIT_PASSWORD_FILE", str(link))

    with pytest.raises(RuntimeError, match="私有普通文件"):
        app_init.existing_admin_credentials()


def test_full_purge_reinstall_reuses_registered_domain_and_ports(tmp_path, monkeypatch):
    registry = SOURCE / "deploy/app-init/application_resources.py"
    resource_spec = importlib.util.spec_from_file_location("application_resources", registry)
    resources = importlib.util.module_from_spec(resource_spec)
    resource_spec.loader.exec_module(resources)
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.com",
            "port": 18123}
    preview = {**meta, "domain": "pre-sample.example.com", "port": 19123,
               "label": label + ".preview", "environment": "preview"}
    resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    resources.record(root, state="uninstalled")
    root.rmdir()  # Full purge removes app data but deliberately leaves host registry.
    monkeypatch.setattr(app_init, "APP_INIT_DIR", SOURCE / "deploy/app-init")

    identity = app_init._retained_application_identity(root, "owner/sample")

    assert identity == {"repository": "owner/sample", "label": label,
                        "domain": "sample.example.com", "port": 18123,
                        "preview_domain": "pre-sample.example.com", "preview_port": 19123}
    resources.record(root, state="provisioning")
    assert app_init._retained_application_identity(root, "owner/sample") == identity


def test_uninstall_refuses_active_launchdaemon_without_owned_plist(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)
    calls = []
    monkeypatch.setattr(app_init.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "active", ""))
    monkeypatch.setattr(app_init, "run_sudo", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a[0], 0, "", ""))
    resource = {"identity": {"label": "com.appinit.123456789abc.web"}}

    with pytest.raises(RuntimeError, match="缺少可核验配置"):
        app_init._uninstall_launchd(resource, {"repository": "owner/sample"})

    assert calls == []


def test_uninstall_accepts_absent_launchdaemon_with_absent_plist(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)
    monkeypatch.setattr(app_init.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 113, "", "Could not find service"))
    resource = {"identity": {"label": "com.appinit.123456789abc.web"}}

    assert app_init._uninstall_launchd(resource, {"repository": "owner/sample"}) == "removed"


def test_uninstall_preflight_does_not_read_or_edit_shared_authorization_state(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    grants = tmp_path / ".local/share/macmini-foundation-upgrades/auto-merge-authorization.json"
    grants.parent.mkdir(parents=True)
    grants.write_text(json.dumps({"schema": 1, "forges": {"github": [], "gitea": ["owner/sample"]}}))
    grants.chmod(0o600)
    manifest = {"repository": "owner/sample", "resources": []}

    assert app_init._preflight_lifecycle_uninstall(manifest)
    assert json.loads(grants.read_text())["forges"]["gitea"] == ["owner/sample"]


def test_confirmed_public_tombstones_skip_api_preflight_despite_stale_resource_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    manifest = {
        "repository": "owner/sample",
        "resources": [
            {"kind": "scheduler_registration", "state": "present"},
            {"kind": "agent_application", "state": "present"},
        ],
        "lifecycle": {
            "scheduler/main": {"state": "removed", "identity": {"repository": "owner/sample"}},
            "agent/preview": {"state": "removed", "identity": {"repository": "owner/sample"}},
        },
    }

    assert app_init._preflight_lifecycle_uninstall(manifest)
    assert app_init._uninstall_lifecycle_gate(manifest)


def test_uninstall_gate_skips_controller_and_remote_calls_after_tombstones(tmp_path, monkeypatch):
    manifest = {
        "repository": "owner/sample",
        "root": str(tmp_path),
        "resources": [
            {"kind": "scheduler_registration", "state": "present"},
            {"kind": "agent_source", "state": "present"},
        ],
        "lifecycle": {
            "scheduler/main": {"state": "removed", "identity": {"repository": "owner/sample"}},
            "agent/preview": {"state": "removed", "identity": {"repository": "owner/sample"}},
        },
    }

    def unexpected(*_args, **_kwargs):
        raise AssertionError("confirmed public registrations must not call the APIs again")

    monkeypatch.setattr(app_init, "run_sudo", unexpected)
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_status", unexpected)
    monkeypatch.setattr(app_init, "_agent_lifecycle_status", unexpected)
    assert app_init._uninstall_lifecycle_gate(manifest)


def test_uninstall_fails_closed_when_registered_scheduler_runtime_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    manifest = {"repository": "owner/sample", "resources": [
        {"kind": "scheduler_registration", "state": "present"},
    ], "lifecycle": {"scheduler/main": {"identity": {"repository": "owner/sample"}}}}

    with pytest.raises(RuntimeError, match="调度生命周期 API 不可用"):
        app_init._preflight_lifecycle_uninstall(manifest)


def test_uninstall_fails_closed_when_scheduler_runtime_is_symlinked(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    runtime = tmp_path / ".local/share/macmini-foundation-upgrades/runtime"
    runtime.mkdir(parents=True)
    target = tmp_path / "scheduler.py"
    target.write_text("pass\n")
    source = runtime / "upgrade_scheduler.py"
    source.symlink_to(target)
    manifest = {"repository": "owner/sample", "resources": [
        {"kind": "scheduler_registration", "state": "present"},
    ], "lifecycle": {"scheduler/main": {"identity": {"repository": "owner/sample"}}}}

    with pytest.raises(RuntimeError, match="公共升级调度生命周期 API 不可用"):
        app_init._preflight_lifecycle_uninstall(manifest)


def test_scheduler_resource_is_not_removed_until_public_tombstone_is_journaled(tmp_path):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "main", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "scheduler/main", identity)
    application_resources.record_lifecycle(root, "scheduler/main", state="active", registration_generation=1)
    resource = {"identity": {"repository": "owner/sample"}, "state": "present"}
    manifest = {"repository": "owner/sample", "root": str(root)}
    with pytest.raises(RuntimeError, match="注销尚未确认"):
        app_init._unregister_scheduler(resource, manifest)
    application_resources.record_lifecycle(root, "scheduler/main", state="removed")
    assert app_init._unregister_scheduler(resource, manifest) == "removed"


def test_scheduler_unregister_failed_remains_fenced_and_retries_same_operation_ids(tmp_path, monkeypatch):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "main", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "scheduler/main", identity)
    application_resources.record_lifecycle(root, "scheduler/main", state="active", registration_generation=1)
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    source = tmp_path / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    source.parent.mkdir(parents=True)
    source.write_text("# isolated test fixture\n")
    source.chmod(0o600)
    responses = [
        {"schema": 1, "identity": identity, "registration_generation": 1,
         "state": "unregister_failed", "code": "ok",
         "scheduler": {"actions_in_flight": 0, "pending_upgrade_candidates": 0},
         "authorization": {"auto_merge": "active"}},
        {"schema": 1, "identity": identity, "registration_generation": 1,
         "state": "unregister_failed", "code": "already_applied",
         "scheduler": {"actions_in_flight": 0, "pending_upgrade_candidates": 0},
         "authorization": {"auto_merge": "active"}},
        {"schema": 1, "identity": identity, "registration_generation": 1,
         "state": "drained", "code": "ok",
         "scheduler": {"actions_in_flight": 0, "pending_upgrade_candidates": 0},
         "authorization": {"auto_merge": "active"}},
        {"schema": 1, "identity": identity, "registration_generation": 1,
         "state": "removed", "code": "ok",
         "scheduler": {"actions_in_flight": 0, "pending_upgrade_candidates": 0},
         "authorization": {"auto_merge": "revoked"}},
    ]
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses.pop(0)), stderr="")

    monkeypatch.setattr(app_init.subprocess, "run", run)
    manifest = application_resources.load_manifest(root)
    assert app_init._scheduler_lifecycle_request(manifest, "quiesce")["state"] == "unregister_failed"
    manifest = application_resources.load_manifest(root)
    assert app_init._scheduler_lifecycle_request(manifest, "quiesce")["state"] == "unregister_failed"
    after_quiesce_retry = application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]
    assert after_quiesce_retry["state"] == "unregister_failed"
    assert app_init._scheduler_lifecycle_request(application_resources.load_manifest(root), "drain")["state"] == "drained"
    assert app_init._scheduler_lifecycle_request(application_resources.load_manifest(root), "unregister")["state"] == "removed"
    ids = [command[command.index("--operation-id") + 1] for command in commands]
    assert ids[0] == ids[1]
    assert len(set((ids[0], ids[2], ids[3]))) == 3
    assert application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]["state"] == "removed"


def test_scheduler_restore_replay_is_durable_and_next_quiesce_gets_fresh_id(tmp_path, monkeypatch):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "main", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "scheduler/main", identity)
    application_resources.record_lifecycle(root, "scheduler/main", state="active", registration_generation=4)
    application_resources.record_lifecycle(root, "scheduler/main", state="quiescing", operation="quiesce")
    application_resources.record_lifecycle(root, "scheduler/main", state="drained", operation="drain")
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    source = tmp_path / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    source.parent.mkdir(parents=True)
    source.write_text("# isolated test fixture\n")
    source.chmod(0o600)
    responses = [
        {"schema": 1, "identity": identity, "registration_generation": 4,
         "state": "active", "code": "ok", "authorization": {"auto_merge": "active"}},
        {"schema": 1, "identity": identity, "registration_generation": 4,
         "state": "quiescing", "code": "ok", "authorization": {"auto_merge": "active"}},
    ]
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses.pop(0)), stderr="")

    monkeypatch.setattr(app_init.subprocess, "run", run)
    first = application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]["operation_sets"][-1]
    assert app_init._scheduler_lifecycle_request(application_resources.load_manifest(root), "restore")["state"] == "active"
    restored = application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]
    assert restored["operation_sets"][-1]["state"] == "restored"
    assert app_init._scheduler_lifecycle_request(application_resources.load_manifest(root), "quiesce")["state"] == "quiescing"
    next_entry = application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]
    assert next_entry["operation_sets"][-2]["id"] == first["id"]
    assert next_entry["operation_sets"][-2]["operation_ids"]["quiesce"] == first["operation_ids"]["quiesce"]
    assert next_entry["operation_sets"][-2]["operation_ids"]["restore"] == commands[0][
        commands[0].index("--operation-id") + 1]
    assert next_entry["operation_sets"][-1]["operation_ids"]["quiesce"] != first["operation_ids"]["quiesce"]


@pytest.mark.parametrize("scoped", [False, True])
def test_agent_restore_confirms_unfenced_state_and_rotates_next_quiesce_id(tmp_path, monkeypatch, scoped):
    import application_resources
    from deploy.agent_service import client as agent_client
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "preview", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "agent/preview", identity)
    application_resources.record_lifecycle(root, "agent/preview", state="active", registration_generation=2)
    application_resources.record_lifecycle(root, "agent/preview", state="quiescing", operation="quiesce")
    application_resources.record_lifecycle(root, "agent/preview", state="drained", operation="drain")
    socket_path = tmp_path / "agent-service.sock"
    monkeypatch.setattr(app_init, "_agent_service_socket_path", lambda: socket_path)
    actions = []

    def request(_socket, route, *, token, data):
        if route == "/v1/hostops/application-lifecycle":
            assert scoped and token == "d" * 43
            assert data["operation"] == "agent.restore"
            assert data["target"] == {"repository": "owner/sample", "environment": "preview",
                                      "generation": 2, "provider": "gitea",
                                      "forge_instance": "http://127.0.0.1:3000/api/v1"}
            if data.get("plan"):
                assert "restore" not in application_resources.load_manifest(root)["lifecycle"]["agent/preview"][
                    "operation_ids"]
                return {"schema": 2, "accepted": True, "request_id": data["request_id"],
                        "correlation_id": data["correlation_id"]}
            assert application_resources.load_manifest(root)["lifecycle"]["agent/preview"]["operation_ids"][
                "restore"] == data["request_id"]
            actions.append((route, data["request_id"]))
            return {"schema": 2, "accepted": True, "request_id": data["request_id"],
                    "correlation_id": data["correlation_id"],
                    "registration": {"schema": 1, "identity": identity, "registration_generation": 2,
                                     "state": "active", "code": "ok",
                                     "fence": {"source_ingestion": False, "executor_claims": False}}}
        actions.append((route, data["operation_id"]))
        if route.endswith("/restore"):
            return {"schema": 1, "identity": identity, "registration_generation": 2,
                    "state": "active", "code": "ok",
                    "fence": {"source_ingestion": False, "executor_claims": False}}
        return {"schema": 1, "identity": identity, "registration_generation": 2,
                "state": "quiescing", "code": "ok",
                "fence": {"source_ingestion": True, "executor_claims": True}}

    monkeypatch.setattr(agent_client, "request", request)
    manifest = application_resources.load_manifest(root)
    if scoped:
        delegation = tmp_path / "delegation"
        delegation.write_text("d" * 43)
        delegation.chmod(0o600)
        operation_id = str(app_init.uuid.uuid4())
        result = app_init._agent_lifecycle_request(
            manifest, "restore", None, delegation_file=delegation, operation_id=operation_id)
        assert actions[0] == ("/v1/hostops/application-lifecycle", operation_id)
    else:
        result = app_init._agent_lifecycle_request(manifest, "restore", "controller-token")
        assert actions[0][0] == "/v1/application/lifecycle/restore"
    assert result["state"] == "active"
    restored = application_resources.load_manifest(root)["lifecycle"]["agent/preview"]
    assert restored["operation_sets"][-1]["state"] == "restored"
    assert app_init._agent_lifecycle_request(application_resources.load_manifest(root),
                                             "quiesce", "controller-token")["state"] == "quiescing"
    current = application_resources.load_manifest(root)["lifecycle"]["agent/preview"]
    assert actions[1][0] == "/v1/application/lifecycle/quiesce"
    assert actions[0][1] != actions[1][1]
    assert current["operation_sets"][-2]["state"] == "restored"
    assert current["operation_sets"][-1]["state"] == "in_progress"


def test_uninstall_recovers_lost_unregister_reply_from_public_removed_status(tmp_path, monkeypatch):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "main", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "scheduler/main", identity)
    application_resources.record_lifecycle(root, "scheduler/main", state="unregistering",
                                           registration_generation=1, operation="unregister")
    row = next(item for item in manifest["resources"] if item["kind"] == "scheduler_registration")
    application_resources.record(root, resource=row["identity"], kind="scheduler_registration",
                                 resource_state="present")
    manifest = application_resources.load_manifest(root)
    calls = []
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_status", lambda _manifest: (
        application_resources.record_lifecycle(root, "scheduler/main", state="removed") or
        {"state": "removed"}))
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_request",
                        lambda _manifest, action: calls.append(action) or {"state": "removed"})
    assert app_init._uninstall_lifecycle_gate(manifest)
    assert calls == []
    assert application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]["state"] == "removed"


def test_restore_lifecycle_requires_exact_repo_and_restores_agent_before_scheduler(tmp_path, monkeypatch):
    import application_resources
    home = tmp_path / "home"
    root = home / "Projects/app-init/owner--sample"
    root.mkdir(parents=True)
    monkeypatch.setattr(app_init.Path, "home", lambda: home)
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    for service, environment in (("agent/preview", "preview"), ("scheduler/main", "main")):
        identity = app_init._lifecycle_identity("owner/sample", environment, provider="gitea",
                                                forge_instance="http://127.0.0.1:3000/api/v1")
        application_resources.lifecycle_registration(root, service, identity)
        application_resources.record_lifecycle(root, service, state="active", registration_generation=8)
        application_resources.record_lifecycle(root, service, state="quiescing", operation="quiesce")
        application_resources.record_lifecycle(root, service, state="drained", operation="drain")
    application_resources.record(root, state="uninstall_failed")
    monkeypatch.setattr(app_init, "_preflight_lifecycle_uninstall", lambda _manifest: True)
    monkeypatch.setattr(app_init, "run_sudo", lambda *_args, **_kwargs: subprocess.CompletedProcess(
        [], 0, stdout="a" * 43 + "\n", stderr=""))
    order = []

    def restore(service, action):
        assert action == "restore"
        order.append(service)
        application_resources.record_lifecycle(root, service, operation="restore")
        application_resources.record_lifecycle(root, service, state="active")
        return {"state": "active"}

    monkeypatch.setattr(app_init, "_agent_lifecycle_request",
                        lambda _manifest, action, _token: restore("agent/preview", action))
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_request",
                        lambda _manifest, action: restore("scheduler/main", action))
    with pytest.raises(RuntimeError, match="精确确认"):
        app_init.restore_application_lifecycle("owner/sample", confirmation="owner/other")
    result = app_init.restore_application_lifecycle("owner/sample", confirmation="owner/sample")
    assert result["state"] == "ready"
    assert app_init.application_lock_path(root.parent, "owner/sample").is_file()
    assert order == ["agent/preview", "scheduler/main"]
    current = application_resources.load_manifest(root)
    assert current["state"] == "ready"
    assert all(current["lifecycle"][key]["operation_sets"][-1]["state"] == "restored"
               for key in ("agent/preview", "scheduler/main"))


@pytest.mark.parametrize("scoped", [False, True])
def test_uninstall_fences_scheduler_and_agent_before_drain_and_unregister(tmp_path, monkeypatch, scoped):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    scheduler_identity = app_init._lifecycle_identity("owner/sample", "main", provider="gitea",
                                                       forge_instance="http://127.0.0.1:3000/api/v1")
    agent_identity = app_init._lifecycle_identity("owner/sample", "preview", provider="gitea",
                                                   forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "scheduler/main", scheduler_identity)
    application_resources.record_lifecycle(root, "scheduler/main", state="active", registration_generation=1)
    application_resources.lifecycle_registration(root, "agent/preview", agent_identity)
    application_resources.record_lifecycle(root, "agent/preview", state="active", registration_generation=1)
    for kind in ("scheduler_registration", "agent_application", "agent_source"):
        row = next(item for item in manifest["resources"] if item["kind"] == kind)
        application_resources.record(root, resource=row["identity"], kind=kind, resource_state="present")
    manifest = application_resources.load_manifest(root)
    if scoped:
        monkeypatch.setattr(app_init, "run_sudo", lambda *args, **kwargs: pytest.fail("unexpected sudo"))
    else:
        monkeypatch.setattr(app_init, "run_sudo", lambda args, **kwargs: subprocess.CompletedProcess(
            args, 0, stdout="a" * 43 + "\n", stderr=""))
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_status", lambda _manifest: {"state": "active"})
    monkeypatch.setattr(app_init, "_agent_lifecycle_status", lambda _manifest, _token: {"state": "active"})
    calls = []

    def record(service, current_manifest, action, operation_id=None):
        calls.append((service, action))
        phase_state = {"quiesce": "quiescing", "drain": "drained", "unregister": "removed"}[action]
        application_resources.record_lifecycle(
            root, service, state=phase_state, operation=action, operation_id=operation_id)
        return {"state": phase_state}

    monkeypatch.setattr(app_init, "_scheduler_lifecycle_request",
                        lambda current, action: record("scheduler/main", current, action))
    if scoped:
        ids = {action: str(app_init.uuid.uuid4()) for action in ("quiesce", "drain", "unregister")}
        scope = {"delegation_file": tmp_path / "preview", "generation": 1, "removal_ids": ids}
        monkeypatch.setattr(app_init, "_scoped_agent_removal_status", lambda *_: {"state": "active"})
        def agent(current, action, controller, *, delegation_file, operation_id):
            assert controller is None and delegation_file == scope["delegation_file"] and operation_id == ids[action]
            return record("agent/preview", current, action, operation_id)
        monkeypatch.setattr(app_init, "_agent_lifecycle_request", agent)
        assert app_init._uninstall_lifecycle_gate(manifest, hostops=scope)
    else:
        monkeypatch.setattr(app_init, "_agent_lifecycle_request",
                            lambda current, action, _token: record("agent/preview", current, action))
        assert app_init._uninstall_lifecycle_gate(manifest)
    assert calls == [("scheduler/main", "quiesce"), ("agent/preview", "quiesce"),
                     ("scheduler/main", "drain"), ("agent/preview", "drain"),
                     ("scheduler/main", "unregister"), ("agent/preview", "unregister")]


def test_uninstall_drain_failure_leaves_both_services_fenced_and_resources_untouched(tmp_path, monkeypatch):
    import application_resources
    root = tmp_path / "owner--sample"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    for service, environment in (("scheduler/main", "main"), ("agent/preview", "preview")):
        identity = app_init._lifecycle_identity("owner/sample", environment, provider="gitea",
                                               forge_instance="http://127.0.0.1:3000/api/v1")
        application_resources.lifecycle_registration(root, service, identity)
        application_resources.record_lifecycle(root, service, state="active", registration_generation=2)
    for kind in ("scheduler_registration", "agent_application", "agent_source"):
        row = next(item for item in manifest["resources"] if item["kind"] == kind)
        application_resources.record(root, resource=row["identity"], kind=kind, resource_state="present")
    manifest = application_resources.load_manifest(root)
    monkeypatch.setattr(app_init, "run_sudo", lambda args, **kwargs: subprocess.CompletedProcess(
        args, 0, stdout="a" * 43 + "\n", stderr=""))
    monkeypatch.setattr(app_init, "_scheduler_lifecycle_status", lambda _manifest: {"state": "active"})
    monkeypatch.setattr(app_init, "_agent_lifecycle_status", lambda _manifest, _token: {"state": "active"})
    calls = []

    def record(service, action):
        calls.append((service, action))
        if service == "agent/preview" and action == "drain":
            raise RuntimeError("active lease")
        state = "quiescing" if action == "quiesce" else "drained"
        application_resources.record_lifecycle(root, service, state=state, operation=action)
        return {"state": state}

    monkeypatch.setattr(app_init, "_scheduler_lifecycle_request",
                        lambda _manifest, action: record("scheduler/main", action))
    monkeypatch.setattr(app_init, "_agent_lifecycle_request",
                        lambda _manifest, action, _token: record("agent/preview", action))
    with pytest.raises(RuntimeError, match="active lease"):
        app_init._uninstall_lifecycle_gate(manifest)
    assert not any(action == "unregister" for _service, action in calls)
    assert application_resources.load_manifest(root)["state"] == "provisioning"
    assert all(row["state"] == "present" for row in application_resources.load_manifest(root)["resources"]
               if row["kind"] in {"scheduler_registration", "agent_application", "agent_source"})


def test_purge_refuses_application_path_reached_through_symlink_parent(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir()
    root = actual / "owner--sample"
    root.mkdir()
    marker = root / "keep.txt"
    marker.write_text("keep")
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    aliased_root = alias / root.name
    resource = {"identity": {"path": str(aliased_root), "environment": "main", "role": "checkout"}}

    with pytest.raises(RuntimeError, match="符号链接"):
        app_init._remove_app_path(resource, aliased_root, True)

    assert marker.read_text() == "keep"


def test_uninstall_observes_each_registered_resource_once_across_plan_phases(monkeypatch):
    row = {"kind": "launchd", "identity": {"label": "com.appinit.sample.preview"}, "state": "planned"}
    descriptive = {"kind": "remote_repository", "identity": {"repository": "owner/sample"}}
    plan = {phase: [] for phase in ("quiesce", "drain", "stop", "unregister", "delete", "preserve", "unknown")}
    for phase in ("stop", "delete", "unknown"):
        plan[phase].append(dict(row))
    plan["preserve"].append(descriptive)
    calls = []

    def observe(resource, _plan):
        calls.append(resource["identity"])
        return "loaded-and-plist-present"

    monkeypatch.setattr(app_init, "_observe_resource", observe)
    app_init._decorate_uninstall_plan(plan)
    assert calls == [row["identity"]]
    assert all(plan[phase][0]["observed"] == "loaded-and-plist-present"
               for phase in ("stop", "delete", "unknown"))
    assert "observed" not in descriptive


def test_uninstall_observes_dangling_plist_and_credential_links(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)
    path = tmp_path / "sample.plist"
    path.symlink_to(tmp_path / "missing")
    for row in ({"kind": "launchd", "identity": {"label": "sample"}},
                {"kind": "credential", "identity": {"path": str(path)}}):
        assert app_init._observe_resource(row, {}) == "unsafe-symlink"


def test_agent_uninstall_requires_exact_registered_repository_identity():
    manifest = {"repository": "owner/sample"}
    identity = {"project": "sample", "environment": "preview"}

    def request(_socket, route, *, token):
        assert route == "/v1/identity"
        assert token == "app-scoped-token"
        return {"repository": "owner/sample", "project": "sample", "environment": "preview"}

    assert app_init._verify_agent_application_identity(
        request, Path("/unused"), manifest, identity, "app-scoped-token")["repository"] == "owner/sample"
    for wrong in ({"repository": "other/sample", "project": "sample", "environment": "preview"},
                  {"repository": "owner/sample", "project": "different", "environment": "preview"},
                  {"repository": "owner/sample", "project": "sample", "environment": "main"}):
        with pytest.raises(RuntimeError, match="拒绝注销"):
            app_init._verify_agent_application_identity(
                lambda *_a, **_k: wrong, Path("/unused"), manifest, identity, "app-scoped-token")


def test_purge_dispatches_only_exact_registered_private_agent_paths(monkeypatch):
    root = Path("/Users/layho/Projects/app-init/owner--sample")
    calls = []

    def remove(path, account, kind, *, apply=True):
        calls.append((str(path), account, kind))
        return "removed"

    monkeypatch.setattr(app_init, "_remove_protected_agent_resource", remove)
    workspace = {"identity": {"path": "/private/var/db/base-agent-workspaces/sample",
                              "role": "agent-workspace"}}
    helper = {"identity": {"path": "/Users/_basepreview/.config/basepreview/apps/sample-git-credential"}}
    assert app_init._remove_app_path(workspace, root, False) == "preserved"
    assert app_init._remove_app_credential(helper, root, False) == "preserved"
    assert calls == []
    assert app_init._remove_app_path(workspace, root, True) == "removed"
    assert app_init._remove_app_credential(helper, root, True) == "removed"
    assert [call[1:] for call in calls] == [("_basepreview", "directory"), ("_basepreview", "credential")]
    workspace["identity"]["path"] += "-other"
    helper["identity"]["path"] += "-other"
    with pytest.raises(RuntimeError, match="白名单"):
        app_init._remove_app_path(workspace, root, True)
    with pytest.raises(RuntimeError, match="白名单"):
        app_init._remove_app_credential(helper, root, True)


def test_purge_uses_privileged_cleanup_for_coordinator_directory_entry(monkeypatch):
    root = Path("/Users/layho/Projects/app-init/owner--sample")
    runtime = Path("/private/var/db/base-agent-app-automation/sample")
    resource = {"identity": {"path": str(runtime), "role": "agent-runtime"}}
    calls = []

    def remove(path, account, kind, *, apply=True):
        calls.append((path, account, kind, apply))
        return "removed"

    monkeypatch.setattr(app_init, "_remove_protected_agent_resource", remove)
    assert app_init._remove_app_path(resource, root, False) == "preserved"
    assert app_init._remove_app_path(resource, root, True, apply=False) == "removed"
    assert app_init._remove_app_path(resource, root, True) == "removed"
    for invalid in (runtime.parent, runtime.with_name("other")):
        resource["identity"]["path"] = str(invalid)
        with pytest.raises(RuntimeError, match="白名单"):
            app_init._remove_app_path(resource, root, True)
    assert calls == [(runtime, "layho", "directory", False),
                     (runtime, "layho", "directory", True)]


def test_private_cleanup_refuses_symlink_ancestors_and_is_idempotent(tmp_path):
    import pwd
    import subprocess

    root = tmp_path.resolve()
    owned = root / "owned"
    owned.mkdir()
    item = owned / "secret"
    item.write_text("keep")
    item.chmod(0o600)
    alias = root / "alias"
    alias.symlink_to(owned)
    user = pwd.getpwuid(os.getuid()).pw_name
    command = [sys.executable, "-I", "-c", app_init._REMOVE_AGENT_RESOURCE]
    assert subprocess.run([*command, str(alias / "secret"), user, "credential"],
                          capture_output=True).returncode != 0
    assert item.read_text() == "keep"
    for _ in range(2):
        assert subprocess.run([*command, str(item), user, "credential"],
                              capture_output=True).returncode == 0
    assert not item.exists()


def test_purge_refuses_credential_reached_through_symlink_parent(tmp_path):
    actual = tmp_path / "actual"
    checkout = actual / "owner--sample-preview"
    (checkout / ".git").mkdir(parents=True)
    credential = checkout / ".git" / "app-init-credentials"
    credential.write_text("secret")
    credential.chmod(0o600)
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    root = alias / "owner--sample"
    path = root.with_name(root.name + "-preview") / ".git" / "app-init-credentials"
    resource = {"identity": {"path": str(path), "environment": "preview", "purpose": "forge-git"}}

    with pytest.raises(RuntimeError, match="凭据资源类型异常"):
        app_init._remove_app_credential(resource, root, True)

    assert credential.read_text() == "secret"


def test_cloudflare_first_run_does_not_save_invalid_config(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "invalid")
    monkeypatch.setattr(app_init, "getpass", lambda prompt: "sample_token")
    path = tmp_path / "cloudflare.json"
    with pytest.raises(RuntimeError, match="account_id"):
        app_init.load_cloudflare_config(path)
    assert not path.exists()


def test_install_deps_only_installs_missing_homebrew_packages(monkeypatch):
    installed = []

    def which(command, **kwargs):
        return command if command == "brew" or installed else None

    def pg_bin():
        if not installed:
            raise RuntimeError("missing postgres")
        return Path("/opt/homebrew/opt/postgresql@17/bin")

    def run(command, **kwargs):
        if command[0] == "brew":
            installed.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(app_init.shutil, "which", which)
    monkeypatch.setattr(app_init, "pg_bin", pg_bin)
    monkeypatch.setattr(app_init.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="--install-deps"):
        app_init.check_dependencies(install=False)
    assert installed == []
    app_init.check_dependencies(install=True)
    app_init.check_dependencies(install=True)
    assert installed == [["brew", "install", "node", "postgresql@17"]]


def test_https_service_credential_is_private_and_scoped(tmp_path):
    root = tmp_path / "app with spaces"
    subprocess.run(["git", "init", "-q", root], check=True)
    app_init.configure_service_git(root, "example/demo-app", "test_token", "http://127.0.0.1:7890")
    credential_file = root / ".git" / "app-init-credentials"
    assert stat.S_IMODE(credential_file.stat().st_mode) == 0o600
    assert app_init.git(root, "config", "--local", "http.proxy") == "http://127.0.0.1:7890"

    def fill(path):
        return subprocess.run(
            ["git", "-C", root, "credential", "fill"],
            input=f"protocol=https\nhost=github.com\npath={path}\n\n",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True, text=True,
        )

    assert "password=test_token" in fill("example/demo-app.git").stdout
    assert fill("example/other.git").returncode != 0


def test_gitea_seed_only_records_a_local_port_without_host_enrollment(tmp_path, monkeypatch):
    """Gitea --seed-only must keep a port for the generated app and stay off the host."""
    calls = []
    seen = {}

    def forbid(name):
        def rejected(*_args, **_kwargs):
            raise AssertionError(name)
        return rejected

    def fake_git(path, *args, github_login=False):
        if args[:2] == ("rev-parse", "HEAD"):
            return "c" * 40
        if args[:1] == ("ls-remote",):
            return ""
        if args[:3] == ("remote", "get-url", "origin"):
            return "http://127.0.0.1:3000/example/a510-seed.git"
        raise AssertionError(args)

    def fake_seed(source, remote, target, repository, title, domain, port, label, *, github_login=False):
        calls.append(("seed", port, domain, repository))
        target.mkdir(parents=True)
        (target / ".app-init.json").write_text(json.dumps({
            "repository": repository, "domain": domain, "label": label, "port": port,
        }), encoding="utf-8")
        return json.loads((target / ".app-init.json").read_text(encoding="utf-8"))

    monkeypatch.setattr(app_init, "git", fake_git)
    monkeypatch.setattr(app_init, "application_directory", lambda home, repo: tmp_path / "app")
    monkeypatch.setattr(app_init, "configured_gitea_token", lambda: "a" * 40)
    monkeypatch.setattr(app_init, "ensure_forge_repository", lambda repository, token: calls.append(("repo", repository)))
    def fake_find_port(start):
        seen["start"] = start
        return 18971

    monkeypatch.setattr(app_init, "find_environment_ports",
                        lambda start, **_kwargs: (fake_find_port(start), 19971))
    monkeypatch.setattr(app_init, "seed", fake_seed)
    monkeypatch.setattr(app_init, "configure_github_transport", lambda root, remote: calls.append(("transport",)))
    monkeypatch.setattr(app_init, "map_domain", forbid("map_domain"))
    monkeypatch.setattr(app_init, "load_cloudflare_config", forbid("load_cloudflare_config"))
    monkeypatch.setattr(app_init, "enroll_agent_service", forbid("enroll_agent_service"))
    monkeypatch.setattr(app_init, "register_app_source", forbid("register_app_source"))
    monkeypatch.setattr(app_init, "install_app_automation", forbid("install_app_automation"))
    monkeypatch.setattr(app_init, "enroll_foundation_scheduler", forbid("enroll_foundation_scheduler"))
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_INIT_REPO", "example/a510-seed")
    monkeypatch.setenv("APP_INIT_DOMAIN", "a510-seed.example.test")
    monkeypatch.setattr(sys, "argv", ["app_init.py", "--gitea", "--seed-only"])
    assert app_init.main() == 0
    assert ("repo", "example/a510-seed") in calls
    assert ("seed", 18971, "a510-seed.example.test", "example/a510-seed") in calls
    label = "com.appinit." + hashlib.sha256(b"example/a510-seed").hexdigest()[:12]
    assert seen["start"] == 18000 + int(label.rsplit(".", 1)[-1], 16) % 8000
    meta = json.loads((tmp_path / "app" / ".app-init.json").read_text(encoding="utf-8"))
    assert meta["port"] == 18971


@pytest.mark.parametrize("scoped", [False, True])
def test_existing_gitea_application_resume_defines_transport_mode_before_deploy(tmp_path, monkeypatch, scoped):
    root = tmp_path / "existing-app"
    root.mkdir()
    repository = "example/lifecycle-resume"
    domain = "lifecycle-resume.example.test"
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    meta = {"repository": repository, "domain": domain, "port": 18971, "label": label,
            "title": "Lifecycle Resume", "environments": {"preview": {
                "domain": "pre-lifecycle-resume.example.test", "port": 19971}}}
    (root / ".app-init.json").write_text(json.dumps(meta), encoding="utf-8")
    observed = {}

    def fake_git(path, *args, **_kwargs):
        if str(path) == str(app_init.SOURCE) and args == ("rev-parse", "HEAD"):
            return "a" * 40
        if args == ("remote", "get-url", "origin"):
            return "http://127.0.0.1:3000/" + repository + ".git"
        raise AssertionError((path, args))

    def deploy_environments(*_args, **kwargs):
        observed["github_login"] = kwargs["github_login"]
        observed["deployment"] = kwargs.get("hostops")
        return tmp_path / "existing-app-preview", app_init.preview_metadata(meta)

    monkeypatch.setattr(app_init, "application_directory", lambda *_args: root)
    monkeypatch.setattr(app_init, "check_dependencies", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_init, "load_cloudflare_config", lambda *_args: {})
    monkeypatch.setattr(app_init, "map_domain", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(app_init, "configured_gitea_token", lambda: "a" * 40)
    monkeypatch.setattr(app_init, "ensure_forge_repository", lambda *_args: None)
    monkeypatch.setattr(app_init, "require_github_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_init, "reserve_environment_ports", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_init, "initialize_app_resource_manifest", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_init, "git", fake_git)
    monkeypatch.setattr(app_init, "configure_github_transport", lambda *_args: None)
    monkeypatch.setattr(app_init, "configure_service_git", lambda *_args: None)
    monkeypatch.setattr(app_init, "sync_rollback_test_fix", lambda *_args: None)
    monkeypatch.setattr(app_init, "deploy_application_environments", deploy_environments)
    monkeypatch.setattr(app_init, "connect_application_automation", lambda *_args, **kwargs:
                        observed.update(automation=kwargs.get("hostops")))
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_INIT_REPO", repository)
    monkeypatch.setenv("APP_INIT_DOMAIN", domain)
    monkeypatch.setenv("APP_INIT_TITLE", "Lifecycle Resume")
    monkeypatch.setenv("APP_INIT_USERNAME", "probe-admin")
    monkeypatch.setenv("APP_INIT_PASSWORD", "not-a-real-password")
    args = ["app_init.py", "--gitea"]
    profile = tmp_path / "profile"
    scopes = None
    if scoped:
        args += ["--hostops-init-profile", str(profile)]
        scopes = {"main": {"generation": 2, "delegation_file": tmp_path / "main"},
                  "preview": {"generation": 2, "delegation_file": tmp_path / "preview",
                              "registration_ids": {"prepare": "prepared"}}}
        monkeypatch.setattr(app_init, "_read_hostops_deployment_profile", lambda *_: scopes)
        monkeypatch.setattr(app_init, "_approved_hostops_port", lambda repo, service, env, scope:
                            {"main": 18971, "preview": 19971}[env])
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        config_path = tmp_path / ".config/app-init/cloudflare.json"
        config_path.parent.mkdir(parents=True)
        config_path.touch()
        monkeypatch.setattr(app_init, "run_sudo", lambda *args, **kwargs: pytest.fail("unexpected sudo"))
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(app_init.sys, "platform", "darwin")
    monkeypatch.setattr(app_init.os, "getuid", lambda: 501)

    assert app_init.main() == 0
    assert observed["github_login"] is False
    assert observed["deployment"] == scopes
    assert observed["automation"] == (scopes["preview"] if scoped else None)


def test_seeds_an_empty_git_repo_and_reuses_existing_main(tmp_path, monkeypatch):
    source_version = {"schema": 1, "repository": "layho/web-app-init-base-env", "sha": "a" * 40, "version": "0.1.5"}
    monkeypatch.setattr(app_init, "foundation_provenance", lambda source: source_version)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    repository = "example/demo-app"
    domain = "demo.example.com"
    args = (repository, "demo-app", domain, 18123, "com.appinit.demo")
    repo = tmp_path / "first"
    meta = app_init.seed(SOURCE, str(remote), repo, *args)
    assert meta["repository"] == repository
    assert meta["domain"] == domain
    assert meta["port"] == 18123
    assert meta["label"] == "com.appinit.demo"
    assert meta["foundation"] == source_version
    assert meta["environments"]["main"]["port"] == 18123
    assert meta["environments"]["preview"]["port"] == 19123
    assert meta["environments"]["preview"]["domain"] == "pre-demo.example.com"
    assert meta["runtime_mode"] == "single"
    manager = (repo / "deploy/macmini/manage.sh").read_text(encoding="utf-8")
    assert 'EXPECTED_ORIGIN="https://demo.example.com"' in manager
    assert 'test "${TRACK_BRANCH:-main}" = preview && test "${APP_BASE_PREVIEW:-0}" != 1' in manager
    assert 'PORT="$APP_INIT_PORT"' in manager
    assert 'if test "$TRACK_BRANCH" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then' in manager
    assert 'expected_origin="https://pre-demo.example.com"' in manager
    assert 'test "$APP_PUBLIC_ORIGIN" = "$expected_origin"' in manager
    assert (repo / "app/foundation_version.py").is_file()
    # Regression: Panel rebuild failed at pytest collection when these modules
    # were absent even though app/main.py imported them.
    for module in ("admin_settings", "feedback_delivery", "manual_pr_actions",
                   "preview_macci_target",
                   "pr_conflict_controls", "pr_draft_controls", "hostops",
                   "notification_view"):
        assert (repo / "app" / f"{module}.py").is_file()
    import ast
    package = ast.parse((repo / "app/main.py").read_text(encoding="utf-8"))
    for node in ast.walk(package):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
            for entry in node.names:
                assert (repo / "app" / f"{entry.name}.py").is_file(), entry.name
    # The W11 route graph uses absolute imports across all eleven control packages.
    for name in ("control_events", "control_deploy", "control_identity",
                 "control_lifecycle", "control_upgrade"):
        files = sorted((SOURCE / "app" / name).rglob("*.py"))
        assert files, name
        for source_file in files:
            assert (repo / source_file.relative_to(SOURCE)).is_file(), source_file
    workflow = (repo / ".gitea/workflows/delivery-ci.yml").read_text(encoding="utf-8")
    # Execute the generated prepare predicate with the same fetched SHA inputs.
    import textwrap
    guard = textwrap.dedent(workflow.split("          pr = event.get", 1)[1].split("          parser =", 1)[0].split("\n", 1)[1])
    import re
    from types import SimpleNamespace
    repo_name = json.loads((repo / ".app-init.json").read_text())["repository"]
    head, base = "a" * 40, "b" * 40
    for branch, source, owner, base_sha, allowed in (
        ("preview", "agent/task", repo_name, base, True),
        ("main", "base-upgrade/" + head, repo_name, base, True),
        ("main", f"base-upgrade/{head}-{base}", repo_name, base, True),
        ("main", f"base-upgrade/{head}-{head}", repo_name, base, False),
        ("main", f"base-upgrade/{head}-{base}", "other/fork", base, False),
        ("main", f"base-upgrade/{head}-{base}-{base}", repo_name, base, False),
        ("main", "agent/task", repo_name, base, False),
        ("main", "base-upgrade/" + head, "other/fork", base, False),
        ("main", "base-upgrade/" + head, repo_name, head, False),
    ):
        pr = {"head": {"ref": source, "sha": head, "repo": {"full_name": owner}},
              "base": {"ref": branch, "sha": base_sha, "repo": {"full_name": repo_name}}}
        context = {"pr": pr, "re": re, "sys": SimpleNamespace(argv=["", "", base, head], exit=sys.exit)}
        if allowed:
            exec(guard, context)
        else:
            with pytest.raises(SystemExit):
                exec(guard, context)
    assert workflow.count("V080_DEP_LOCK_SHA") == 0
    assert "application dependency manifests present" in workflow
    assert "R-APP-CI" in (repo / "app/verify.py").read_text(encoding="utf-8")
    assert (repo / "deploy/macci/merge_refresh.py").is_file()
    assert (repo / "deploy/macci/preview_journal.py").is_file()
    assert (repo / "tests/test_hostops_gateway.py").is_file()
    assert (repo / "app/host_service_console.py").is_file()
    assert (repo / "tests/test_host_service_console.py").is_file()
    assert (repo / "frontend/src/HostServiceConsole.tsx").is_file()
    assert (repo / "frontend/src/hostops-view.d.mts").is_file()
    # Every explicit Node test entry must be included in a generated application.
    frontend_package = json.loads((repo / "frontend/package.json").read_text(encoding="utf-8"))
    test_entries = [entry for entry in frontend_package["scripts"]["test"].split()
                    if entry.endswith(".mjs")]
    assert test_entries
    assert any(entry.startswith("tests/") for entry in test_entries)
    for entry in test_entries:
        assert (repo / "frontend" / entry).is_file(), entry
    assert (repo / "app/hostops_tasks.py").is_file()
    assert (repo / "app/module_sdk.py").is_file()
    assert (repo / "app/integration_diagnostics.py").is_file()
    assert (repo / "app/integration_queue.py").is_file()
    assert (repo / "tests/test_integration_diagnostics.py").is_file()
    assert (repo / "app_modules/registry.py").is_file()
    assert (repo / "tests/test_module_sdk.py").is_file()
    assert (repo / "tests/test_hostops_tasks.py").is_file()
    generated_test = (repo / "tests/test_auth.py").read_text(encoding="utf-8")
    assert 'expected = json.loads(info_file.read_text(encoding="utf-8"))' in generated_test
    assert 'design_keys & data.keys()' in generated_test
    assert 'assert guide["scope"] == "foundation"' not in generated_test
    assert (repo / "app/upgrade_status.py").is_file()
    assert (repo / "tests/test_upgrade_status.py").is_file()
    assert "基座版本" in (repo / "frontend/src/ProjectInfoPage.tsx").read_text()
    initial = app_init.git(repo, "rev-parse", "HEAD")
    assert "hash_password" in (repo / "app/auth.py").read_text()
    assert not (repo / ".env").exists()
    assert not (repo / "app/ti_client.py").exists()
    assert "class Product" not in (repo / "app/models.py").read_text()
    info = json.loads((repo / "app/project_info.json").read_text())
    assert info["tasks"] == []
    assert info["operating_guide"]["scope"] == "application"
    assert info["development_loop"] and all(stage["id"] != "publish-main" for stage in info["development_loop"])
    assert "Gitea 仓库删除不会停止" in " ".join(info["operating_guide"]["cautions"])
    assert "基座正式发布" not in info["operating_guide"]["title"]
    assert "example/demo-app" in (repo / "scripts/sync_feedback.py").read_text()
    assert (repo / "deploy/macmini/release.py").exists()
    assert app_init.seed(SOURCE, str(remote), tmp_path / "second", *args) == meta
    assert app_init.git(tmp_path / "second", "rev-parse", "HEAD") == initial
    assert app_init.git(repo, "rev-list", "--count", "HEAD") == "1"


@pytest.mark.parametrize(("repository", "domain", "provider"), [
    ("example/issue513-probe", "issue513-probe.example.test", "gitea"),
    ("layho/hunter", "hunter.example.test", "gitea"),
    ("example/issue513-github-probe", "github-probe.example.test", "github"),
    ("layho/panel", "panel.example.test", "github"),
])
def test_generated_manager_keeps_main_and_preview_origins_repo_scoped(
        tmp_path, monkeypatch, repository, domain, provider):
    """Exercise generated origin handling for multiple app identities and both forges."""
    monkeypatch.setenv("APP_FORGE_PROVIDER", provider)
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setattr(app_init, "foundation_provenance", lambda _source: {
        "schema": 1, "repository": "layho/web-app-init-base-env", "sha": "a" * 40, "version": "0.1.0"})
    remote = tmp_path / (repository.rsplit("/", 1)[-1] + ".git")
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    target = tmp_path / (repository.rsplit("/", 1)[-1] + "-checkout")
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]

    app_init.seed(SOURCE, str(remote), target, repository, repository.rsplit("/", 1)[-1],
                  domain, 18123, label)

    manager = (target / "deploy/macmini/manage.sh").read_text(encoding="utf-8")
    assert f'EXPECTED_ORIGIN="https://{domain}"' in manager
    assert 'if test "$TRACK_BRANCH" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then' in manager
    assert f'expected_origin="https://pre-{domain}"' in manager
    assert 'test "$APP_PUBLIC_ORIGIN" = "$expected_origin"' in manager
    preview_port = 19123
    accepted = subprocess.run(
        ["bash", str(target / "deploy/macmini/manage.sh"), "__matrix_probe__"],
        env={**os.environ, "TRACK_BRANCH": "preview", "APP_INIT_PORT": str(preview_port)},
        capture_output=True, text=True, check=False)
    assert accepted.returncode == 2 and "Usage:" in accepted.stderr
    rejected = subprocess.run(
        ["bash", str(target / "deploy/macmini/manage.sh"), "__matrix_probe__"],
        env={**os.environ, "TRACK_BRANCH": "preview", "APP_INIT_PORT": "17999"},
        capture_output=True, text=True, check=False)
    assert rejected.returncode == 2 and "Unsafe application Preview port" in rejected.stderr
    if provider == "gitea":
        assert app_init.forge_remote(repository) == f"http://127.0.0.1:3000/{repository}.git"
        assert app_init.forge_web(repository) == f"http://127.0.0.1:3000/{repository}"
    else:
        assert app_init.forge_remote(repository) == f"https://github.com/{repository}.git"
        assert app_init.forge_web(repository) == f"https://github.com/{repository}"


def test_cloudflare_mapping_preserves_routes_and_rejects_conflicts(monkeypatch, tmp_path):
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    config = {"zone_id": "zone", "account_id": "account", "tunnel_id": "test-tunnel"}
    old_route = {"hostname": "other.example.com", "service": "http://127.0.0.1:8018"}
    fallback = {"service": "http_status:404"}
    remote = {"originRequest": {"connectTimeout": 8}, "ingress": [old_route, fallback]}
    calls = []

    def api(config, method, path, data=None):
        calls.append((method, path, data))
        if method != "GET":
            return {}
        if "dns_records" in path:
            return []
        return {"config": remote}

    monkeypatch.setattr(app_init, "cloudflare", api)
    app_init.map_domain(config, "demo.example.com", 18123)
    assert [method for method, _, _ in calls] == ["GET", "GET"]
    calls.clear()
    app_init.map_domain(config, "demo.example.com", 18123, apply=True)
    assert [method for method, _, _ in calls] == ["GET", "GET", "PUT", "POST"]
    new_rule, *others = calls[2][2]["config"]["ingress"]
    assert new_rule == {"hostname": "demo.example.com", "service": "http://127.0.0.1:18123"}
    assert others == [old_route, fallback]
    assert calls[2][2]["config"]["originRequest"] == remote["originRequest"]
    calls.clear()
    with pytest.raises(RuntimeError, match="其他回源"):
        app_init.map_domain(config, "other.example.com", 18123, apply=True)
    assert [method for method, _, _ in calls] == ["GET", "GET"]


def test_cloudflare_read_retries_transient_transport_failure(monkeypatch):
    from urllib.error import URLError

    calls = []
    sleeps = []

    def request(method, url, *, token, data=None):
        calls.append((method, url, token, data))
        if len(calls) == 1:
            raise URLError(TimeoutError("TLS handshake timed out"))
        return {"success": True, "result": {"ok": True}}, {}

    monkeypatch.setattr(app_init, "request", request)
    monkeypatch.setattr(app_init.time, "sleep", sleeps.append)

    result = app_init.cloudflare({"api_token": "secret-test-token"}, "GET", "/zones")

    assert result == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [0.5]


def test_cloudflare_read_retries_are_bounded_and_sanitized(monkeypatch):
    from urllib.error import URLError

    calls = []
    sleeps = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        raise URLError(TimeoutError("private TLS detail"))

    monkeypatch.setattr(app_init, "request", request)
    monkeypatch.setattr(app_init.time, "sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="Cloudflare GET transport failed after 3 attempt") as caught:
        app_init.cloudflare({"api_token": "secret-test-token"}, "GET", "/zones")

    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]
    assert "secret-test-token" not in str(caught.value)
    assert "private TLS detail" not in str(caught.value)


def test_cloudflare_http_auth_failure_does_not_retry(monkeypatch):
    calls = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("GET https://api.cloudflare.com/client/v4/zones 返回 HTTP 401")

    monkeypatch.setattr(app_init, "request", request)
    monkeypatch.setattr(app_init.time, "sleep", lambda _: pytest.fail("HTTP errors must not retry"))

    with pytest.raises(RuntimeError, match="HTTP 401") as caught:
        app_init.cloudflare({"api_token": "secret-test-token"}, "GET", "/zones")
    assert len(calls) == 1
    assert "secret-test-token" not in str(caught.value)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_cloudflare_mutations_do_not_retry_ambiguous_transport_failure(monkeypatch, method):
    from urllib.error import URLError

    calls = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        raise URLError(TimeoutError("TLS handshake timed out"))

    monkeypatch.setattr(app_init, "request", request)
    monkeypatch.setattr(app_init.time, "sleep", lambda _: pytest.fail("mutation must not retry"))

    with pytest.raises(RuntimeError, match="Cloudflare .* transport failed after 1 attempt"):
        app_init.cloudflare({"api_token": "secret-test-token"}, method, "/zones", data={})
    assert len(calls) == 1


def test_db_job_repairs_only_known_legacy_plist(tmp_path, monkeypatch):
    import plistlib

    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["sudo", "install"]:
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(app_init.subprocess, "run", run)
    label = "com.appinit.test.db"
    path = tmp_path / (label + ".plist")
    def install():
        app_init.install_job(tmp_path, label, ["postgres"], keepalive=True)
    install()
    payload = plistlib.loads(path.read_bytes())
    assert payload["EnvironmentVariables"].pop("LC_ALL") == "C"
    path.write_bytes(plistlib.dumps(payload))
    calls.clear()
    install()
    assert [args[2] for args in calls if args[:2] == ["sudo", "launchctl"]] == ["bootout", "bootstrap"]
    calls.clear()
    install()
    assert all(args[0] != "sudo" for args in calls)
    payload["UserName"] = "another-user"
    path.write_bytes(plistlib.dumps(payload))
    with pytest.raises(RuntimeError, match="不同内容"):
        install()
    assert all(args[0] != "sudo" for args in calls)


def test_public_sha_failure_reports_expected_and_observed(tmp_path, monkeypatch):
    expected, observed = "1" * 40, "2" * 40
    monkeypatch.setattr(app_init, "public_request", lambda *args: ({"running_sha": observed}, {}))
    clock = iter([0, 0, 0, 130, 130, 130])
    monkeypatch.setattr(app_init.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(app_init.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match=f"期望 {expected}，公网返回 {observed}"):
        app_init.verify_public(tmp_path, "app.example.com", expected, "user", "secret", "example/app", "test-token")


def test_public_login_handles_extra_edge_cookie(monkeypatch):
    from email.message import Message

    def request(method, url, **kwargs):
        if method == "POST":
            headers = Message()
            headers.add_header("Set-Cookie", "edge=other; Secure")
            headers.add_header("Set-Cookie", "webapp_session=test; Secure; HttpOnly; Path=/api")
            return {"authenticated": True}, headers
        assert kwargs["headers"]["Cookie"] == "webapp_session=test"
        return {"username": "admin", "csrf_token": "csrf"}, {}

    monkeypatch.setattr(app_init, "public_request", request)
    assert app_init.verify_login("https://app.example.com", "admin", "password")["X-CSRF-Token"] == "csrf"


def test_provenance_real_git_checkout(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    subprocess.run(["git", "init", "-q", root], check=True)
    (root / "app").mkdir()
    (root / "app/release_notes.json").write_text('[{"version":"0.1.6"}]')
    app_init.git(root, "add", ".")
    app_init.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    actual = app_init.foundation_provenance(root)
    assert actual == {"schema": 1, "repository": "layho/web-app-init-base-env", "sha": app_init.git(root, "rev-parse", "HEAD"), "version": "0.1.6"}
    (root / "app/release_notes.json").write_text('[{"version":"0.1.7"}]')
    with pytest.raises(ValueError, match="checkout is not clean"):
        app_init.foundation_provenance(root)


def test_application_directory_uses_projects_for_new_apps(tmp_path):
    assert app_init.application_directory(tmp_path, "example/demo") == tmp_path / "Projects" / "app-init" / "example--demo"


def test_application_directory_keeps_legacy_existing_install(tmp_path):
    legacy = tmp_path / "Applications" / "app-init" / "example--demo"
    legacy.mkdir(parents=True)
    assert app_init.application_directory(tmp_path, "example/demo") == legacy


def test_application_directory_rejects_duplicate_installations(tmp_path):
    legacy = tmp_path / "Applications" / "app-init" / "example--demo"
    preferred = tmp_path / "Projects" / "app-init" / "example--demo"
    legacy.mkdir(parents=True)
    preferred.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="新旧两处应用目录"):
        app_init.application_directory(tmp_path, "example/demo")


def test_environment_port_selection_skips_a_partial_collision(monkeypatch):
    occupied = {19000 + 1000}
    monkeypatch.setattr(app_init, "probe_port", lambda port: "in-use" if port in occupied else "free")
    assert app_init.find_environment_ports(19000) == (19001, 20001)


def test_environment_port_reservation_is_atomic_and_reusable(tmp_path):
    port = app_init.find_environment_ports(21000, home=tmp_path, repository="owner/app")
    root = app_init.reserve_environment_ports(tmp_path, "owner/app", "com.appinit.test", *port)
    from port_reservation import inventory
    rows = inventory(root)
    assert {(row["port"], row["environment"]) for row in rows} == {
        (port[0], "main"), (port[1], "preview")}
    assert app_init.reserve_environment_ports(tmp_path, "owner/app", "com.appinit.test", *port) == root


def test_initialization_lock_serializes_one_app_but_not_another(tmp_path):
    apps = tmp_path / "Projects/app-init"
    apps.mkdir(parents=True)
    first = app_init.application_lock_path(apps, "owner/first")
    second = app_init.application_lock_path(apps, "owner/second")
    assert first != second
    with app_init.initialization_lock(first):
        with app_init.initialization_lock(second):
            pass
        with pytest.raises(RuntimeError, match="另一项应用初始化正在执行"):
            with app_init.initialization_lock(first):
                pass


def test_initialization_lock_excludes_a_concurrent_process(tmp_path):
    lock = app_init.application_lock_path(tmp_path, "owner/app")
    script = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('app_init', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    with module.initialization_lock(Path(sys.argv[2])):
        pass
except RuntimeError as error:
    if '另一项应用初始化正在执行' not in str(error):
        raise
    raise SystemExit(23)
raise SystemExit(0)
"""
    source = SOURCE / "deploy/app-init/app_init.py"

    with app_init.initialization_lock(lock):
        result = subprocess.run([sys.executable, "-c", script, str(source), str(lock)],
                                capture_output=True, text=True, timeout=10)

    assert result.returncode == 23, result.stdout + result.stderr


def test_preview_checkout_is_cloned_from_the_preview_ref_and_reused(tmp_path):
    bare = tmp_path / "app.git"
    subprocess.run(["git", "init", "--bare", "-q", bare], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", seed], check=True)
    subprocess.run(["git", "-C", seed, "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", seed, "config", "user.email", "test@example.invalid"], check=True)
    (seed / "README.md").write_text("main\n")
    (seed / ".app-init.json").write_text(json.dumps({
        "repository": "owner/app", "domain": "app.example.com", "port": 19001,
        "label": "com.appinit.abc"}))
    subprocess.run(["git", "-C", seed, "add", "README.md", ".app-init.json"], check=True)
    subprocess.run(["git", "-C", seed, "commit", "-qm", "main"], check=True)
    subprocess.run(["git", "-C", seed, "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", seed, "branch", "preview"], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "preview"], check=True)
    root = tmp_path / "app"
    subprocess.run(["git", "clone", "-q", "-b", "main", bare, root], check=True)

    preview = app_init.prepare_preview_checkout(root, str(bare))
    assert preview == tmp_path / "app-preview"
    assert app_init.git(preview, "branch", "--show-current") == "preview"
    assert app_init.prepare_preview_checkout(root, str(bare)) == preview


def _preview_recovery_fixture(tmp_path):
    bare = tmp_path / "app.git"
    subprocess.run(["git", "init", "--bare", "-q", bare], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", seed], check=True)
    subprocess.run(["git", "-C", seed, "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", seed, "config", "user.email", "test@example.invalid"], check=True)
    (seed / "README.md").write_text("initial\n")
    identity = {"repository": "owner/app", "domain": "app.example.com", "port": 19001,
                "label": "com.appinit.abc"}
    (seed / ".app-init.json").write_text(json.dumps(identity))
    subprocess.run(["git", "-C", seed, "add", "README.md", ".app-init.json"], check=True)
    subprocess.run(["git", "-C", seed, "commit", "-qm", "initial"], check=True)
    subprocess.run(["git", "-C", seed, "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", seed, "branch", "preview"], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "preview"], check=True)
    root = tmp_path / "app"
    subprocess.run(["git", "clone", "-q", "-b", "main", bare, root], check=True)
    preview = app_init.prepare_preview_checkout(root, str(bare))
    return bare, seed, root, preview


@pytest.mark.parametrize("provider", ["gitea", "github"])
def test_existing_preview_checkout_fast_forwards_remote_candidate(tmp_path, monkeypatch, provider):
    bare, seed, root, preview = _preview_recovery_fixture(tmp_path)
    (seed / "README.md").write_text("merged candidate\n")
    subprocess.run(["git", "-C", seed, "commit", "-qam", "merged candidate"], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "HEAD:preview"], check=True)
    monkeypatch.setenv("APP_FORGE_PROVIDER", provider)
    candidate = subprocess.check_output(
        ["git", "-C", seed, "rev-parse", "HEAD"], text=True).strip()

    assert app_init.prepare_preview_checkout(root, str(bare)) == preview
    assert app_init.git(preview, "rev-parse", "HEAD") == candidate
    assert (preview / "README.md").read_text() == "merged candidate\n"


def test_existing_preview_checkout_refuses_non_fast_forward_without_rewriting(tmp_path):
    bare, seed, root, preview = _preview_recovery_fixture(tmp_path)
    subprocess.run(["git", "-C", preview, "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", preview, "config", "user.email", "test@example.invalid"], check=True)
    (preview / "README.md").write_text("local commit\n")
    subprocess.run(["git", "-C", preview, "commit", "-qam", "local commit"], check=True)
    local_head = app_init.git(preview, "rev-parse", "HEAD")
    (seed / "README.md").write_text("remote commit\n")
    subprocess.run(["git", "-C", seed, "commit", "-qam", "remote commit"], check=True)
    subprocess.run(["git", "-C", seed, "push", "-q", "origin", "preview", "--force"], check=True)

    with pytest.raises(RuntimeError, match="不是远端 preview 的祖先"):
        app_init.prepare_preview_checkout(root, str(bare))
    assert app_init.git(preview, "rev-parse", "HEAD") == local_head
    assert (preview / "README.md").read_text() == "local commit\n"


def test_existing_preview_checkout_refuses_tracked_edits_before_fetch_merge(tmp_path):
    bare, _seed, root, preview = _preview_recovery_fixture(tmp_path)
    (preview / "README.md").write_text("preserve this edit\n")

    with pytest.raises(RuntimeError, match="未提交的跟踪文件"):
        app_init.prepare_preview_checkout(root, str(bare))
    assert (preview / "README.md").read_text() == "preserve this edit\n"


def test_environment_deployment_targets_main_and_preview_independently(monkeypatch, tmp_path):
    root = tmp_path / "app"
    preview_root = tmp_path / "app-preview"
    calls = []
    monkeypatch.setattr(app_init, "deploy", lambda path, meta, *args, **kwargs:
                        calls.append((path, meta["domain"], meta["port"], meta["label"], kwargs["track"])))
    monkeypatch.setattr(app_init, "prepare_preview_checkout", lambda *_args, **_kwargs: preview_root)
    monkeypatch.setattr(app_init, "git", lambda *_args, **_kwargs: "a" * 40)
    monkeypatch.setattr(app_init, "configure_github_transport", lambda *_args: None)
    monkeypatch.setattr(app_init, "configure_service_git", lambda *_args: None)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    meta = {"repository": "owner/app", "domain": "app.example.com", "port": 19001,
            "label": "com.appinit.abc", "environments": {"preview": {
                "domain": "pre-app.example.com", "port": 20001}}}
    got_preview, got_metadata = app_init.deploy_application_environments(
        root, meta, "unchanged-password", "admin", "forge-token", {}, "http://gitea/app.git")
    assert got_preview == preview_root
    assert got_metadata["environment"] == "preview"
    assert calls == [
        (root, "app.example.com", 19001, "com.appinit.abc", "main"),
        (preview_root, "pre-app.example.com", 20001, "com.appinit.abc.preview", "preview"),
    ]


def test_environment_deployment_reuses_only_live_matching_main_checkpoint(monkeypatch, tmp_path, capsys):
    root = tmp_path / "app"
    preview_root = tmp_path / "app-preview"
    sha = "a" * 40
    app_init.record_init_progress(root, "main_deployment", "complete", sha)
    calls = []

    def git(path, *args, **_kwargs):
        if args == ("branch", "--show-current"):
            return "main"
        if args == ("status", "--porcelain", "--untracked-files=no"):
            return ""
        if args == ("rev-parse", "HEAD"):
            return sha
        raise AssertionError(args)

    monkeypatch.setattr(app_init, "git", git)
    monkeypatch.setattr(app_init, "version_matches", lambda url, observed: url ==
                        "http://127.0.0.1:19001" and observed == sha)
    monkeypatch.setattr(app_init, "deploy", lambda path, _meta, *args, **kwargs:
                        calls.append((path, kwargs["track"])))
    monkeypatch.setattr(app_init, "prepare_preview_checkout", lambda *_args, **_kwargs: preview_root)
    monkeypatch.setattr(app_init, "configure_github_transport", lambda *_args: None)
    monkeypatch.setattr(app_init, "configure_service_git", lambda *_args: None)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    meta = {"repository": "owner/app", "domain": "app.example.com", "port": 19001,
            "label": "com.appinit.abc", "environments": {"preview": {
                "domain": "pre-app.example.com", "port": 20001}}}

    app_init.deploy_application_environments(
        root, meta, "unchanged-password", "admin", "forge-token", {}, "http://gitea/app.git")

    assert calls == [(preview_root, "preview")]
    assert f"复用已验证的 Main 检查点 {sha}" in capsys.readouterr().out
    progress = json.loads((root / "logs/app-init-progress.json").read_text())
    assert progress["stages"]["main_deployment"]["detail"] == sha
    assert progress["stages"]["preview_deployment"]["state"] == "complete"


def test_single_runtime_deploy_does_not_prepare_preview(monkeypatch, tmp_path):
    root = tmp_path / "app"
    calls = []
    monkeypatch.setattr(app_init, "deploy", lambda path, _meta, *args, **kwargs:
                        calls.append((path, kwargs["track"])))
    monkeypatch.setattr(app_init, "prepare_preview_checkout",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("preview")))
    monkeypatch.setattr(app_init, "git", lambda *_args, **_kwargs: "a" * 40)
    meta = {"repository": "owner/app", "domain": "app.example.com", "port": 19001,
            "label": "com.appinit.abc", "runtime_mode": "single"}
    got_root, got_meta = app_init.deploy_application_environments(
        root, meta, "unchanged-password", "admin", "forge-token", {}, "http://gitea/app.git")
    assert got_root == root
    assert got_meta["environment"] == "main"
    assert calls == [(root, "main")]
    progress = json.loads((root / "logs/app-init-progress.json").read_text())
    assert progress["stages"]["main_deployment"]["state"] == "complete"
    assert "preview_deployment" not in progress["stages"]


def test_launchd_preview_branch_is_explicit_without_changing_main_defaults(tmp_path, monkeypatch):
    import plistlib
    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)

    def run(args, **_kwargs):
        if args[:2] == ["sudo", "install"]:
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(app_init, "run_sudo", lambda args, **kwargs: run(["sudo", *args], **kwargs))
    monkeypatch.setattr(app_init.subprocess, "run", run)
    app_init.install_job(tmp_path, "com.appinit.test.preview.web", ["/bin/true"],
                         keepalive=True, track="preview")
    # Upgrade the exact legacy Preview plist that lacked an explicit app port.
    app_init.install_job(tmp_path, "com.appinit.test.preview.web", ["/bin/true"],
                         keepalive=True, track="preview", port=19999)
    preview = plistlib.loads((tmp_path / "com.appinit.test.preview.web.plist").read_bytes())
    assert preview["EnvironmentVariables"]["TRACK_BRANCH"] == "preview"
    assert preview["EnvironmentVariables"]["APP_INIT_PORT"] == "19999"
    app_init.install_job(tmp_path, "com.appinit.test.web", ["/bin/true"], keepalive=True)
    main = plistlib.loads((tmp_path / "com.appinit.test.web.plist").read_bytes())
    assert "TRACK_BRANCH" not in main["EnvironmentVariables"]
    assert "APP_INIT_PORT" not in main["EnvironmentVariables"]


def test_launchd_rejects_unscoped_or_out_of_range_preview_port(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "LAUNCH_DAEMONS", tmp_path)
    with pytest.raises(RuntimeError, match="应用 Preview 端口配置无效"):
        app_init.install_job(tmp_path, "com.appinit.test.web", ["/bin/true"], port=19999)
    with pytest.raises(RuntimeError, match="应用 Preview 端口配置无效"):
        app_init.install_job(tmp_path, "com.appinit.test.preview.web", ["/bin/true"],
                             track="preview", port=17999)


def test_init_progress_journal_is_atomic_private_and_redacts_secrets(tmp_path, capsys):
    root = tmp_path / "application"
    app_init.record_init_progress(root, "preview_deployment", "failed", "token=do-not-store timeout")
    path = root / "logs/app-init-progress.json"
    text = path.read_text()
    assert "do-not-store" not in text
    assert "[redacted]" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(text)["stages"]["preview_deployment"]["state"] == "failed"
    assert json.loads(capsys.readouterr().out)["state"] == "failed"


def test_app_automation_service_install_is_idempotent_without_restarting(tmp_path, monkeypatch):
    import importlib.util
    import pwd
    from types import SimpleNamespace

    with monkeypatch.context() as patch:
        patch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=1000, pw_gid=1000))
        spec = importlib.util.spec_from_file_location(
            "app_automation_install_test", SOURCE / "deploy/app-init/app_automation_install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    monkeypatch.setattr(module.os, "chown", lambda *_args: None)
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0 if args[1] in {"print", "bootstrap"} else 1)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    payload = {"Label": "com.appinit.test.preview.web", "ProgramArguments": ["/bin/true"]}
    module.write_plist(payload["Label"], payload, service_dir=tmp_path)
    calls.clear()
    module.write_plist(payload["Label"], payload, service_dir=tmp_path)
    assert calls == [["launchctl", "print", "system/com.appinit.test.preview.web"]]


def test_app_automation_private_file_is_atomic_private_and_refuses_symlinks(tmp_path, monkeypatch):
    import importlib.util
    import pwd
    from types import SimpleNamespace

    with monkeypatch.context() as patch:
        patch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
        spec = importlib.util.spec_from_file_location(
            "app_automation_private_file_test", SOURCE / "deploy/app-init/app_automation_install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    target = tmp_path / "private.token"
    module.private_file(target, "credential\n")
    assert target.read_text() == "credential\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.staging"))
    assert not list(tmp_path.glob(".*.staging"))

    link = tmp_path / "linked.token"
    link.symlink_to(target)
    with pytest.raises(RuntimeError, match="non-regular application credential path"):
        module.private_file(link, "must-not-follow\n")
    assert target.read_text() == "credential\n"

    def permission_denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "permission denied")

    monkeypatch.setattr(module.tempfile, "mkstemp", permission_denied)
    with pytest.raises(PermissionError, match=r"installer_euid=.*parent=uid="):
        module.private_file(tmp_path / "blocked.token", "credential\n")


def _scheduler_script(tmp_path, monkeypatch):
    script = tmp_path / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    script.parent.mkdir(parents=True)
    script.write_text("# installed scheduler runtime")
    script.chmod(0o600)
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    root = tmp_path / "example--demo"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(b"example/demo").hexdigest()[:12]
    meta = {"repository": "example/demo", "label": label, "domain": "demo.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-demo.example.test",
               "port": 19321, "environment": "preview"}
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    import application_resources
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    return script, root, {**meta, "foundation": {"sha": "a" * 40}}


def _scheduler_success(args):
    identity = app_init._lifecycle_identity("example/demo", "main")
    request_id = args[args.index("--registration-request-id") + 1]
    return subprocess.CompletedProcess(args, 0, stdout=json.dumps({
        "schema": 1, "identity": identity, "registration_request_id": request_id,
        "registration_generation": 5, "state": "active",
        "authorization": {"auto_merge": "active"}}))


def test_scheduler_lifecycle_registration_is_exact_and_idempotent(tmp_path, monkeypatch):
    _script, root, meta = _scheduler_script(tmp_path, monkeypatch)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        assert args[2:4] == ["lifecycle", "register"]
        return _scheduler_success(args)

    monkeypatch.setattr(app_init.subprocess, "run", fake_run)
    assert app_init.enroll_foundation_scheduler(root, meta)
    assert app_init.enroll_foundation_scheduler(root, meta)
    first_id = calls[0][calls[0].index("--registration-request-id") + 1]
    second_id = calls[1][calls[1].index("--registration-request-id") + 1]
    assert first_id == second_id
    assert "--environment" in calls[0] and calls[0][calls[0].index("--environment") + 1] == "main"
    assert calls[0][calls[0].index("--mode") + 1] == "create"
    import application_resources
    assert application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]["registration_generation"] == 5


def test_scheduler_lifecycle_registration_refuses_an_unrecognized_old_cli(tmp_path, monkeypatch):
    _script, root, meta = _scheduler_script(tmp_path, monkeypatch)
    calls = []
    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 2, stderr="unrecognized arguments: lifecycle")

    monkeypatch.setattr(app_init.subprocess, "run", fake_run)
    assert not app_init.enroll_foundation_scheduler(root, meta)
    assert len(calls) == 1 and calls[0][2:4] == ["lifecycle", "register"]
    import application_resources
    lifecycle = application_resources.load_manifest(root)["lifecycle"]["scheduler/main"]
    assert lifecycle["state"] == "registering" and lifecycle["registration_generation"] is None


def test_enrollment_keeps_a_grant_failure(tmp_path, monkeypatch):
    _script, root, meta = _scheduler_script(tmp_path, monkeypatch)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, stderr="scheduler_failed")

    monkeypatch.setattr(app_init.subprocess, "run", fake_run)
    assert app_init.enroll_foundation_scheduler(root, meta) is False
    assert len(calls) == 1 and calls[0][2:4] == ["lifecycle", "register"]


def test_scheduler_registration_rejects_wrong_identity_generation_or_missing_auto_merge(tmp_path, monkeypatch):
    _script, root, meta = _scheduler_script(tmp_path, monkeypatch)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        response = json.loads(_scheduler_success(args).stdout)
        response["identity"] = {**response["identity"], "repository": "example/other"}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(response))

    monkeypatch.setattr(app_init.subprocess, "run", fake_run)
    assert not app_init.enroll_foundation_scheduler(root, meta)
    assert len(calls) == 1


@pytest.mark.parametrize("scoped", [False, True])
def test_agent_lifecycle_enrollment_persists_retry_ids_and_checks_identity(tmp_path, monkeypatch, scoped):
    import application_resources
    from deploy.agent_service import client

    main = tmp_path / "example--demo"
    preview = tmp_path / "example--demo-preview"
    main.mkdir()
    preview.mkdir()
    (preview / ".git").mkdir()
    (preview / ".env").write_text("APP_PUBLIC_ORIGIN=https://pre-demo.example.test\n", encoding="utf-8")
    (preview / ".env").chmod(0o600)
    label = "com.appinit." + hashlib.sha256(b"example/demo").hexdigest()[:12]
    main_meta = {"repository": "example/demo", "label": label, "domain": "demo.example.test", "port": 18321}
    preview_meta = {**main_meta, "label": label + ".preview", "domain": "pre-demo.example.test",
                    "port": 19321, "environment": "preview"}
    application_resources.create_manifest(main, main_meta, provider="gitea", preview_meta=preview_meta)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    service_socket = tmp_path / "agent-service.sock"
    service_socket.touch()
    monkeypatch.setattr(app_init, "_agent_service_socket_path", lambda: service_socket)
    hostops = {}
    if scoped:
        delegation = tmp_path / "preview-delegation"
        delegation.write_text("d" * 43)
        delegation.chmod(0o600)
        registered_ids = {key: str(app_init.uuid.uuid4()) for key in ("register", "credential", "source")}
        hostops = {"hostops": {"generation": 4, "registration_ids": registered_ids, "delegation_file": delegation}}
        monkeypatch.setattr(app_init, "run_sudo", lambda *args, **kwargs: pytest.fail("unexpected sudo"))
    else:
        monkeypatch.setattr(app_init, "run_sudo", lambda args, **kwargs: subprocess.CompletedProcess(
            args, 0, stdout="controller-token\n" if args[-1].endswith("controller-token") else "", stderr=""))
    calls = []

    def fake_request(_socket, endpoint, *, token, data=None, **kwargs):
        calls.append((endpoint, token, data))
        identity = data["identity"] if data and "identity" in data else app_init._lifecycle_identity(
            "example/demo", "preview", provider="gitea", forge_instance="http://127.0.0.1:3000/api/v1")
        envelope = {"schema": 1, "identity": identity, "registration_generation": 4,
                    "registration_request_id": data.get("registration_request_id", "request"), "state": "active"}
        if endpoint == "/v1/hostops/application-lifecycle":
            assert scoped and token == "d" * 43
            operation = data["operation"]
            response = {"schema": 2, "accepted": True, "request_id": data["request_id"],
                        "correlation_id": data["correlation_id"]}
            assert data["target"]["generation"] == 4
            if operation == "agent.register":
                assert data["request_id"] == registered_ids["register"]
                response["registration"] = {**envelope, "registration_request_id": data["request_id"]}
            elif operation == "agent.credential":
                assert data["request_id"] == registered_ids["credential"]
                assert len(data["application_token"]) == 43
                response["registration"] = {**envelope, "credential_request_id": data["request_id"]}
            else:
                assert operation == "service.restart" and data["resource_id"] == "web"
                response["observation"] = {"label": preview_meta["label"] + ".web", "state": "loaded"}
            return response
        if endpoint.endswith("/register"):
            return envelope
        if endpoint.endswith("/credential"):
            assert data["token"] and data["credential_request_id"]
            return {"identity": identity, "registration_generation": 4,
                    "credential_request_id": data["credential_request_id"], "code": "ok"}
        if endpoint == "/v1/enroll":
            assert token and data == {"repository": "example/demo", "environment": "preview"}
            return envelope
        raise AssertionError(endpoint)

    monkeypatch.setattr(client, "request", fake_request)
    for _ in range(2):
        assert app_init.enroll_agent_service(preview, preview_meta, **hostops) == "registered"
    journal = application_resources.load_manifest(main)["lifecycle"]["agent/preview"]
    if scoped:
        assert journal["registration_request_id"] == registered_ids["register"]
        assert journal["operation_ids"]["credential"] == registered_ids["credential"]
        actual = [data for _, _, data in calls if data.get("operation") == "agent.credential"]
        assert len(actual) == 2 and actual[0]["application_token"] == actual[1]["application_token"]
    else:
        registrations = [data["registration_request_id"] for route, _, data in calls if route.endswith("/register")]
        credentials = [data["credential_request_id"] for route, _, data in calls if route.endswith("/credential")]
        assert registrations == [journal["registration_request_id"]] * 2
        assert credentials == [journal["operation_ids"]["credential"]] * 2


def test_agent_registration_lost_reply_is_journaled_for_uninstall_recovery(tmp_path, monkeypatch):
    import application_resources
    from deploy.agent_service import client

    main = tmp_path / "example--demo"
    preview = tmp_path / "example--demo-preview"
    main.mkdir()
    preview.mkdir()
    (preview / ".git").mkdir()
    (preview / ".env").write_text("APP_PUBLIC_ORIGIN=https://pre-demo.example.test\n", encoding="utf-8")
    (preview / ".env").chmod(0o600)
    label = "com.appinit." + hashlib.sha256(b"example/demo").hexdigest()[:12]
    main_meta = {"repository": "example/demo", "label": label, "domain": "demo.example.test", "port": 18321}
    preview_meta = {**main_meta, "label": label + ".preview", "domain": "pre-demo.example.test",
                    "port": 19321, "environment": "preview"}
    application_resources.create_manifest(main, main_meta, provider="gitea", preview_meta=preview_meta)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    service_socket = tmp_path / "agent-service.sock"
    service_socket.touch()
    monkeypatch.setattr(app_init, "_agent_service_socket_path", lambda: service_socket)
    monkeypatch.setattr(app_init, "run_sudo", lambda args, **kwargs: subprocess.CompletedProcess(
        args, 0, stdout="controller-token\n", stderr=""))
    calls = []

    def lost_reply(_socket, endpoint, *, token, data=None, **kwargs):
        calls.append(endpoint)
        assert endpoint == "/v1/application/lifecycle/register"
        raise client.RequestError(503, "reply lost after service commit")

    monkeypatch.setattr(client, "request", lost_reply)
    assert app_init.enroll_agent_service(preview, preview_meta) == "not_configured"
    entry = application_resources.load_manifest(main)["lifecycle"]["agent/preview"]
    assert entry["state"] == "registering"
    assert entry["registration_generation"] is None
    assert entry["registration_request_id"]
    assert calls == ["/v1/application/lifecycle/register"]


@pytest.mark.parametrize(("remote_credential", "local_credential", "allowed"), [
    ("revoked", True, True),
    ("not_issued", False, True),
    ("not_issued", True, False),
])
def test_agent_uninstall_requires_revocation_or_proven_absence(
        tmp_path, monkeypatch, remote_credential, local_credential, allowed):
    import application_resources
    from deploy.agent_service import client

    root = tmp_path / "owner--sample"
    root.mkdir()
    preview_root = root.with_name(root.name + "-preview")
    preview_root.mkdir()
    (preview_root / ".git").mkdir()
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview", "root": str(preview_root)}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "preview", provider="gitea",
                                           forge_instance="http://127.0.0.1:3000/api/v1")
    application_resources.lifecycle_registration(root, "agent/preview", identity)
    application_resources.record_lifecycle(root, "agent/preview", state="drained", registration_generation=1)
    if local_credential:
        credential = preview_root / ".git" / "agent-service-token"
        credential.write_text("sensitive-test-token\n", encoding="ascii")
        credential.chmod(0o600)
        row = next(item for item in manifest["resources"] if item["kind"] == "credential"
                   and item["identity"].get("purpose") == "agent-service")
        application_resources.record(root, resource=row["identity"], kind="credential",
                                     resource_state="present")
    response = {"schema": 1, "identity": identity, "registration_generation": 1,
                "state": "removed", "authorization": {"application_credential": remote_credential}}
    monkeypatch.setattr(client, "request", lambda *_args, **_kwargs: response)
    current = application_resources.load_manifest(root)
    if allowed:
        assert app_init._agent_lifecycle_request(current, "unregister", "controller-token") == response
        assert application_resources.load_manifest(root)["lifecycle"]["agent/preview"]["state"] == "removed"
    else:
        with pytest.raises(RuntimeError, match="撤销未确认"):
            app_init._agent_lifecycle_request(current, "unregister", "controller-token")


def _generated_fixture(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "frontend/src").mkdir(parents=True)
    (tmp_path / "app/main.py").write_text("from . import auth\n")
    (tmp_path / "app/auth.py").write_text("VALUE = 1\n")
    (tmp_path / "scripts/check.py").write_text("VALUE = 1\n")
    (tmp_path / "tests/test_demo.py").write_text("def test_ok(): assert True\n")
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    (tmp_path / "frontend/src/main.tsx").write_text("export {}")
    (tmp_path / "frontend/package.json").write_text("{}")
    (tmp_path / "app/project_info.json").write_text("{}")
    (tmp_path / "app/release_notes.json").write_text("[]")
    return tmp_path


def test_generated_application_pre_push_validation_detects_missing_module(tmp_path):
    root = _generated_fixture(tmp_path)
    app_init.validate_generated_application(root)
    (root / "app/auth.py").unlink()
    with pytest.raises(RuntimeError, match="auth"):
        app_init.validate_generated_application(root)


def test_generated_application_pre_push_validation_detects_invalid_python(tmp_path):
    root = _generated_fixture(tmp_path)
    (root / "tests/test_demo.py").write_text("def invalid(:\n")
    with pytest.raises(RuntimeError, match="Python 语法错误"):
        app_init.validate_generated_application(root)


def test_bootstrap_keeps_ssh_as_default():
    script = (SOURCE / "deploy/app-init/bootstrap.sh").read_text()
    assert 'bash "$work/deploy/app-init/app-init" --install-deps' in script
    assert '--install-deps --github-https' not in script


def test_seed_rejects_missing_generated_dependency_before_remote_push(tmp_path, monkeypatch):
    """A newly created GitHub repo must remain empty on template integrity failure."""
    source_version = {"schema": 1, "repository": "layho/web-app-init-base-env",
                      "sha": "a" * 40, "version": "0.1.29"}
    monkeypatch.setattr(app_init, "foundation_provenance", lambda source: source_version)
    remote = tmp_path / "empty.git"
    subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
    actual_copy = app_init.copy_foundation

    def damaged_copy(source, target, *args):
        actual_copy(source, target, *args)
        (target / "app" / "auth.py").unlink()

    monkeypatch.setattr(app_init, "copy_foundation", damaged_copy)
    with pytest.raises(RuntimeError, match="缺少本地模块"):
        app_init.seed(SOURCE, str(remote), tmp_path / "generated",
                      "example/failing-app", "failing-app", "failing.example.com",
                      18124, "com.appinit.failing")
    result = subprocess.run(["git", "--git-dir", str(remote), "show-ref"],
                            capture_output=True, text=True)
    assert result.returncode == 1, "Template integrity failure must never push an initial commit"


@pytest.mark.parametrize("statement", [
    "from app.control_events.trusted_read import query_applied",
    "import app.control_events.trusted_read",
])
def test_generated_application_validates_absolute_control_dependency(tmp_path, statement):
    root = _generated_fixture(tmp_path)
    (root / "app/main.py").write_text(statement + "\n")
    with pytest.raises(RuntimeError, match="app.control_events.trusted_read"):
        app_init.validate_generated_application(root)
    package = root / "app/control_events"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "trusted_read.py").write_text("def query_applied(): pass\n")
    app_init.validate_generated_application(root)


def test_generated_application_validates_test_journal_dependency(tmp_path):
    root = _generated_fixture(tmp_path)
    (root / "tests/test_demo.py").write_text(
        "def test_journal():\n    from deploy.macci.preview_journal import PreviewJournal\n")
    with pytest.raises(RuntimeError, match="deploy.macci.preview_journal"):
        app_init.validate_generated_application(root)
    path = root / "deploy/macci/preview_journal.py"
    path.parent.mkdir(parents=True)
    path.write_text("class PreviewJournal: pass\n")
    app_init.validate_generated_application(root)


def test_preview_domain_projects_and_rejects_prefixed_domain():
    assert app_init.preview_domain("panel.layho.com") == "pre-panel.layho.com"
    with pytest.raises(RuntimeError, match="不能以 pre- 开头"):
        app_init.preview_domain("pre-panel.layho.com")


def test_plan_initialization_projects_dual_environments(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "probe_port", lambda port: "free")
    plan = app_init.plan_initialization(tmp_path, "Example/Demo-App", "Demo App", "demo.example.com")
    assert plan["repository"] == "example/demo-app"
    assert plan["title"] == "Demo App"
    assert plan["domain"] == "demo.example.com"
    assert plan["preview_domain"] == "pre-demo.example.com"
    assert plan["forge_provider"] in {"github", "gitea"}
    assert plan["install_directory"] == str(tmp_path / "Projects" / "app-init" / "example--demo-app")
    assert plan["reuse_existing"] is False
    main_env = plan["environments"]["main"]
    preview_env = plan["environments"]["preview"]
    assert main_env["domain"] == "demo.example.com"
    assert preview_env["domain"] == "pre-demo.example.com"
    assert preview_env["port"] == main_env["port"] + 1000
    assert "planned_only" not in preview_env
    assert main_env["database"] != preview_env["database"]
    assert not plan["conflicts"]


def test_plan_initialization_reports_directory_owner_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(app_init, "probe_port", lambda port: "free")
    existing = tmp_path / "Projects" / "app-init" / "example--demo-app"
    existing.mkdir(parents=True)
    (existing / ".app-init.json").write_text(json.dumps({"repository": "other/app", "domain": "demo.example.com"}))
    plan = app_init.plan_initialization(tmp_path, "example/demo-app", None, "demo.example.com")
    assert plan["reuse_existing"] is True
    assert any(item["kind"] == "directory" and item["blocking"] for item in plan["conflicts"])


def test_plan_initialization_reports_in_use_port_as_blocking(tmp_path, monkeypatch):
    seen = {}

    def probe_port(port):
        seen[port] = True
        return "in-use"

    monkeypatch.setattr(app_init, "probe_port", probe_port)
    plan = app_init.plan_initialization(tmp_path, "example/demo-app", None, "demo.example.com")
    assert any(item["kind"] == "port" and item["blocking"] for item in plan["conflicts"])
    assert seen and all(port >= 18000 for port in seen)


def test_plan_command_exits_nonzero_only_on_blocking_conflicts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(app_init, "probe_port", lambda port: "free")
    monkeypatch.setattr(app_init.Path, "home", lambda: tmp_path)
    args = type("Args", (), {"repo": "example/demo-app", "domain": "demo.example.com", "title": None})()
    assert app_init.plan_command(args) == 0
    out = capsys.readouterr().out
    assert "demo.example.com" in out and json.loads(out)

    monkeypatch.setattr(app_init, "probe_port", lambda port: "in-use")
    assert app_init.plan_command(args) == 1


def test_gitea_push_check_uses_the_rest_permissions(monkeypatch):
    import json
    import urllib.request as urllib_request
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_TOKEN", "x" * 40)
    class Reply:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, *args): return json.dumps({"permissions": {"push": True}}).encode()
    class Opener:
        def open(self, req, timeout=None):
            assert req.full_url == "http://127.0.0.1:3000/api/v1/repos/a/b"
            assert req.headers["Authorization"] == "token " + "x" * 40
            return Reply()
    monkeypatch.setattr(urllib_request, "build_opener", lambda *a: Opener())
    app_init.require_github_push("a/b", install=False)  # must not need gh/brew


def test_gitea_forge_remote_and_issue_url(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert app_init.forge_remote("owner/app") == "http://127.0.0.1:3000/owner/app.git"
    assert app_init.forge_issue_url("owner/app", 7) == "http://127.0.0.1:3000/owner/app/issues/7"


def test_gitea_repository_is_created_when_missing(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    calls = []
    def fake(method, path, token, data=None, *, allow_missing=False):
        calls.append((method, path, data))
        if method == "GET" and path == "/repos/owner/new-app":
            return None
        if path == "/user":
            return {"login": "owner"}
        return {}
    monkeypatch.setattr(app_init, "forge_api", fake)
    app_init.ensure_forge_repository("owner/new-app", "token")
    assert calls[0] == ("GET", "/repos/owner/new-app", None)
    assert calls[1] == ("GET", "/user", None)
    assert calls[2][0] == "POST" and calls[2][1] == "/user/repos"
    assert calls[2][2]["name"] == "new-app" and calls[2][2]["default_branch"] == "main"


def test_gitea_git_uses_one_shot_credential_helper(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_TOKEN", "secret-token")
    captured = {}
    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        return ""
    monkeypatch.setattr(app_init.subprocess, "check_output", fake_run)
    app_init.git("/tmp/repo", "ls-remote", "origin")
    command = captured["command"]
    assert any("credential.helper=!f()" in item for item in command)
    assert all("secret-token" not in item for item in command)
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_gitea_token_is_reused_from_private_host_config(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_FORGE_TOKEN", raising=False)
    monkeypatch.delenv("APP_GITHUB_FEEDBACK_TOKEN", raising=False)
    monkeypatch.delenv("APP_INIT_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    token = "a" * 40
    folder = tmp_path / ".config" / "v080-gitea"
    folder.mkdir(parents=True)
    path = folder / "token"
    path.write_text(token + "\n")
    path.chmod(0o600)
    assert app_init.configured_gitea_token() == token
    path.chmod(0o644)
    assert app_init.configured_gitea_token() == ""


def test_gitea_token_env_wins_over_host_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APP_FORGE_TOKEN", "b" * 40)
    assert app_init.configured_gitea_token() == "b" * 40


def test_gitea_repository_owner_typo_is_reported_clearly(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    def fake(method, path, token, data=None, *, allow_missing=False):
        if method == "GET" and path.startswith("/repos/"):
            return None
        if path == "/user":
            return {"login": "layho", "is_admin": True}
        if path == "/users/layh":
            return None
        raise AssertionError((method, path))
    monkeypatch.setattr(app_init, "forge_api", fake)
    with pytest.raises(RuntimeError, match="layh 不存在.*layho/xz"):
        app_init.ensure_forge_repository("layh/xz", "token")


def test_agent_project_slug_is_repository_scoped():
    assert app_init._agent_project("layho/xz-ti-hunter") == "xz-ti-hunter"
    assert app_init._agent_project("layho/Xiong Zhan.App") == "xiong-zhan-app"
    assert app_init._agent_project("layho/!!!") == "app"


def test_agent_env_values_are_appended_without_overwriting(tmp_path):
    env = tmp_path / ".env"
    env.write_text("APP_PUBLIC_ORIGIN=https://example.test\n")
    env.chmod(0o600)
    app_init._ensure_env_values(env, {
        "BASE_AGENT_SOCKET": "/private/var/db/base-agent/socket/service.sock",
        "APP_PUBLIC_ORIGIN": "https://ignored.test",
    })
    text = env.read_text()
    assert text.count("APP_PUBLIC_ORIGIN=") == 1
    assert "BASE_AGENT_SOCKET=/private/var/db/base-agent/socket/service.sock" in text
    assert env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("provider", ["gitea", "github"])
def test_feedback_receipt_checks_actual_issue_identity(tmp_path, monkeypatch, provider):
    monkeypatch.setenv("APP_FORGE_PROVIDER", provider)
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/init-feedback-id").write_text("1")
    monkeypatch.setattr(app_init, "public_request", lambda *a, **kw:
                        ([{"id": 1, "status": "synced", "github_issue_number": 239}], {}))
    issue = {"number": 239, "body": "Source: pre-app.test admin feedback\nInternal feedback ID: 1\nCategory: acceptance"}
    paths = []
    def get(method, path, token):
        paths.append(path)
        return issue if provider == "gitea" else (issue, {})
    monkeypatch.setattr(app_init, "forge_api", get)
    monkeypatch.setattr(app_init, "request", get)
    args = (tmp_path, "https://pre-app.test", {}, "owner/app", "test")
    assert app_init.verify_feedback(*args).endswith("/owner/app/issues/239")
    assert paths[0].endswith("/repos/owner/app/issues/239")
    for change in [{"number": 1}, {"pull_request": {"id": 1}}, {"body": issue["body"].replace("pre-app.test", "base.layho.com")}]:
        with monkeypatch.context() as patch:
            for key, value in change.items():
                patch.setitem(issue, key, value)
            with pytest.raises(RuntimeError, match="目标仓库"):
                app_init.verify_feedback(*args)


def test_uninstall_dry_run_distinguishes_inaccessible_from_absent(monkeypatch, tmp_path):
    path = tmp_path / "workspace"
    resource = {"kind": "path", "identity": {"path": str(path)}}
    assert app_init._observe_resource(resource, {}) == "not-found"
    def denied(*args):
        raise PermissionError("owner access required")
    monkeypatch.setattr(Path, "lstat", denied)
    assert app_init._observe_resource(resource, {}) == "inspection-requires-owner"


def test_interactive_privileged_read_honors_capture_and_timeout(monkeypatch):
    monkeypatch.setenv("APP_INIT_SUDO_PASSWORD", "ignored-test-value")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    app_init.run_sudo(["cat", "/fixture"], capture=True, timeout=15)
    assert calls == [(["sudo", "cat", "/fixture"],
                      {"text": True, "check": False, "capture_output": True, "timeout": 15})]


@pytest.mark.parametrize("changed_field", ["account_id", "zone_id", "tunnel_id"])
def test_cloudflare_requires_full_application_identity(changed_field):
    stored = {"account_id": "account", "zone_id": "zone", "tunnel_id": "tunnel"}
    config = {**stored, changed_field: "different"}
    for kind, resource_fields in (("cloudflare_dns", ("zone_id", "tunnel_id")),
                                  ("cloudflare_ingress", ("account_id", "tunnel_id"))):
        row = {"kind": kind, "identity": {key: stored[key] for key in resource_fields}}
        app_init._validate_cloudflare_uninstall_identity(row, stored, stored)
        with pytest.raises(RuntimeError, match=changed_field):
            app_init._validate_cloudflare_uninstall_identity(row, config, stored)


@pytest.mark.parametrize("scoped", [False, True])
def test_cloudflare_uninstall_preflights_all_legacy_rows_and_resumes(tmp_path, monkeypatch, scoped):
    monkeypatch.syspath_prepend(str(app_init.APP_INIT_DIR))
    import application_resources as resources

    repository = "owner/sample"
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    root = tmp_path / "owner--sample"
    root.mkdir()
    env = {"repository": repository, "domain": "sample.example.com", "port": 18123, "label": label}
    preview = {**env, "domain": "pre-sample.example.com", "port": 19123,
               "label": label + ".preview", "environment": "preview"}
    config = {"account_id": "account", "zone_id": "zone", "tunnel_id": "tunnel"}
    cf_path = tmp_path / ".config/app-init/cloudflare.json"
    cf_path.parent.mkdir(parents=True)
    cf_path.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_init, "application_directory", lambda *_: root)
    monkeypatch.setattr(app_init, "load_cloudflare_config", lambda _: config)
    monkeypatch.setattr(app_init, "configured_gitea_token", lambda: "")
    monkeypatch.setattr(app_init, "_decorate_uninstall_plan", lambda _: None)
    monkeypatch.setattr(app_init, "_preflight_lifecycle_uninstall", lambda _: None)
    monkeypatch.setattr(app_init, "_uninstall_agent", lambda *_: "removed")
    monkeypatch.setattr(app_init, "_unregister_scheduler", lambda *_: "removed")
    monkeypatch.setattr(app_init, "_uninstall_forge_label", lambda *_, **kw: "removed")

    mutations = []
    monkeypatch.setattr(app_init, "_uninstall_lifecycle_gate", lambda *_, **kw: mutations.append("fence"))
    if scoped:
        monkeypatch.setattr(app_init, "_uninstall_launchd", lambda *args, **kw: pytest.fail("unexpected sudo path"))
        monkeypatch.setattr(app_init, "_uninstall_hostops_job", lambda *_, apply=True:
                            (mutations.append("stop") if apply else None) or "removed")
    else:
        monkeypatch.setattr(app_init, "_uninstall_launchd", lambda *_, apply=True:
                            (mutations.append("stop") if apply else None) or "removed")
    monkeypatch.setattr(app_init, "_release_app_port", lambda *_, apply=True:
                        (mutations.append("port") if apply else None) or "removed")

    # Register resources with the legacy schema, then upgrade the checkout metadata.
    old = {**env, "foundation": {"version": "0.8.9"}}
    resources.create_manifest(root, old, provider="gitea", preview_meta=preview, cloudflare=config)
    (root / ".app-init.json").write_text(json.dumps({**env, "foundation": {"version": "0.8.10"}}))
    ingress = [{"hostname": env["domain"], "service": "http://127.0.0.1:18123"},
               {"hostname": preview["domain"], "service": "http://127.0.0.1:9999"},
               {"hostname": "another.example.com", "service": "http://127.0.0.1:10101"},
               {"service": "http_status:404"}]
    dns = {e["domain"]: {"id": e["domain"], "type": "CNAME", "proxied": True,
                         "content": "tunnel.cfargotunnel.com"} for e in (env, preview)}
    fail_ingress_write = True

    def cloudflare(_config, method, path, data=None):
        nonlocal fail_ingress_write
        if method == "GET":
            if "/dns_records?" in path:
                record = dns.get(path.split("name=", 1)[1])
                return [record] if record else []
            return {"config": {"ingress": ingress}}
        if method == "DELETE":
            mutations.append(path.split("/")[-1])
            del dns[path.split("/")[-1]]
        elif method == "PUT":
            if fail_ingress_write:
                fail_ingress_write = False
                raise RuntimeError("temporary Cloudflare failure")
            ingress[:] = data["config"]["ingress"]

    monkeypatch.setattr(app_init, "cloudflare", cloudflare)

    def uninstall():
        profile = None
        if scoped:
            profile = tmp_path / "hostops.json"
            profile.write_text(json.dumps({"schema": 1, "repository": repository, "environments": {
                environment: {"generation": 1, "delegation_file": str(tmp_path / environment)}
                for environment in ("main", "preview")}}))
            profile.chmod(0o600)
        plan = app_init.uninstall_application(repository, hostops_profile=profile)
        assert ("privileged_transport" in plan) == scoped
        return app_init.uninstall_application(repository, apply=True, confirmation=repository,
                                              expected_plan_sha256=plan["plan_sha256"], hostops_profile=profile)

    journal = resources.manifest_path(root).read_bytes()
    with pytest.raises(RuntimeError, match="Tunnel 回源已改变"):
        uninstall()
    assert not mutations
    assert resources.manifest_path(root).read_bytes() == journal

    ingress[1]["service"] = "http://127.0.0.1:19123"
    with pytest.raises(RuntimeError, match="temporary Cloudflare failure"):
        uninstall()
    assert resources.load_manifest(root)["state"] == "uninstall_failed"
    stop_count = mutations.count("stop")
    assert stop_count > 0

    assert uninstall()["state"] == "uninstalled"
    assert uninstall()["state"] == "uninstalled"
    assert mutations.count("stop") == stop_count
    assert mutations.count(env["domain"]) == mutations.count(preview["domain"]) == 1
    assert ingress == [{"hostname": "another.example.com", "service": "http://127.0.0.1:10101"},
                       {"service": "http_status:404"}]


@pytest.mark.parametrize("legacy_owner", [False, True])
def test_preview_reinstall_journals_application_port_owner(tmp_path, monkeypatch, legacy_owner):
    monkeypatch.syspath_prepend(str(app_init.APP_INIT_DIR))
    import application_resources as resources
    import port_reservation

    repository = "owner/sample"
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    root = tmp_path / "owner--sample"
    root.mkdir()
    preview_root = root.with_name(root.name + "-preview")
    preview_root.mkdir()
    meta = {"repository": repository, "domain": "sample.example.com", "port": 18123, "label": label}
    preview = app_init.preview_metadata(meta)
    resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    resources.record(root, state="uninstalled")
    resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(port_reservation, "occupied", lambda _: False)
    host = app_init.app_init_resource_root(tmp_path)
    if legacy_owner:
        port_reservation.reserve(host, preview["port"], preview["label"], "preview")

    def git(_root, *args):
        return "preview" if args[0] == "branch" else ""

    monkeypatch.setattr(app_init, "git", git)
    def before_database():
        raise RuntimeError("database checkpoint")
    monkeypatch.setattr(app_init, "pg_bin", before_database)
    with pytest.raises(RuntimeError, match="database checkpoint"):
        app_init.deploy(preview_root, preview, "", "", "", {}, track="preview")
    [row] = [row for row in resources.load_manifest(root)["resources"]
             if row["kind"] == "port" and row["identity"]["environment"] == "preview"]
    assert row["identity"]["label"] == label
    assert row["state"] == "present"
    entry = port_reservation.reservation(host, preview["port"])
    assert entry["app"] == (preview["label"] if legacy_owner else label)
    assert not port_reservation.reservation_matches(entry, label, "main")
    assert not port_reservation.reservation_matches(entry, "com.appinit.000000000000", "preview")
    app_init._release_app_port(row, apply=False)
    assert port_reservation.reservation(host, preview["port"]) == entry
    assert app_init._release_app_port(row) == "removed"
    assert port_reservation.reservation(host, preview["port"]) is None


def test_hostops_status_only_passes_fixed_operation_and_separate_delegation(tmp_path, monkeypatch):
    from deploy.agent_service import client

    path = tmp_path / "delegation"
    path.write_text("d" * 43)
    path.chmod(0o600)
    calls = []
    def request(socket, route, *, token, data):
        calls.append((route, token, data))
        return {"schema": 2, "accepted": True, "observation": {"state": "loaded"},
                "request_id": data["request_id"], "correlation_id": data["correlation_id"]}
    monkeypatch.setattr(client, "request", request)
    assert app_init.hostops_service_status("web", path)["accepted"] is True
    [call] = calls
    assert call[0] == "/v1/hostops/application-lifecycle"
    assert call[1] == "d" * 43
    assert set(call[2]) == {"operation", "resource_id", "request_id", "correlation_id"}
    assert call[2]["operation"] == "service.status"
    path.chmod(0o644)
    assert app_init.hostops_service_status("web", path)["code"] == "HOSTOPS_DELEGATION_UNSAFE"
    assert len(calls) == 1


def test_hostops_write_receipt_cannot_turn_a_lost_or_mismatched_response_into_success(tmp_path, monkeypatch):
    from deploy.agent_service import client

    path = tmp_path / "delegation"
    path.write_text("d" * 43)
    path.chmod(0o600)
    target = {"repository": "owner/sample", "environment": "main", "generation": 2}
    operation_id, correlation_id = (str(app_init.uuid.uuid4()) for _ in range(2))
    observed = []

    def request(socket, route, *, token, data):
        observed.append(data)
        if len(observed) == 1:
            raise client.ServiceUnavailable("connection interrupted after request")
        return {"schema": 2, "accepted": True, "request_id": str(app_init.uuid.uuid4()),
                "correlation_id": correlation_id}

    monkeypatch.setattr(client, "request", request)
    assert app_init.hostops_application_request(
        "service.install", "web", path, operation_id, correlation_id)["code"] == "HOSTOPS_TARGET_REQUIRED"
    for _ in range(2):
        assert app_init.hostops_application_request(
            "service.install", "web", path, operation_id, correlation_id, target=target
        ) == {"accepted": False, "code": "HOSTOPS_UNKNOWN_OUTCOME"}
    assert observed == [{"operation": "service.install", "resource_id": "web", "target": target,
                         "request_id": operation_id, "correlation_id": correlation_id}] * 2


def test_hostops_environment_plan_checks_every_service_and_keeps_conflicts(tmp_path, monkeypatch):
    from deploy.agent_service import client

    delegation = tmp_path / "delegation"
    delegation.write_text("d" * 43)
    delegation.chmod(0o600)
    calls = []

    def request(socket, route, *, token, data):
        calls.append(data["resource_id"])
        assert data["operation"] == "service.plan"
        assert data["target"] == {"repository": "owner/sample", "environment": "preview", "generation": 2}
        accepted = data["resource_id"] != "db"
        return {"schema": 2, "accepted": accepted, "code": "OK" if accepted else "RESOURCE_MISMATCH",
                "request_id": data["request_id"], "correlation_id": data["correlation_id"]}

    monkeypatch.setattr(client, "request", request)
    plan = app_init.hostops_service_plan("owner/sample", "preview", 2, delegation)
    assert calls == ["db", "web", "updater", "feedback"]
    assert not plan["accepted"]
    assert plan["services"]["db"]["code"] == "RESOURCE_MISMATCH"


@pytest.mark.parametrize(("action", "operation"), [("restart", "service.restart"), ("receipt", "request.status")])
def test_hostops_service_cli_uses_the_same_scoped_handle_for_action_and_receipt(
        tmp_path, monkeypatch, capsys, action, operation):
    from deploy.agent_service import client

    delegation = tmp_path / "delegation"
    delegation.write_text("d" * 43)
    delegation.chmod(0o600)
    operation_id = str(app_init.uuid.uuid4())
    monkeypatch.setattr(app_init.sys, "argv", [
        "app-init", "--hostops-service-action", action, "--hostops-environment", "preview",
        "--hostops-resource", "web", "--repo", "owner/sample", "--hostops-generation", "2",
        "--hostops-delegation-file", str(delegation), "--hostops-operation-id", operation_id,
    ])
    monkeypatch.setattr(app_init, "run_sudo", lambda *args, **kwargs: pytest.fail("unexpected sudo"))

    def request(socket, route, *, token, data):
        assert route == "/v1/hostops/application-lifecycle"
        assert token == "d" * 43
        assert data == {"operation": operation, "resource_id": "web", "request_id": operation_id,
                        "correlation_id": operation_id,
                        "target": {"repository": "owner/sample", "environment": "preview", "generation": 2}}
        return {"schema": 2, "accepted": True, "request_id": operation_id, "correlation_id": operation_id}

    monkeypatch.setattr(client, "request", request)
    assert app_init.main() == 0
    assert json.loads(capsys.readouterr().out)["request_id"] == operation_id


def test_scoped_agent_status_matches_a_registration_with_a_lost_reply(tmp_path, monkeypatch):
    import application_resources
    from deploy.agent_service import client

    root = tmp_path / "owner--sample"
    root.mkdir()
    monkeypatch.setattr(app_init, "application_directory", lambda *args: root)
    label = "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12]
    meta = {"repository": "owner/sample", "label": label, "domain": "sample.example.test", "port": 18321}
    preview = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
               "environment": "preview"}
    application_resources.create_manifest(root, meta, provider="gitea", preview_meta=preview)
    identity = app_init._lifecycle_identity("owner/sample", "preview", provider="gitea",
                                            forge_instance="http://127.0.0.1:3000/api/v1")
    entry = application_resources.lifecycle_registration(root, "agent/preview", identity)
    application_resources.record_lifecycle(root, "agent/preview", state="registering")
    request_id = entry["registration_request_id"]
    delegation = tmp_path / "delegation"
    delegation.write_text("d" * 43)
    delegation.chmod(0o600)

    def request(socket, route, *, token, data):
        assert data["operation"] == "agent.status" and data["request_id"] == request_id
        assert data["target"]["generation"] == 2
        return {"schema": 2, "accepted": True, "request_id": request_id, "correlation_id": data["correlation_id"],
                "registration": {"schema": 1, "identity": identity, "registration_generation": 2,
                                 "registration_request_id": request_id, "state": "active", "code": "ok"}}

    monkeypatch.setattr(client, "request", request)
    status = app_init.hostops_agent_status("owner/sample", 2, delegation)
    assert status["registration"]["state"] == "active"
    assert application_resources.load_manifest(root)["lifecycle"]["agent/preview"]["registration_generation"] is None


def test_hostops_install_checks_the_original_receipt_after_transport_failure(tmp_path, monkeypatch):
    scope = {"generation": 2, "delegation_file": tmp_path / "preview"}
    meta = {"repository": "owner/sample", "label": "com.appinit.0123456789ab.preview"}
    calls = []

    def request(operation, resource, credential, request_id, correlation_id, *, target):
        assert resource == "web" and credential == scope["delegation_file"]
        assert target == {"repository": "owner/sample", "environment": "preview", "generation": 2}
        assert request_id == correlation_id
        calls.append((operation, request_id))
        if operation == "service.install":
            return {"accepted": False, "code": "HOSTOPS_UNKNOWN_OUTCOME"}
        return {"accepted": True, "receipt": {"accepted": True, "code": "OK", "request_id": request_id,
                                               "observation": {"label": meta["label"] + ".web", "state": "loaded"}}}

    monkeypatch.setattr(app_init, "hostops_application_request", request)
    app_init._install_hostops_service(meta, "preview", scope, "web")
    app_init._install_hostops_service(meta, "preview", scope, "web")
    assert [operation for operation, _ in calls] == ["service.install", "request.status"] * 2
    assert len({request_id for _, request_id in calls}) == 1


def test_prepared_deployment_rejects_an_hostops_port_mismatch_before_installing(tmp_path, monkeypatch):
    meta = {"repository": "owner/sample", "label": "com.appinit.0123456789ab", "port": 18123,
            "domain": "sample.example.test"}
    answers = iter(("main", ""))
    monkeypatch.setattr(app_init, "git", lambda *args, **kwargs: next(answers))
    monkeypatch.setattr(app_init, "hostops_service_plan", lambda *args: {
        "services": {"db": {"accepted": True, "observation": {
            "label": meta["label"] + ".db", "port": 18124, "uid": os.getuid()}}}})
    monkeypatch.setattr(app_init, "install_job", lambda *args, **kwargs: pytest.fail("unexpected sudo path"))
    scope = {"generation": 2, "delegation_file": tmp_path / "main"}
    with pytest.raises(RuntimeError, match="HostOps 未批准"):
        app_init.deploy(tmp_path, meta, "", "", "", {}, hostops=scope)


def test_hostops_deployment_profile_requires_separate_private_files_and_full_scope(tmp_path):
    profile = tmp_path / "profile.json"
    data = {"schema": 1, "repository": "owner/sample", "environments": {
        "main": {"generation": 1, "delegation_file": str(tmp_path / "main")},
        "preview": {"generation": 2, "delegation_file": str(tmp_path / "preview")},
    }}
    profile.write_text(json.dumps(data))
    profile.chmod(0o600)
    assert app_init._read_hostops_deployment_profile(profile, "owner/sample") == {
        "main": {"generation": 1, "delegation_file": tmp_path / "main"},
        "preview": {"generation": 2, "delegation_file": tmp_path / "preview"},
    }
    with pytest.raises(RuntimeError, match="与目标仓库不匹配"):
        app_init._read_hostops_deployment_profile(profile, "owner/other")
    data["environments"]["preview"]["delegation_file"] = data["environments"]["main"]["delegation_file"]
    profile.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="必须使用独立委托"):
        app_init._read_hostops_deployment_profile(profile, "owner/sample")
    profile.chmod(0o644)
    with pytest.raises(RuntimeError, match="权限或类型不安全"):
        app_init._read_hostops_deployment_profile(profile, "owner/sample")


def test_hostops_cli_does_not_remove_a_job_after_rejected_preflight(tmp_path, monkeypatch, capsys):
    operation_id = str(app_init.uuid.uuid4())
    monkeypatch.setattr(app_init.sys, "argv", [
        "app-init", "--hostops-service-action", "uninstall", "--hostops-environment", "preview",
        "--hostops-resource", "feedback", "--repo", "owner/sample", "--hostops-generation", "2",
        "--hostops-delegation-file", str(tmp_path / "preview"), "--hostops-operation-id", operation_id,
    ])
    calls = []

    def request(operation, resource, credential, *ids, target):
        calls.append(operation)
        return {"accepted": False, "code": "RESOURCE_MISMATCH"}

    monkeypatch.setattr(app_init, "hostops_application_request", request)
    assert app_init.main() == 1
    assert calls == ["service.uninstall.plan"]
    assert json.loads(capsys.readouterr().out)["code"] == "RESOURCE_MISMATCH"


def test_hostops_purge_stops_before_mutation_until_ordinary_uninstall_is_complete(tmp_path, monkeypatch):
    import application_resources
    from maintenance import LIFECYCLE_AGENT_PURGE_ROLES

    repository = "owner/purge-fixture"
    root = tmp_path / "owner--purge-fixture"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    meta = {"repository": repository, "label": label, "port": 18321, "domain": "sample.example.test"}
    pre = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
           "environment": "preview"}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=pre)
    purge_ids = {role: str(app_init.uuid.uuid4()) for role in LIFECYCLE_AGENT_PURGE_ROLES}
    profile = tmp_path / "hostops.json"
    profile.write_text(json.dumps({"schema": 1, "repository": repository, "environments": {
        "main": {"generation": 3, "delegation_file": str(tmp_path / "main")},
        "preview": {"generation": 2, "delegation_file": str(tmp_path / "preview"), "purge_ids": purge_ids},
    }}))
    profile.chmod(0o600)
    monkeypatch.setattr(app_init, "application_directory", lambda *_: root)
    monkeypatch.setattr(app_init, "run_sudo", lambda *args, **kw: pytest.fail("unexpected sudo"))
    monkeypatch.setattr(app_init, "_decorate_uninstall_plan", lambda *_: None)
    monkeypatch.setattr(app_init, "configured_gitea_token", lambda: "")
    calls = []
    def request(operation, resource, delegation, request_id, correlation_id, *, target):
        assert target == {"repository": repository, "environment": "preview", "generation": 2}
        assert request_id == correlation_id == purge_ids[resource]
        calls.append((operation, resource))
        return {"accepted": True, "observation": {"resource": resource,
                "state": "removed" if operation == "resource.cleanup" else "present"}}
    monkeypatch.setattr(app_init, "hostops_application_request", request)
    monkeypatch.setattr(app_init, "_remove_app_path", lambda *args, **kwargs: "removed")
    monkeypatch.setattr(app_init, "_remove_app_credential", lambda *args, **kwargs: "removed")
    options = {"purge_data": True, "confirmation": "DELETE " + repository, "hostops_profile": profile}
    with pytest.raises(RuntimeError, match="需完成普通卸载"):
        app_init.uninstall_application(repository, **options)
    assert not calls
    for row in manifest["resources"]:
        if row["kind"] not in {"path", "credential"} and row["disposition"] == "remove":
            application_resources.record(root, resource=row["identity"], kind=row["kind"], resource_state="removed")
    application_resources.record(root, state="uninstalled")
    plan = app_init.uninstall_application(repository, **options)
    assert not calls and plan["mode"] == "purge"
    result = app_init.uninstall_application(repository, apply=True, expected_plan_sha256=plan["plan_sha256"], **options)
    assert result["state"] == "uninstalled"
    assert {role for op, role in calls if op == "resource.cleanup.plan"} == LIFECYCLE_AGENT_PURGE_ROLES
    assert {role for op, role in calls if op == "resource.cleanup"} == LIFECYCLE_AGENT_PURGE_ROLES
    first_write = next(i for i, (op, _) in enumerate(calls) if op == "resource.cleanup")
    assert all(op == "resource.cleanup.plan" for op, _ in calls[:first_write])


def test_reinstall_resumes_the_preapproved_successor_without_repeating_an_advance(tmp_path, monkeypatch):
    import application_resources

    repository = "owner/successor-fixture"
    root = tmp_path / "owner--successor-fixture"
    root.mkdir()
    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    meta = {"repository": repository, "label": label, "port": 18321, "domain": "sample.example.test"}
    pre = {**meta, "label": label + ".preview", "domain": "pre-sample.example.test", "port": 19321,
           "environment": "preview"}
    manifest = application_resources.create_manifest(root, meta, provider="gitea", preview_meta=pre)
    for row in manifest["resources"]:
        if row["kind"] not in {"path", "credential"} and row["disposition"] == "remove":
            application_resources.record(root, resource=row["identity"], kind=row["kind"], resource_state="removed")
    application_resources.record(root, state="uninstalled")
    previous = {env: {"generation": 2, "delegation_file": tmp_path / (env + "-old"),
                      "advance_id": str(app_init.uuid.uuid4())} for env in ("main", "preview")}
    next_scope = {env: {"generation": 3, "delegation_file": tmp_path / (env + "-new")} for env in previous}
    active = {"main"}
    updates = []
    def request(operation, resource, delegation, request_id, correlation_id, *, target):
        env = target["environment"]
        assert resource == "generation"
        if operation == "generation.plan":
            assert delegation == next_scope[env]["delegation_file"]
            return {"accepted": True, "observation": {"resource": resource, "generation": 3,
                    "state": "active" if env in active else "planned"}}
        assert delegation == previous[env]["delegation_file"]
        assert request_id == previous[env]["advance_id"]
        updates.append(env)
        active.add(env)
        return {"accepted": False, "code": "HOSTOPS_UNKNOWN_OUTCOME"}
    monkeypatch.setattr(app_init, "hostops_application_request", request)
    app_init._activate_hostops_successor(root, repository, previous, next_scope)
    app_init._activate_hostops_successor(root, repository, previous, next_scope)
    assert updates == ["preview"]


def test_hostops_uninstall_continues_after_confirming_bootout_reached_not_loaded(tmp_path, monkeypatch):
    label = "com.appinit.493c94a38aa0.web"
    repo = "layho/issue513-lifecycle-probe"
    resource = {"identity": {"environment": "main", "label": label}}
    manifest = {"repository": repo, "app_identity": {"label": "com.appinit.493c94a38aa0"}}
    scopes = {"main": {"generation": 3, "delegation_file": tmp_path / "main.token"}}
    calls = []

    def operation(op, role, token, request_id, target):
        calls.append((op, role, request_id))
        assert target == {"repository": repo, "environment": "main", "generation": 3}
        if len([x for x in calls if x[0] == "service.uninstall"]) % 2:
            return {"accepted": False, "code": "UNKNOWN_OUTCOME",
                    "observation": {"label": label, "state": "unknown", "exit_code": 0}}
        return {"accepted": True, "code": "OK", "observation": {"label": label, "state": "not_loaded"}}

    def plan(op, role, token, request_id, correlation_id, *, target):
        calls.append((op, role, request_id))
        return {"accepted": True, "observation": {"label": label, "state": "not_loaded"}}

    monkeypatch.setattr(app_init, "_hostops_job_receipt", operation)
    monkeypatch.setattr(app_init, "hostops_application_request", plan)
    for _ in range(2):
        assert app_init._uninstall_hostops_job(resource, manifest, scopes) == "removed"
    assert [c[0] for c in calls[:3]] == ["service.uninstall", "service.uninstall.plan", "service.uninstall"]
    assert calls[0][2] != calls[2][2]
    assert calls[0][2] == calls[3][2] and calls[2][2] == calls[5][2]


def test_hostops_uninstall_never_continues_without_a_matching_stopped_plan(tmp_path, monkeypatch):
    label = "com.appinit.493c94a38aa0.web"
    resource = {"identity": {"environment": "main", "label": label}}
    manifest = {"repository": "layho/issue513-lifecycle-probe", "app_identity": {"label": "com.appinit.493c94a38aa0"}}
    scopes = {"main": {"generation": 3, "delegation_file": tmp_path / "main.token"}}
    calls = []

    def operation(*args):
        calls.append(args)
        return {"accepted": False, "code": "UNKNOWN_OUTCOME",
                "observation": {"label": label, "state": "unknown", "exit_code": 0}}

    monkeypatch.setattr(app_init, "_hostops_job_receipt", operation)
    monkeypatch.setattr(app_init, "hostops_application_request", lambda *a, **kw: {
        "accepted": True, "observation": {"label": "different-job", "state": "not_loaded"}})
    with pytest.raises(RuntimeError, match="UNKNOWN_OUTCOME"):
        app_init._uninstall_hostops_job(resource, manifest, scopes)
    assert len(calls) == 1
