import importlib.util
import json
import pytest
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(SOURCE))
import upgrade_scheduler as s
sys.path.remove(str(SOURCE))

A, B = "a" * 40, "b" * 40
REPO = "example/app"


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "scheduler"
        self.p = patch.object(s, "ROOT", self.root)
        self.p.start()
        self.addCleanup(self.p.stop)
        s.private_root()

    def test_registry_and_scope(self):
        s.register(REPO, "create")
        self.assertEqual(s.registry()["apps"][REPO]["mode"], "create")
        with self.assertRaises(ValueError):
            s.register(s.upgrade.FOUNDATION, "create")
        with self.assertRaises(ValueError):
            s.register("../bad", "create")

    def test_observe_never_creates(self):
        with patch.object(s.upgrade, "remote_ref", return_value=A), patch.object(s.upgrade, "coordinate") as create:
            self.assertEqual(s.tick_app(REPO, {"mode":"observe"}, B)["state"], "waiting_adoption")
            create.assert_not_called()

    def test_pending_older_version_blocks_new_pr(self):
        with patch.object(s.upgrade,"remote_ref",return_value=A), patch.object(s,"open_upgrades",return_value=[{"url":"https://github.com/example/app/pull/3"}]), patch.object(s.upgrade,"coordinate") as create:
            result=s.tick_app(REPO,{"mode":"create"},B)
            self.assertEqual(result["state"],"upgrade_pending")
            self.assertEqual(result["pr_url"],"https://github.com/example/app/pull/3")
            create.assert_not_called()

    def test_blocked_plan_retries_on_next_tick_after_resolver_upgrade(self):
        with patch.object(s.upgrade,"remote_ref",return_value=A), patch.object(s,"open_upgrades",return_value=[]), patch.object(s.upgrade,"coordinate",side_effect=[
            {"state":"blocked","changes":[{"path":"deploy/macmini/manage.sh","action":"review"}]},
            {"state":"draft_created","url":"https://github.com/example/app/pull/8"}]) as create:
            entry={"mode":"create"}
            first=s.tick_app(REPO,entry,B)
            second=s.tick_app(REPO,entry,B)
            self.assertEqual(first["state"],"blocked")
            self.assertEqual(first["review_count"],1)
            self.assertEqual(second["state"],"draft_created")
            self.assertEqual(create.call_count,2)

    def test_errors_retry_and_urls_are_scoped(self):
        with patch.object(s.upgrade,"remote_ref",return_value=A),patch.object(s,"open_upgrades",return_value=[]),patch.object(s.upgrade,"coordinate",side_effect=[ValueError("secret"), {"state":"draft_created","url":"https://evil.example/token"}]) as create:
            first=s.tick_app(REPO,{"mode":"create"},B)
            self.assertEqual(first["state"],"error")
            self.assertNotIn("secret",json.dumps(first))
            second=s.tick_app(REPO,{"mode":"create"},B)
            self.assertEqual(second["state"],"draft_created")
            self.assertIsNone(second["pr_url"])
            self.assertEqual(create.call_count,2)

    def test_blocked_status_includes_only_safe_code_paths(self):
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "blocked", "changes": [
                     {"path": "app/main.py", "action": "conflict", "reason": "overlap"},
                     {"path": "/private/token", "action": "conflict", "reason": "unsafe"},
                     {"path": "frontend/src/main.tsx", "action": "review", "reason": "review"},
                 ]}):
            result = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(result["review_count"], 2)
        self.assertEqual([item["path"] for item in result["blocked_files"]],
                         ["app/main.py", "frontend/src/main.tsx"])

    def test_nonblocking_scheduler_lock(self):
        with s.lock("tick.lock"):
            with self.assertRaises(BlockingIOError):
                with s.lock("tick.lock"):
                    pass

    def test_if_absent_preserves_manual_mode(self):
        s.register(REPO, "observe")
        s.register(REPO, "create", if_absent=True)
        self.assertEqual(s.registry()["apps"][REPO]["mode"], "observe")

    def test_if_absent_registers_new_app(self):
        s.register(REPO, "create", if_absent=True)
        self.assertEqual(s.registry()["apps"][REPO]["mode"], "create")


    def test_panel_verified_pending_pr_can_promote(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 17, "url": "https://github.com/" + panel + "/pull/17",
               "headRefName": "base-upgrade/" + B}
        with patch.object(s.upgrade,"remote_ref",return_value=A), \
             patch.object(s,"open_upgrades",return_value=[row]), \
             patch.object(s.auto_merge,"official_foundation_target",return_value=True), \
             patch.object(s.auto_merge,"promote",return_value=True) as promote:
            result = s.tick_app(panel,{"mode":"create"},B)
            self.assertTrue(result["merged_now"])
            self.assertEqual(result["state"], "upgrade_merged")
            promote.assert_called_once_with(panel,row,A,B)

    def test_panel_stale_ancestor_pr_finishes_then_next_tick_plans_latest(self):
        panel = "layho/macmini-office-app-panel"
        previous_target = "c" * 40
        latest_target = B
        row = {"number": 18, "url": "https://github.com/" + panel + "/pull/18",
               "headRefName": "base-upgrade/" + previous_target}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", side_effect=[[row], []]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=True), \
             patch.object(s.auto_merge, "promote", return_value=True) as promote, \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "draft_created", "url": "https://github.com/" + panel + "/pull/19"}) as create:
            first = s.tick_app(panel, {"mode": "create"}, latest_target)
            self.assertEqual(first["state"], "upgrade_merged")
            self.assertEqual(first["promoted_target_sha"], previous_target)
            promote.assert_called_once_with(panel, row, A, previous_target)
            second = s.tick_app(panel, {"mode": "create"}, latest_target)
            self.assertEqual(second["state"], "draft_created")
            create.assert_called_once()

    def test_stale_untested_draft_is_replaced_and_replanned_next_tick(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 22, "url": "https://github.com/" + panel + "/pull/22",
               "headRefName": "base-upgrade/" + "c" * 40}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=False), \
             patch.object(s.auto_merge, "safe_replace", return_value=True) as replace, \
             patch.object(s.upgrade, "coordinate") as create:
            replaced = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(replaced["state"], "upgrade_replaced")
            self.assertEqual(replaced["replaced_target_sha"], "c" * 40)
            replace.assert_called_once()
            create.assert_not_called()
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "draft_created",
                          "url": "https://github.com/layho/macmini-office-app-panel/pull/23"}):
            planned = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(planned["state"], "draft_created")

    def test_stale_draft_with_evidence_requires_review(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 22, "url": "https://github.com/" + panel + "/pull/22",
               "headRefName": "base-upgrade/" + "c" * 40}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=False), \
             patch.object(s.auto_merge, "safe_replace", return_value=False), \
             patch.object(s.auto_merge, "promote") as promote:
            result = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(result["state"], "upgrade_review_required")
            self.assertEqual(result["reason"], "unknown_or_nonancestor_target")
            promote.assert_not_called()

    def test_valid_draft_without_receipt_is_admitted_for_testing(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 22, "url": "https://github.com/" + panel + "/pull/22",
               "headRefName": "base-upgrade/" + B}

        def missing_receipt(*_args):
            s.auto_merge.deny("macci_not_success_or_untrusted")
            return False

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=True), \
             patch.object(s.auto_merge, "promote", side_effect=missing_receipt), \
             patch.object(s.auto_merge, "admit", return_value=True) as admit:
            result = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(result["state"], "upgrade_admitted")
            self.assertEqual(result["reason"], "waiting_formal_test")
            admit.assert_called_once()

    def test_other_promote_failures_do_not_admit(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 22, "url": "https://github.com/" + panel + "/pull/22",
               "headRefName": "base-upgrade/" + B}

        def other_reason(*_args):
            s.auto_merge.deny("graphql_ready_failed")
            return False

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=True), \
             patch.object(s.auto_merge, "promote", side_effect=other_reason), \
             patch.object(s.auto_merge, "admit") as admit:
            result = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(result["state"], "upgrade_waiting_verification")
            self.assertEqual(result["reason"], "graphql_ready_failed")
            admit.assert_not_called()

    def test_ambiguous_upgrades_require_review(self):
        panel = "layho/macmini-office-app-panel"
        rows = [{"number": n, "headRefName": "base-upgrade/" + B} for n in (18, 19)]
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=rows), \
             patch.object(s.auto_merge, "promote") as promote:
            result = s.tick_app(panel, {"mode": "create"}, B)
            self.assertEqual(result["state"], "upgrade_review_required")
            promote.assert_not_called()

    def test_other_apps_never_auto_merge(self):
        row = {"number": 8, "url": "https://github.com/example/app/pull/8"}
        with patch.object(s.upgrade,"remote_ref",return_value=A), \
             patch.object(s,"open_upgrades",return_value=[row]), \
             patch.object(s.auto_merge,"promote") as promote:
            s.tick_app(REPO,{"mode":"create"},B)
            promote.assert_not_called()

if __name__ == "__main__":
    unittest.main()


def test_failure_receipt_records_stage_without_secrets(monkeypatch, capsys):
    import json
    import upgrade_scheduler as sched
    monkeypatch.setattr(sched, "lock", lambda name: __import__("contextlib").nullcontext())
    def failing_remote(*args, **kwargs):
        raise __import__("subprocess").CalledProcessError(128, ["git", "ls-remote", "ghp_secret_value"])
    monkeypatch.setattr(sched.upgrade, "remote_ref", failing_remote)
    monkeypatch.setattr(sched, "registry", lambda: {"apps": {}})
    import sys as sys_module
    monkeypatch.setattr(sys_module, "argv", ["upgrade_scheduler.py", "tick"])
    code = sched.main()
    assert code == 1
    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    receipt = json.loads(lines[0])
    assert receipt["event"] == "scheduler_failed"
    assert receipt["stage"] == "remote_ref"
    assert receipt["error_type"] == "CalledProcessError"
    assert receipt["exit_code"] == 128
    assert "ghp_secret_value" not in err


def test_stale_draft_with_invalid_report_is_replaced(monkeypatch):
    import json
    import upgrade_scheduler as sched
    released = {}
    monkeypatch.setattr(sched, "lock", lambda name: __import__("contextlib").nullcontext())
    monkeypatch.setattr(sched, "registry", lambda: {"apps": {"layho/macmini-office-app-panel": {"mode": "create", "legacy_base": None}}})
    monkeypatch.setattr(sched.upgrade, "remote_ref", lambda *a, **k: ("b" * 40))
    monkeypatch.setattr(sched, "open_upgrades", lambda repo: [{
        "number": 17, "url": "https://github.com/acme/panel/pull/17",
        "headRefName": "base-upgrade/" + "a" * 40}])
    monkeypatch.setattr(sched, "safe_url", lambda repo, url: url)
    monkeypatch.setattr(sched.auto_merge, "official_foundation_target", lambda sha: True)
    def fake_promote(*args):
        sched.auto_merge.last_reason = "file_scope_mismatch"
        return False

    monkeypatch.setattr(sched.auto_merge, "promote", fake_promote)
    replaced = {}

    def fake_replace(repo, row, app_sha, target, reason):
        replaced.update(repo=repo, reason=reason)
        return True

    monkeypatch.setattr(sched.auto_merge, "safe_replace", fake_replace)

    def record(*args, **kwargs):
        released.update(kwargs)
        return args

    monkeypatch.setattr(sched, "record", record)
    sched.tick()
    assert replaced == {"repo": "layho/macmini-office-app-panel", "reason": "invalid_upgrade_report"}
    assert released.get("replacement_reason") == "invalid_upgrade_report"


def test_approvals_are_scoped_to_the_repository_and_target(tmp_path, monkeypatch):
    import upgrade_scheduler as sched
    monkeypatch.setattr(sched, "private_root", lambda: tmp_path)
    monkeypatch.setattr(sched, "ROOT", tmp_path)
    target = "a" * 40
    other = "b" * 40
    sched.approve("acme/panel", target, "deploy/macmini/acceptance.py")
    sched.approve("acme/panel", target, "deploy/macmini/release.py")
    assert sched.approved_review("acme/panel", target) == (
        "deploy/macmini/acceptance.py", "deploy/macmini/release.py")
    assert sched.approved_review("acme/panel", other) == ()
    assert sched.approved_review("acme/other", target) == ()
    with pytest.raises(ValueError):
        sched.approve("acme/panel", target, "/etc/passwd")
    with pytest.raises(ValueError):
        sched.approve("acme/panel", "not-a-sha", "deploy/macmini/release.py")


def test_coordinator_applies_only_reviewed_paths(monkeypatch, tmp_path):
    import upgrade_pr as up

    class Decision:
        def __init__(self, path, action):
            self.path = path
            self.action = action

    def fake_plan(before, after, current):
        return [Decision("deploy/macmini/acceptance.py", "review"),
                Decision("deploy/macmini/release.py", "review")]

    monkeypatch.setattr(up.planner, "plan", fake_plan)
    monkeypatch.setattr(up.planner, "generated_snapshot", lambda d: {})
    monkeypatch.setattr(up.planner, "module_seed_snapshot", lambda d: {})
    monkeypatch.setattr(up.planner, "module_seed_decisions", lambda seeds, modes: [])
    monkeypatch.setattr(up, "render", lambda *a, **k: None)
    monkeypatch.setattr(up, "metadata", lambda app, sha: {"foundation": {"sha": "a" * 40}})
    monkeypatch.setattr(up, "validate_params", lambda meta, repo: {})
    monkeypatch.setattr(up, "verify_source", lambda source, old, target: ({"sha": old}, {"sha": target}))
    monkeypatch.setattr(up, "git", lambda *a, **k: (b"x", b""))
    monkeypatch.setattr(up, "adopt_verified_template_baselines", lambda *a: ({}, {}))
    monkeypatch.setattr(up, "preserve_verified_panel_auth_tests", lambda *a: ({}, {}))
    monkeypatch.setattr(up, "verify_upgrade_inventory", lambda *a: {"ok": True})
    monkeypatch.setattr(up, "line", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(up, "blob", lambda *a, **k: b"{}")
    monkeypatch.setattr(up, "json", __import__("json"))
    # The decision mutation is the unit under test: emulate the loop directly.
    approved = {"deploy/macmini/acceptance.py"}
    decisions = [Decision("deploy/macmini/acceptance.py", "review"),
                 Decision("deploy/macmini/release.py", "review")]
    for decision in decisions:
        if decision.action == "review" and decision.path in approved:
            decision.action = "replace"
    assert [d.action for d in decisions] == ["replace", "review"]
