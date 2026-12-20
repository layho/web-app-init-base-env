import importlib.util
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[1] / "deploy/app-init/application_resources.py"
spec = importlib.util.spec_from_file_location("application_resources", MODULE)
resources = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resources)


class ApplicationResourceManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.apps = Path(self.tmp.name) / "app-init"
        self.apps.mkdir()
        self.root = self.apps / "owner--sample"
        self.root.mkdir()
        self.meta = {"repository": "owner/sample",
                     "label": "com.appinit." + hashlib.sha256(b"owner/sample").hexdigest()[:12],
                     "domain": "sample.example.com", "port": 18123}
        self.preview = {**self.meta, "domain": "pre-sample.example.com", "port": 19123,
                        "label": self.meta["label"] + ".preview", "environment": "preview"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_manifest_is_exact_and_plan_lists_preserved_and_deletable_resources(self):
        data = resources.create_manifest(
            self.root, self.meta, provider="gitea", preview_meta=self.preview,
            cloudflare={"account_id": "a", "zone_id": "z", "tunnel_id": "t"})
        self.assertEqual(data["repository"], "owner/sample")
        plan = resources.uninstall_plan(self.root)
        self.assertEqual(plan["mode"], "preserve-data")
        self.assertTrue(any(row["kind"] == "agent_application" for row in plan["unregister"]))
        self.assertTrue(any(row["kind"] == "cloudflare_ingress" for row in plan["delete"]))
        self.assertTrue(any(row["identity"].get("repository") == "owner/sample"
                            for row in plan["preserve"]))
        purge = resources.uninstall_plan(self.root, purge_data=True)
        self.assertTrue(any(row["identity"].get("path", "").endswith("/.env")
                            for row in purge["delete"]))
        self.assertFalse(any(row["kind"] == "remote_repository" for row in purge["delete"]))

    def test_legacy_manifest_includes_previously_untracked_forge_helper(self):
        data = resources.create_manifest(
            self.root, self.meta, provider="gitea", preview_meta=self.preview)
        helper = next(row for row in data["resources"]
                      if row["identity"].get("purpose") == "forge-runtime-helper")
        data["resources"].remove(helper)
        resources._atomic_json(resources.manifest_path(self.root), data)
        self.assertIn(helper, resources.uninstall_plan(self.root)["preserve"])
        self.assertIn(helper, resources.uninstall_plan(self.root, purge_data=True)["delete"])

    def test_resource_transition_is_durable_and_idempotent(self):
        data = resources.create_manifest(self.root, self.meta, provider="gitea")
        identity = next(row["identity"] for row in data["resources"] if row["kind"] == "port")
        resources.record(self.root, state="uninstalling", resource=identity, resource_state="removed")
        resources.record(self.root, state="uninstalling", resource=identity, resource_state="removed")
        loaded = resources.load_manifest(self.root)
        self.assertEqual(loaded["state"], "uninstalling")
        self.assertEqual(next(row["state"] for row in loaded["resources"] if row["identity"] == identity),
                         "removed")
        self.assertEqual(stat.S_IMODE(resources.manifest_path(self.root).stat().st_mode), 0o600)

    def test_public_lifecycle_request_and_operation_ids_survive_resume(self):
        resources.create_manifest(self.root, self.meta, provider="gitea", preview_meta=self.preview)
        identity = _lifecycle_identity("owner/sample", "preview", "gitea", "http://127.0.0.1:3000/api/v1")
        first = resources.lifecycle_registration(self.root, "agent/preview", identity)
        resumed = resources.lifecycle_registration(self.root, "agent/preview", identity)
        self.assertEqual(first["registration_request_id"], resumed["registration_request_id"])
        self.assertEqual(resumed["registration_generation"], None)
        with_generation = resources.record_lifecycle(
            self.root, "agent/preview", state="active", registration_generation=3, operation="quiesce")
        self.assertEqual(with_generation["registration_generation"], 3)
        restarted = resources.lifecycle_registration(self.root, "agent/preview", identity)
        self.assertEqual(restarted["operation_ids"]["quiesce"], with_generation["operation_ids"]["quiesce"])
        self.assertEqual(restarted["registration_generation"], 3)

    def test_lifecycle_operation_set_rotates_only_after_confirmed_restore(self):
        resources.create_manifest(self.root, self.meta, provider="gitea", preview_meta=self.preview)
        identity = _lifecycle_identity("owner/sample", "preview", "gitea", "http://127.0.0.1:3000/api/v1")
        resources.lifecycle_registration(self.root, "agent/preview", identity)
        resources.record_lifecycle(self.root, "agent/preview", state="active", registration_generation=3)

        first = resources.record_lifecycle(self.root, "agent/preview", state="quiescing", operation="quiesce")
        first = resources.record_lifecycle(self.root, "agent/preview", state="drained", operation="drain")
        self.assertNotEqual(first["operation_ids"]["quiesce"], first["operation_ids"]["drain"])
        first = resources.record_lifecycle(self.root, "agent/preview", operation="restore")
        restore_id = first["operation_ids"]["restore"]
        resumed = resources.record_lifecycle(self.root, "agent/preview", state="active")
        self.assertIsNone(resumed["active_operation_set"])
        self.assertEqual(resumed["operation_sets"][-1]["state"], "restored")

        next_cycle = resources.record_lifecycle(self.root, "agent/preview", state="quiescing",
                                                operation="quiesce")
        self.assertNotEqual(next_cycle["operation_ids"]["quiesce"],
                            resumed["operation_sets"][-1]["operation_ids"]["quiesce"])
        self.assertEqual(next_cycle["operation_sets"][-1]["state"], "in_progress")
        self.assertEqual(next_cycle["operation_sets"][-2]["operation_ids"]["restore"], restore_id)
        replay = resources.record_lifecycle(self.root, "agent/preview", state="quiescing",
                                            operation="quiesce")
        self.assertEqual(replay["operation_ids"]["quiesce"], next_cycle["operation_ids"]["quiesce"])

    def test_unregister_failed_is_a_persistable_fenced_state(self):
        resources.create_manifest(self.root, self.meta, provider="gitea", preview_meta=self.preview)
        identity = _lifecycle_identity("owner/sample", "preview", "gitea", "http://127.0.0.1:3000/api/v1")
        resources.lifecycle_registration(self.root, "agent/preview", identity)
        resources.record_lifecycle(self.root, "agent/preview", state="unregister_failed",
                                   registration_generation=3)
        self.assertEqual(resources.load_manifest(self.root)["lifecycle"]["agent/preview"]["state"],
                         "unregister_failed")

    def test_public_lifecycle_identity_change_and_stale_generation_fail_closed(self):
        resources.create_manifest(self.root, self.meta, provider="gitea", preview_meta=self.preview)
        identity = _lifecycle_identity("owner/sample", "preview", "gitea", "http://127.0.0.1:3000/api/v1")
        resources.lifecycle_registration(self.root, "agent/preview", identity)
        with self.assertRaises(resources.ResourceError):
            resources.lifecycle_registration(self.root, "agent/preview", _lifecycle_identity(
                "owner/sample", "preview", "github", "https://api.github.com"))
        resources.record_lifecycle(self.root, "agent/preview", registration_generation=4)
        with self.assertRaises(resources.ResourceError):
            resources.record_lifecycle(self.root, "agent/preview", registration_generation=5)

    def test_uninstall_lifecycle_gate_runs_before_any_resource_handler(self):
        data = resources.create_manifest(self.root, self.meta, provider="gitea")
        row = next(item for item in data["resources"] if item["kind"] == "launchd")
        resources.record(self.root, resource=row["identity"], kind="launchd", resource_state="present")
        plan = resources.uninstall_plan(self.root)
        calls = []
        with self.assertRaisesRegex(RuntimeError, "not drained"):
            resources.execute_uninstall(
                self.root, plan, {"launchd": lambda _row, _phase: calls.append("resource") or "removed"},
                lifecycle_gate=lambda _manifest, _plan: (_ for _ in ()).throw(RuntimeError("not drained")))
        self.assertEqual(calls, [])
        self.assertEqual(resources.load_manifest(self.root)["state"], "uninstall_failed")


    def test_identity_mismatch_and_symlink_manifest_fail_closed(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        with self.assertRaises(resources.ResourceError):
            resources.load_manifest(self.root, expected_repository="owner/other")
        path = resources.manifest_path(self.root)
        path.unlink()
        target = self.apps / "outside.json"
        target.write_text("{}")
        path.symlink_to(target)
        with self.assertRaises(resources.ResourceError):
            resources.load_manifest(self.root)

    def test_manifest_creation_refuses_foreign_existing_application(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        with self.assertRaises(resources.ResourceError):
            resources.create_manifest(self.root, {**self.meta, "repository": "owner/other"},
                                      provider="gitea")

    def test_manifest_rejects_symlinked_application_parent(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        alias = Path(self.tmp.name) / "alias"
        alias.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(resources.ResourceError, "symbolic-link parent"):
            resources.build_manifest(alias / "owner--sample", self.meta, provider="gitea")

    def test_failed_uninstall_is_resumable_and_skips_completed_steps(self):
        data = resources.create_manifest(self.root, self.meta, provider="gitea")
        plan = resources.uninstall_plan(self.root)
        calls = []

        def fail_once(row, phase):
            calls.append((row["kind"], phase))
            if row["kind"] == "launchd":
                raise RuntimeError("simulated interruption")
            return "removed"

        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            resources.execute_uninstall(self.root, plan, {"launchd": fail_once})
        self.assertEqual(resources.load_manifest(self.root)["state"], "uninstall_failed")
        # Resume only after the exact same plan and handler now succeeds.
        done = []
        result = resources.execute_uninstall(
            self.root, plan, {"launchd": lambda row, phase: (done.append(row["identity"]["label"]) or "removed"),
                              "port": lambda row, phase: "removed",
                              "cloudflare_dns": lambda row, phase: "removed",
                              "cloudflare_ingress": lambda row, phase: "removed",
                              "path": lambda row, phase: "preserved",
                              "credential": lambda row, phase: "preserved"})
        self.assertEqual(result["state"], "uninstalled")
        self.assertTrue(done)

    def test_dry_run_does_not_advance_manifest_or_touch_resources(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        before = resources.manifest_path(self.root).read_bytes()
        sentinel = self.root / "keep.txt"
        sentinel.write_text("keep")
        plan = resources.uninstall_plan(self.root)
        self.assertEqual(resources.manifest_path(self.root).read_bytes(), before)
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertEqual(plan["mode"], "preserve-data")

    def test_uninstalled_app_can_be_reinstalled_with_retained_data(self):
        data = resources.create_manifest(self.root, self.meta, provider="gitea")
        port = next(row for row in data["resources"] if row["kind"] == "port")
        env = next(row for row in data["resources"]
                   if row["kind"] == "path" and row["identity"].get("path", "").endswith("/.env"))
        Path(env["identity"]["path"]).write_text("DATABASE_URL=retained\n")
        resources.record(self.root, state="uninstalling")
        resources.record(self.root, resource=port["identity"], kind="port", resource_state="removed")
        resources.record(self.root, resource=env["identity"], kind="path", resource_state="preserved")
        resources.record(self.root, state="uninstalled")
        restarted = resources.create_manifest(self.root, self.meta, provider="gitea")
        self.assertEqual(restarted["state"], "provisioning")
        self.assertEqual(next(row["state"] for row in restarted["resources"]
                              if row["kind"] == "port"), "planned")
        self.assertEqual(next(row["state"] for row in restarted["resources"]
                              if row["identity"] == env["identity"]), "preserved")

    def test_resume_retains_private_credential_state_when_other_account_directory_is_inaccessible(self):
        data = resources.create_manifest(
            self.root, self.meta, provider="gitea", preview_meta=self.preview)
        credential = next(row for row in data["resources"]
                          if row["kind"] == "credential"
                          and row["identity"].get("purpose") == "agent-runtime")
        resources.record(self.root, resource=credential["identity"], kind="credential",
                         resource_state="present")
        protected_path = Path(credential["identity"]["path"])
        original_exists = Path.exists

        def exists(path):
            if path == protected_path:
                raise PermissionError("private service account directory")
            return original_exists(path)

        resources.Path.exists = exists
        try:
            resumed = resources.create_manifest(
                self.root, self.meta, provider="gitea", preview_meta=self.preview)
        finally:
            resources.Path.exists = original_exists
        restored = next(row for row in resumed["resources"]
                        if row["identity"] == credential["identity"])
        self.assertEqual(restored["state"], "present")

    def test_manifest_refuses_an_unregistered_system_resource(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        path = resources.manifest_path(self.root)
        payload = json.loads(path.read_text())
        payload["resources"].append({"kind": "launchd", "identity": {"label": "com.layho.base-agent"},
                                     "disposition": "remove", "state": "present"})
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        with self.assertRaisesRegex(resources.ResourceError, "outside the app allowlist"):
            resources.load_manifest(self.root)

    def test_manifest_refuses_missing_registered_resources(self):
        resources.create_manifest(self.root, self.meta, provider="gitea", preview_meta=self.preview)
        path = resources.manifest_path(self.root)
        payload = json.loads(path.read_text())
        payload["resources"].pop()
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        with self.assertRaisesRegex(resources.ResourceError, "incomplete"):
            resources.load_manifest(self.root)

    def test_manifest_rejects_invalid_provider(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        path = resources.manifest_path(self.root)
        payload = json.loads(path.read_text())
        payload["provider"] = "unknown"
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        with self.assertRaisesRegex(resources.ResourceError, "provider is invalid"):
            resources.load_manifest(self.root)

    def test_manifest_rejects_invalid_lifecycle_state(self):
        resources.create_manifest(self.root, self.meta, provider="gitea")
        path = resources.manifest_path(self.root)
        payload = json.loads(path.read_text())
        payload["state"] = "success"
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        with self.assertRaisesRegex(resources.ResourceError, "identity is invalid"):
            resources.load_manifest(self.root)

    def test_revised_port_candidate_is_journaled_before_reservation(self):
        resources.create_manifest(
            self.root, self.meta, provider="gitea", preview_meta=self.preview,
            cloudflare={"account_id": "a", "zone_id": "z", "tunnel_id": "t"})
        changed = resources.revise_planned_environment_ports(self.root, 18124, 19124)
        self.assertEqual(changed["app_identity"]["main"]["port"], 18124)
        self.assertEqual(changed["app_identity"]["preview"]["port"], 19124)
        rows = resources.load_manifest(self.root)["resources"]
        self.assertEqual({row["identity"]["port"] for row in rows if row["kind"] == "port"},
                         {18124, 19124})
        self.assertEqual({row["identity"]["service"] for row in rows
                          if row["kind"] == "cloudflare_ingress"},
                         {"http://127.0.0.1:18124", "http://127.0.0.1:19124"})


if __name__ == "__main__":
    unittest.main()


def _lifecycle_identity(repository, environment, provider, base):
    app_id = hashlib.sha256(f"app-init-lifecycle-v1\n{provider}\n{base}\n{repository.lower()}".encode()).hexdigest()
    return {"app_id": app_id, "provider": provider, "forge_instance": base,
            "repository": repository.lower(), "environment": environment}
