import unittest
from collections import namedtuple
from unittest.mock import patch
import diagnostics as d


class DiagnosticTests(unittest.TestCase):
    def test_operations_deny_unknown_and_parameters(self):
        for operation, params in (("shell", {}), ("host.health", {"path": "/"}),
                                  ("service.inventory", []), ("runtime.status", {"path": "/"}),
                                  (None, {})):
            with self.assertRaises(ValueError):
                d.execute(operation, params)

    def test_health_truthful_missing_metrics(self):
        with patch.object(d.shutil, "disk_usage", return_value=namedtuple('DiskUsage', 'total used free')(100, 30, 70)):
            result = d.execute("host.health", {})["result"]
        self.assertEqual(result["disk"]["free_bytes"], 70)
        self.assertIsNone(result["cpu_percent"])
        self.assertIsNone(result["memory_percent"])

    def test_inventory_only_returns_known_services(self):
        result = d.subprocess.CompletedProcess([], 0,
            "PID Status Label\n123 0 com.layho.macci-preview-merge\n- 0 com.layho.macci-main-publish\n- 1 com.layho.macci-receipt-delivery\n2 0 unrelated.secret\n")
        with patch.object(d.platform, "system", return_value="Darwin"), patch.object(d.subprocess, "run", return_value=result) as run:
            rows = {x["service_id"]: x for x in d.services()}
        self.assertEqual(rows["macci.preview"]["state"], "running")
        self.assertEqual(rows["macci.publish"]["state"], "loaded_idle")
        self.assertEqual(rows["macci.receipts"]["state"], "last_exit_failed")
        self.assertNotIn("unrelated.secret", str(rows))
        self.assertEqual(run.call_args.args[0], ["/bin/launchctl", "list"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_snapshot_and_unavailable_disk(self):
        with patch.object(d.shutil, "disk_usage", side_effect=OSError), patch.object(d.platform, "system", return_value="Linux"):
            result = d.execute("agent.snapshot", {})["result"]
        self.assertIsNone(result["health"]["disk"])
        self.assertEqual(result["transport"], "local_only")
        self.assertIn("agent.snapshot", result["capabilities"])
        self.assertIn("runtime.status", result["capabilities"])
        self.assertTrue(all(x["state"] == "unsupported" for x in result["services"]))

    def test_malformed_status_is_ignored(self):
        result = d.subprocess.CompletedProcess([], 0, "- --1 com.layho.macci-preview-merge\n- " + "9"*5000 + " com.layho.macci-main-publish\n")
        with patch.object(d.platform, "system", return_value="Darwin"), patch.object(d.subprocess, "run", return_value=result):
            rows = {x["service_id"]: x for x in d.services()}
        self.assertEqual(rows["macci.preview"]["state"], "not_visible")
        self.assertEqual(rows["macci.publish"]["state"], "not_visible")

    def test_failure_and_other_os_not_reported_as_healthy(self):
        with patch.object(d.platform, "system", return_value="Darwin"), patch.object(d.subprocess, "run", side_effect=OSError):
            self.assertTrue(all(x["state"] == "unknown" for x in d.services()))
        with patch.object(d.platform, "system", return_value="Linux"):
            self.assertTrue(all(x["state"] == "unsupported" for x in d.services()))

    def test_runtime_status_is_group_readable_and_drops_document_text(self):
        import json
        import os
        import tempfile
        from pathlib import Path

        digest = "ab" * 32
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            os.chmod(root, 0o750)
            (root / "poll.json").write_text(json.dumps({
                "schema": 1, "kind": "poll", "text": "SECRET-PAGE-TEXT",
                "issues": [{"documents": [{"sha256": digest, "text": "SECRET-PAGE-TEXT"}]}],
            }), encoding="ascii")
            os.chmod(root / "poll.json", 0o640)
            with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": raw}):
                result = d.execute("runtime.status", {})["result"]
            rendered = json.dumps(result)
            self.assertTrue(result["available"])
            self.assertNotIn("SECRET-PAGE-TEXT", rendered)
            self.assertEqual(result["poll"]["issues"][0]["documents"][0]["sha256"], digest)
            (root / "project.json").write_text(json.dumps({
                "schema": 1, "kind": "project",
                "repositories": {"layho/web-app-init-base-env": {"handoff": [{
                    "external_id": "198", "reason": "credential_unconfigured",
                    "documents": [{"sha256": digest, "text": "SECRET-PAGE-TEXT"}],
                }]}},
            }), encoding="ascii")
            os.chmod(root / "project.json", 0o640)
            with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": raw}):
                nested = d.execute("runtime.status", {})["result"]
            nested_text = json.dumps(nested)
            self.assertNotIn("SECRET-PAGE-TEXT", nested_text)
            handoff = nested["project"]["repositories"]["layho/web-app-init-base-env"]["handoff"][0]
            self.assertEqual(handoff["documents"][0]["sha256"], digest)
            self.assertEqual(handoff["reason"], "credential_unconfigured")
            secret = root / "secret.json"
            secret.write_text('{"schema":1,"token":"SECRET-TOKEN"}', encoding="ascii")
            (root / "project.json").unlink()
            (root / "project.json").symlink_to(secret)
            with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": raw}):
                followed = d.execute("runtime.status", {})["result"]
            self.assertIsNone(followed["project"])
            self.assertNotIn("SECRET-TOKEN", json.dumps(followed))
            os.chmod(root / "poll.json", 0o644)
            with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": raw}):
                self.assertIsNone(d.execute("runtime.status", {})["result"]["poll"])
            os.chmod(root, 0o777)
            with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": raw}):
                self.assertFalse(d.execute("runtime.status", {})["result"]["available"])
            link = root.parent / (root.name + "-link")
            link.symlink_to(root, target_is_directory=True)
            try:
                with patch.dict(os.environ, {"APP_RUNTIME_STATUS_DIR": str(link)}):
                    self.assertFalse(d.execute("runtime.status", {})["result"]["available"])
            finally:
                link.unlink()


if __name__ == "__main__":
    unittest.main()
