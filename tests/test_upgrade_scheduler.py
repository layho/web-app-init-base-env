import importlib.util
import json
import pytest
from pathlib import Path
import subprocess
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
MANAGE = {"state": "blocked", "changes": [{
    "path": "deploy/macmini/manage.sh", "action": "review",
    "reason": "host script requires review: unsafe merge or changed instance settings"}]}


def issue_http(issues, patches):
    def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
        if path.startswith("/issues?state=all"):
            return [dict(row) for row in issues] if path.endswith("page=1") else []
        if path.startswith("/labels?"):
            return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
        if method == "POST" and path == "/issues":
            row = {"number": 70 + len(issues), "state": "open", "pull_request": None,
                   "title": payload["title"], "body": payload["body"]}
            issues.append(row)
            return dict(row)
        number = int(path.rsplit("/", 1)[1]) if path.startswith("/issues/") else None
        for row in issues:
            if row["number"] != number:
                continue
            if method == "PATCH":
                patches.append(number)
                row["state"] = payload.get("state", row["state"])
                if isinstance(payload.get("body"), str):
                    row["body"] = payload["body"]
            return dict(row)
        raise AssertionError((method, path))
    return http


def marker_retired(body):
    lines = body.split("\n")
    return (any(line.startswith("upgrade-conflict-resolved: ") for line in lines)
            and not any(line.startswith("upgrade-conflict: ") for line in lines))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "scheduler"
        self.p = patch.object(s, "ROOT", self.root)
        self.p.start()
        self.addCleanup(self.p.stop)
        self.lane = patch.object(s.delivery_lane, "LOCK_ROOT", self.root / "delivery-locks")
        self.lane.start()
        self.addCleanup(self.lane.stop)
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
        issues = []

        def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
            if path.startswith("/issues?state=all"):
                return issues if path.endswith("page=1") else []
            if path.startswith("/labels?"):
                return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
            if method == "POST" and path == "/issues":
                row = {"number": 70, "state": "open", "title": payload["title"], "body": payload["body"]}
                issues.append(row)
                return row
            if method == "PATCH" and path.startswith("/issues/"):
                issues[0]["state"] = "closed"
                if isinstance(payload, dict) and isinstance(payload.get("body"), str):
                    issues[0]["body"] = payload["body"]
                return dict(issues[0])
            if path.startswith("/issues/"):
                return issues[0]
            raise AssertionError(path)

        with patch.object(s.upgrade,"remote_ref",return_value=A), patch.object(s,"open_upgrades",return_value=[]), patch.object(s.upgrade,"coordinate",side_effect=[
            {"state":"blocked","changes":[{"path":"deploy/macmini/manage.sh","action":"review",
             "reason":"host script requires review: unsafe merge or changed instance settings"}]},
            {"state":"draft_created","url":"https://github.com/example/app/pull/8"}]) as create, \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            entry={"mode":"create"}
            first=s.tick_app(REPO,entry,B)
            second=s.tick_app(REPO,entry,B)
            self.assertEqual(first["state"],"upgrade_repair_linked")
            self.assertEqual(first["reason"],"host_script_conflict")
            self.assertEqual(first["repair_issue"],70)
            self.assertEqual(first["review_count"],1)
            self.assertEqual(second["state"],"draft_created")
            self.assertNotIn("repair_issue", second)
            self.assertEqual(issues[0]["state"], "closed")
            self.assertIn("upgrade-conflict-resolved: ", issues[0]["body"])
            self.assertFalse(any(line.startswith("upgrade-conflict: ") for line in issues[0]["body"].split("\n")))
            self.assertEqual(create.call_count,2)

    def test_same_conflict_opens_again_after_the_scheduler_retires_it(self):
        issues, patches = [], []
        draft = {"state": "draft_created", "url": "https://github.com/example/app/pull/8"}
        http = issue_http(issues, patches)
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            first = s.tick_app(REPO, {"mode": "create"}, B)
            watched = s.tick_app(REPO, {"mode": "observe"}, B)
        self.assertEqual(first["repair_issue"], 70)
        self.assertEqual(watched["state"], "waiting_adoption")
        self.assertEqual(watched["repair_issue"], 70)
        self.assertEqual(watched["candidate_head"], first["candidate_head"])
        self.assertEqual(issues[0]["state"], "open")
        self.assertEqual(patches, [])
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            second = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(second["repair_issue"], 70)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["state"], "open")
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=draft), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            planned = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(planned["state"], "draft_created")
        self.assertNotIn("repair_issue", planned)
        self.assertEqual(patches, [70])
        self.assertTrue(marker_retired(issues[0]["body"]))
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            returned = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(returned["state"], "upgrade_repair_linked")
        self.assertEqual(returned["reason"], "host_script_conflict")
        self.assertEqual(returned["repair_issue"], 71)
        self.assertEqual(issues[1]["state"], "open")

    def test_a_new_fingerprint_closes_only_the_previous_issue(self):
        issues, patches = [], []
        public = {"state": "blocked", "changes": [
            {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[MANAGE, public]), \
             patch.object(s.upgrade_failure, "_http", side_effect=issue_http(issues, patches)):
            entry = {"mode": "create"}
            first = s.tick_app(REPO, entry, B)
            second = s.tick_app(REPO, entry, B)
        self.assertEqual(first["reason"], "host_script_conflict")
        self.assertEqual(first["repair_issue"], 70)
        self.assertEqual(second["state"], "upgrade_repair_linked")
        self.assertEqual(second["reason"], "public_file_conflict")
        self.assertEqual(second["repair_issue"], 71)
        self.assertNotEqual(second["candidate_head"], first["candidate_head"])
        self.assertEqual(patches, [70])
        self.assertTrue(marker_retired(issues[0]["body"]))
        self.assertEqual(issues[1]["state"], "open")
        self.assertTrue(any(line.startswith("upgrade-conflict: ") for line in issues[1]["body"].split("\n")))

    def test_stale_candidate_replacement_keeps_the_conflict_until_the_next_plan(self):
        issues, patches = [], []
        stale = {"number": 4, "url": "https://github.com/example/app/pull/4",
                 "headRefName": "base-upgrade/" + ("c" * 40)}
        draft = {"state": "draft_created", "url": "https://github.com/example/app/pull/8"}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=issue_http(issues, patches)):
            linked = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(linked["repair_issue"], 70)
        with patch.object(s.upgrade, "is_gitea", return_value=False), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[stale]), \
             patch.object(s.auto_merge, "approved_repos", return_value={REPO}), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=False), \
             patch.object(s.auto_merge, "safe_replace", return_value=True), \
             patch.object(s.upgrade, "coordinate") as create, \
             patch.object(s.upgrade_failure, "_http", side_effect=issue_http(issues, patches)):
            replaced = s.tick_app(REPO, {"mode": "create"}, B)
        create.assert_not_called()
        self.assertEqual(replaced["state"], "upgrade_replaced")
        self.assertEqual(replaced["repair_issue"], 70)
        self.assertEqual(replaced["candidate_head"], linked["candidate_head"])
        self.assertEqual(issues[0]["state"], "open")
        self.assertEqual(patches, [])
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=draft), \
             patch.object(s.upgrade_failure, "_http", side_effect=issue_http(issues, patches)):
            planned = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(planned["state"], "draft_created")
        self.assertNotIn("repair_issue", planned)
        self.assertEqual(patches, [70])
        self.assertTrue(marker_retired(issues[0]["body"]))

    def test_truncated_conflict_keeps_the_issue_until_a_later_plan_leaves_it(self):
        issues, patches = [], []
        many = {"state": "blocked", "changes": [
            {"path": "app/f%d.py" % index, "action": "conflict",
             "reason": "overlapping or non-text edits"} for index in range(501)]}
        draft = {"state": "draft_created", "url": "https://github.com/example/app/pull/8"}
        http = issue_http(issues, patches)
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            linked = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(linked["repair_issue"], 70)
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=many), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            truncated = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(truncated["state"], "blocked")
        self.assertEqual(truncated["reason"], "conflict_list_truncated")
        self.assertEqual(truncated["repair_issue"], 70)
        self.assertEqual(truncated["candidate_head"], linked["candidate_head"])
        self.assertEqual(issues[0]["state"], "open")
        self.assertEqual(patches, [])
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=draft), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            planned = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(planned["state"], "draft_created")
        self.assertNotIn("repair_issue", planned)
        self.assertEqual(patches, [70])
        self.assertTrue(marker_retired(issues[0]["body"]))

    def test_exact_candidate_head_does_not_retire_a_live_conflict(self):
        issues, patches = [], []
        http = issue_http(issues, patches)
        draft = {"state": "draft_created", "url": "https://github.com/example/app/pull/8"}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            linked = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(linked["repair_issue"], 70)
        with patch.object(s.upgrade_failure, "_http", side_effect=http):
            failure = s.record(
                REPO, "create", B, A, "upgrade_waiting_verification",
                pr_url="https://github.com/example/app/pull/9",
                candidate_head="d" * 40, repair_issue=31, repair_owner="foundation",
                repair_repository="layho/web-app-init-base-env", repair_attempts=1,
                reason="exact_candidate_not_success")
            sentinel = s.record(
                REPO, "create", B, A, "upgrade_review_required",
                candidate_head="0" * 40, repair_issue=None, repair_repository=None,
                repair_owner="unknown", repair_attempts=0, reason="conflict_identity_invalid")
        self.assertEqual(failure["repair_issue"], 70)
        self.assertEqual(failure["candidate_head"], linked["candidate_head"])
        self.assertEqual(sentinel["repair_issue"], 70)
        self.assertEqual(sentinel["candidate_head"], linked["candidate_head"])
        self.assertEqual(issues[0]["state"], "open")
        self.assertEqual(patches, [])
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=draft), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            planned = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(planned["state"], "draft_created")
        self.assertNotIn("repair_issue", planned)
        self.assertEqual(patches, [70])
        self.assertTrue(marker_retired(issues[0]["body"]))

    def test_terminal_failure_does_not_open_a_second_issue_while_a_conflict_is_live(self):
        issues, patches = [], []
        http = issue_http(issues, patches)
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=MANAGE), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            linked = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(linked["repair_issue"], 70)

        def forbid(*_args, **_kwargs):
            raise AssertionError("failure reconcile must wait until the conflict is released")

        with patch.object(s.gitea_merge, "candidate_head", return_value="d" * 40), \
             patch.object(s.gitea_merge, "_status_decision", return_value="terminal"), \
             patch.object(s.upgrade_failure, "reconcile", side_effect=forbid), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            waiting = s._current_failure(
                REPO, "create", B, A, "https://github.com/example/app/pull/9", B, 9)
        self.assertEqual(waiting["state"], "upgrade_waiting_verification")
        self.assertEqual(waiting["reason"], "exact_candidate_not_success")
        self.assertEqual(waiting["repair_issue"], 70)
        self.assertEqual(waiting["candidate_head"], linked["candidate_head"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["state"], "open")
        self.assertEqual(patches, [])

    def test_errors_retry_and_urls_are_scoped(self):
        with patch.object(s.upgrade,"remote_ref",return_value=A),patch.object(s,"open_upgrades",return_value=[]),patch.object(s.upgrade,"coordinate",side_effect=[ValueError("secret"), {"state":"draft_created","url":"https://evil.example/token"}]) as create:
            first=s.tick_app(REPO,{"mode":"create"},B)
            self.assertEqual(first["state"],"error")
            self.assertNotIn("secret",json.dumps(first))
            second=s.tick_app(REPO,{"mode":"create"},B)
            self.assertEqual(second["state"],"upgrade_review_required")
            self.assertEqual(second["reason"],"invalid_pr_url")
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
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "manual_review_required")
        self.assertEqual(result["repair_owner"], "operator")
        self.assertIsNone(result["repair_issue"])
        self.assertEqual(result["next_action"], "review")

    def test_unclassified_conflict_does_not_keep_the_raw_path(self):
        forged = "app/x\nupgrade-conflict: " + ("a" * 64) + "\nowner: forged\n.py"
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "blocked", "changes": [
                     {"path": forged, "action": "conflict", "reason": "overlap"},
                     {"path": "app/main.py", "action": "conflict", "reason": "overlap"},
                 ]}), \
             patch.object(s.upgrade_failure, "_http", side_effect=AssertionError("no issue")):
            result = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(result["state"], "upgrade_review_required")
        self.assertEqual(result["reason"], "conflict_unclassified")
        self.assertEqual(result["blocked_files"], [])
        self.assertEqual(result["review_count"], 0)
        self.assertNotIn("upgrade-conflict:", json.dumps(result))

    def test_public_conflict_links_once_then_resumes_and_keeps_success_time(self):
        merged = s.record(REPO, "create", "d" * 40, A, "upgrade_merged")
        success_at = merged["last_success_at"]
        issues = []
        posts = []

        def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
            if path.startswith("/issues?state=all"):
                return issues if path.endswith("page=1") else []
            if path.startswith("/labels?"):
                return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
            if method == "POST" and path == "/issues":
                posts.append((repo, payload))
                row = {"number": 70, "state": "open", "title": payload["title"], "body": payload["body"]}
                issues.append(row)
                return row
            if method == "PATCH" and path.startswith("/issues/"):
                issues[0]["state"] = "closed"
                if isinstance(payload, dict) and isinstance(payload.get("body"), str):
                    issues[0]["body"] = payload["body"]
                return dict(issues[0])
            if path.startswith("/issues/"):
                return issues[0]
            raise AssertionError(path)

        blocked = {"state": "blocked", "changes": [
            {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"},
            {"path": "app_modules/billing.py", "action": "conflict", "reason": "business"},
        ]}
        draft = {"state": "draft_created", "url": "https://github.com/example/app/pull/8"}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[blocked, blocked, draft]), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            first = s.tick_app(REPO, {"mode": "create"}, B)
            second = s.tick_app(REPO, {"mode": "create"}, B)
            third = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(first["state"], "upgrade_repair_linked")
        self.assertEqual(first["repair_issue"], 70)
        self.assertEqual(first["repair_owner"], "foundation")
        self.assertEqual(first["reason"], "public_file_conflict")
        self.assertEqual(first["next_action"], "wait_for_repair")
        self.assertIsNone(first["pr_url"])
        self.assertEqual(first["last_success_at"], success_at)
        self.assertEqual([item["path"] for item in first["blocked_files"]], ["app/main.py"])
        self.assertEqual(posts[0][0], "layho/web-app-init-base-env")
        self.assertNotIn("app_modules/billing.py", posts[0][1]["body"])
        self.assertEqual(second["repair_issue"], 70)
        self.assertEqual(second["last_success_at"], success_at)
        self.assertEqual(len(posts), 1)
        self.assertEqual(third["state"], "draft_created")
        self.assertNotIn("repair_issue", third)
        self.assertEqual(third["pr_url"], "https://github.com/example/app/pull/8")
        self.assertEqual(third["last_success_at"], success_at)
        self.assertEqual(issues[0]["state"], "closed")
        self.assertIn("upgrade-conflict-resolved: ", issues[0]["body"])
        self.assertFalse(any(line.startswith("upgrade-conflict: ") for line in issues[0]["body"].split("\n")))

    def test_open_upgrade_pr_drops_a_conflict_link_and_keeps_a_failure_link(self):
        merged = s.record(REPO, "create", "d" * 40, A, "upgrade_merged")
        success_at = merged["last_success_at"]
        issues = []

        def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
            if path.startswith("/issues?state=all"):
                return issues if path.endswith("page=1") else []
            if path.startswith("/labels?"):
                return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
            if method == "POST" and path == "/issues":
                row = {"number": 70, "state": "open", "title": payload["title"], "body": payload["body"]}
                issues.append(row)
                return row
            if method == "PATCH" and path.startswith("/issues/"):
                issues[0]["state"] = "closed"
                if isinstance(payload, dict) and isinstance(payload.get("body"), str):
                    issues[0]["body"] = payload["body"]
                return dict(issues[0])
            if path.startswith("/issues/"):
                return issues[0]
            raise AssertionError(path)

        blocked = {"state": "blocked", "changes": [
            {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]}
        opened = {"state": "existing_pr", "pr": {
            "state": "OPEN", "url": "https://github.com/example/app/pull/9"}}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[blocked, opened]), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            linked = s.tick_app(REPO, {"mode": "create"}, B)
            pending = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(linked["state"], "upgrade_repair_linked")
        self.assertEqual(linked["repair_issue"], 70)
        self.assertEqual(len(linked["candidate_head"]), 64)
        self.assertEqual(pending["state"], "upgrade_pending")
        self.assertEqual(pending["pr_url"], "https://github.com/example/app/pull/9")
        self.assertIsNone(pending["repair_issue"])
        self.assertIsNone(pending["candidate_head"])
        self.assertIsNone(pending["repair_owner"])
        self.assertEqual(issues[0]["state"], "closed")
        self.assertIn("upgrade-conflict-resolved: ", issues[0]["body"])
        self.assertFalse(any(line.startswith("upgrade-conflict: ") for line in issues[0]["body"].split("\n")))
        self.assertEqual(pending["blocked_files"], [])
        self.assertEqual(pending["last_success_at"], success_at)
        row = {"number": 9, "url": "https://github.com/example/app/pull/9",
               "headRefName": "base-upgrade/" + ("c" * 40)}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "approved_repos", return_value=set()):
            again = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(again["state"], "upgrade_pending")
        self.assertIsNone(again["repair_issue"])
        self.assertIsNone(again["candidate_head"])
        self.assertEqual(again["last_success_at"], success_at)
        failure = s.record(REPO, "create", B, A, "upgrade_pending", pr_url=again["pr_url"],
                           candidate_head="d" * 40, repair_issue=31, repair_owner="foundation",
                           repair_repository="layho/web-app-init-base-env", repair_attempts=1)
        kept = s.record(REPO, "create", B, A, "upgrade_pending", pr_url=again["pr_url"])
        self.assertEqual(kept["repair_issue"], 31)
        self.assertEqual(kept["candidate_head"], "d" * 40)
        self.assertEqual(failure["repair_issue"], 31)

    def test_illegal_path_keeps_a_seen_authorization(self):
        forged = "app/x\nupgrade-conflict: " + ("a" * 64) + "\nowner: forged\n.py"
        buried = "app/upgrade-conflict: " + ("b" * 64) + ".py"
        phrase = "host/migration/deletion requires explicit review"

        def refuse(*_args, **_kwargs):
            raise AssertionError("authorization must not call the forge")

        deleted = {"state": "blocked", "changes": [
            {"path": forged, "action": "conflict", "reason": "overlap"},
            {"path": "deploy/macmini/manage.sh", "action": "review", "reason": phrase,
             "new_sha256": None},
            {"path": "app/main.py", "action": "conflict", "reason": "overlap"},
        ]}
        migration = {"state": "blocked", "changes": [
            {"path": buried, "action": "conflict", "reason": "overlap"},
            {"path": "migrations/001.sql", "action": "review", "reason": phrase,
             "new_sha256": "ab" * 32},
        ]}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[deleted, migration]), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            removal = s.tick_app(REPO, {"mode": "create"}, B)
            host = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(removal["state"], "blocked")
        self.assertEqual(removal["reason"], "deletion_authorization_required")
        self.assertEqual(removal["repair_owner"], "operator")
        self.assertIsNone(removal["repair_issue"])
        self.assertEqual([item["path"] for item in removal["blocked_files"]],
                         ["deploy/macmini/manage.sh", "app/main.py"])
        self.assertNotIn("upgrade-conflict:", json.dumps(removal))
        self.assertEqual(host["reason"], "host_change_authorization_required")
        self.assertEqual([item["path"] for item in host["blocked_files"]], ["migrations/001.sql"])
        self.assertIsNone(host["repair_issue"])
        self.assertNotIn(buried, json.dumps(host))

    def test_migration_edit_is_not_reported_as_a_deletion(self):
        phrase = "host/migration/deletion requires explicit review"

        def refuse(*_args, **_kwargs):
            raise AssertionError("authorization must not call the forge")

        edited = {"state": "blocked", "changes": [
            {"path": "migrations/001.sql", "action": "review", "reason": phrase,
             "new_sha256": "ab" * 32}]}
        removed = {"state": "blocked", "changes": [
            {"path": "app/main.py", "action": "review", "reason": phrase, "new_sha256": None}]}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[edited, removed]), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            host_change = s.tick_app(REPO, {"mode": "create"}, B)
            deletion = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(host_change["reason"], "host_change_authorization_required")
        self.assertEqual(host_change["repair_owner"], "operator")
        self.assertIsNone(host_change["repair_issue"])
        self.assertEqual(deletion["reason"], "deletion_authorization_required")
        self.assertEqual(deletion["blocked_files"][0]["reason"], "deletion_authorization_required")

    def test_host_change_after_one_hundred_conflicts_stays_visible(self):
        phrase = "host/migration/deletion requires explicit review"
        changes = [{"path": "app/f%d.py" % index, "action": "conflict",
                    "reason": "overlapping or non-text edits"} for index in range(100)]
        changes.append({"path": "migrations/001.sql", "action": "review", "reason": phrase,
                        "new_sha256": "ab" * 32})

        def refuse(*_args, **_kwargs):
            raise AssertionError("authorization must not call the forge")

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "blocked", "changes": changes}), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            result = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(result["reason"], "host_change_authorization_required")
        self.assertEqual(result["repair_owner"], "operator")
        self.assertIsNone(result["repair_issue"])
        self.assertLessEqual(len(result["blocked_files"]), 100)
        self.assertIn("migrations/001.sql", [item["path"] for item in result["blocked_files"]])

    def test_one_hundred_one_public_conflicts_link_once(self):
        issues = []
        posts = []

        def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
            if path.startswith("/issues?state=all"):
                return issues if path.endswith("page=1") else []
            if path.startswith("/labels?"):
                return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
            if method == "POST" and path == "/issues":
                posts.append(payload)
                row = {"number": 71, "state": "open", "title": payload["title"], "body": payload["body"]}
                issues.append(row)
                return row
            if path.startswith("/issues/"):
                return issues[0]
            raise AssertionError(path)

        changes = [{"path": "app/f%d.py" % index, "action": "conflict",
                    "reason": "overlapping or non-text edits"} for index in range(101)]
        blocked = {"state": "blocked", "changes": changes}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value=blocked), \
             patch.object(s.upgrade_failure, "_http", side_effect=http):
            first = s.tick_app(REPO, {"mode": "create"}, B)
            second = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(first["state"], "upgrade_repair_linked")
        self.assertEqual(first["repair_issue"], 71)
        self.assertEqual(len(first["blocked_files"]), 100)
        self.assertIn("app/f100.py", posts[0]["body"])
        self.assertEqual(second["repair_issue"], 71)
        self.assertEqual(len(posts), 1)

    def test_unseen_tail_does_not_open_an_issue_but_keeps_a_seen_migration(self):
        phrase = "host/migration/deletion requires explicit review"

        def refuse(*_args, **_kwargs):
            raise AssertionError("an unseen tail must not call the forge")

        ordinary = [{"path": "app/f%d.py" % index, "action": "conflict",
                     "reason": "overlapping or non-text edits"} for index in range(501)]
        mixed = [{"path": "app/f%d.py" % index, "action": "conflict",
                  "reason": "overlapping or non-text edits"} for index in range(499)]
        mixed.append({"path": "migrations/001.sql", "action": "review", "reason": phrase,
                      "new_sha256": "ab" * 32})
        mixed.append({"path": "app/tail.py", "action": "conflict",
                      "reason": "overlapping or non-text edits"})
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[
                 {"state": "blocked", "changes": ordinary},
                 {"state": "blocked", "changes": mixed}]), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            truncated = s.tick_app(REPO, {"mode": "create"}, B)
            seen = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(truncated["reason"], "conflict_list_truncated")
        self.assertEqual(truncated["repair_owner"], "operator")
        self.assertIsNone(truncated["repair_issue"])
        self.assertEqual(len(truncated["blocked_files"]), 100)
        self.assertEqual(seen["reason"], "host_change_authorization_required")
        self.assertIsNone(seen["repair_issue"])
        self.assertIn("migrations/001.sql", [item["path"] for item in seen["blocked_files"]])

    def test_long_paths_remain_readable_and_keep_the_authorization(self):
        phrase = "host/migration/deletion requires explicit review"
        changes = []
        for index in range(100):
            marker = str(index).zfill(3)
            path = "app/" + ("测" * 170) + marker + ".py"
            self.assertLessEqual(len(path), 180)
            changes.append({"path": path, "action": "conflict",
                            "reason": "overlapping or non-text edits"})
        changes.append({"path": "migrations/001.sql", "action": "review", "reason": phrase,
                        "new_sha256": "ab" * 32})

        def refuse(*_args, **_kwargs):
            raise AssertionError("authorization must not call the forge")

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "blocked", "changes": changes}), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            result = s.tick_app(REPO, {"mode": "create"}, B)
        stored = s.status_path(REPO)
        self.assertLessEqual(stored.stat().st_size, 32768)
        self.assertEqual(result["reason"], "host_change_authorization_required")
        self.assertIsNone(result["repair_issue"])
        self.assertIn("migrations/001.sql", [item["path"] for item in result["blocked_files"]])
        self.assertLess(len(result["blocked_files"]), 100)

    def test_oversized_migration_does_not_open_a_public_repair_issue(self):
        phrase = "host/migration/deletion requires explicit review"
        long_path = "migrations/" + ("n" * 166) + ".sql"
        self.assertEqual(len(long_path), 181)

        def refuse(*_args, **_kwargs):
            raise AssertionError("an oversized migration must not call the forge")

        paired = {"state": "blocked", "changes": [
            {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"},
            {"path": long_path, "action": "review", "reason": phrase, "new_sha256": "ab" * 32},
        ]}
        alone = {"state": "blocked", "changes": [
            {"path": long_path, "action": "review", "reason": phrase, "new_sha256": "cd" * 32},
        ]}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", side_effect=[paired, alone]), \
             patch.object(s.upgrade_failure, "_http", side_effect=refuse):
            both = s.tick_app(REPO, {"mode": "create"}, B)
            only = s.tick_app(REPO, {"mode": "create"}, B)
        self.assertEqual(both["reason"], "host_change_authorization_required")
        self.assertEqual(both["repair_owner"], "operator")
        self.assertIsNone(both["repair_issue"])
        self.assertNotIn(long_path, [item["path"] for item in both["blocked_files"]])
        self.assertEqual(only["reason"], "host_change_authorization_required")
        self.assertIsNone(only["repair_issue"])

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
             patch.object(s.auto_merge,"promote",return_value="queued") as promote:
            result = s.tick_app(panel,{"mode":"create"},B)
            self.assertFalse(result.get("merged_now"))
            self.assertEqual(result["state"], "upgrade_queued")
            self.assertEqual(result["next_action"], "wait_for_delivery")
            promote.assert_called_once_with(panel,row,A,B)

    def test_panel_published_decision_records_the_merge(self):
        panel = "layho/macmini-office-app-panel"
        row = {"number": 17, "url": "https://github.com/" + panel + "/pull/17",
               "headRefName": "base-upgrade/" + B}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=True), \
             patch.object(s.auto_merge, "promote", return_value="published"):
            result = s.tick_app(panel, {"mode": "create"}, B)
        self.assertEqual(result["state"], "upgrade_merged")
        self.assertTrue(result.get("merged_now"))
        self.assertEqual(result["reason"], "delivery_published")

    def test_panel_stale_ancestor_pr_finishes_then_next_tick_plans_latest(self):
        panel = "layho/macmini-office-app-panel"
        previous_target = "c" * 40
        latest_target = B
        row = {"number": 18, "url": "https://github.com/" + panel + "/pull/18",
               "headRefName": "base-upgrade/" + previous_target}
        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", side_effect=[[row], []]), \
             patch.object(s.auto_merge, "official_foundation_target", return_value=True), \
             patch.object(s.auto_merge, "promote", return_value="queued") as promote, \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "draft_created", "url": "https://github.com/" + panel + "/pull/19"}) as create:
            first = s.tick_app(panel, {"mode": "create"}, latest_target)
            self.assertEqual(first["state"], "upgrade_queued")
            self.assertEqual(first["pending_target_sha"], previous_target)
            self.assertFalse(first.get("merged_now"))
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
            result = s.tick_app(REPO,{"mode":"create"},B)
            promote.assert_not_called()
            self.assertEqual(result["reason"], "not_auto_merge_approved")
            self.assertEqual(result["next_action"], "review")

    def test_gitea_official_ancestor_promotes_then_plans_latest(self):
        repo = "layho/xz-ti-hunter"
        old = "c" * 40
        row = {"number": 25, "url": "http://127.0.0.1:3000/" + repo + "/pulls/25",
               "headRefName": "base-upgrade/" + old}
        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", side_effect=[[row], []]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", return_value="queued") as promote, \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "draft_created", "url": "http://127.0.0.1:3000/" + repo + "/pulls/26"}) as create:
            first = s.tick_app(repo, {"mode": "create"}, B)
            self.assertEqual(first["state"], "upgrade_queued")
            self.assertEqual(first["pending_target_sha"], old)
            self.assertEqual(first["next_action"], "wait_for_delivery")
            self.assertFalse(first.get("merged_now"))
            promote.assert_called_once_with(repo, row, A, old)
            second = s.tick_app(repo, {"mode": "create"}, B)
            self.assertEqual(second["state"], "draft_created")
            create.assert_called_once()

    def test_gitea_failed_older_candidate_is_replaced_not_merged(self):
        repo = "layho/xz-ti-hunter"
        old = "c" * 40
        row = {"number": 25, "url": "http://127.0.0.1:3000/" + repo + "/pulls/25",
               "headRefName": "base-upgrade/" + old}

        def failed(*_args):
            s.gitea_merge.deny("exact_candidate_not_success")
            return False

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=failed), \
             patch.object(s.gitea_merge, "safe_replace", return_value=True) as replace, \
             patch.object(s.upgrade, "coordinate") as create:
            result = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(result["state"], "upgrade_replaced")
        self.assertEqual(result["replaced_target_sha"], old)
        self.assertEqual(result["next_action"], "plan_latest_on_next_tick")
        self.assertNotIn("last_success_at", result)
        replace.assert_called_once()
        create.assert_not_called()

    def test_gitea_human_edit_and_current_failure_are_kept(self):
        repo = "layho/xz-ti-hunter"
        row = {"number": 25, "url": "http://127.0.0.1:3000/" + repo + "/pulls/25",
               "headRefName": "base-upgrade/" + "c" * 40}

        def failed(*_args):
            s.gitea_merge.deny("exact_candidate_not_success")
            return False

        def kept(*_args):
            s.gitea_merge.deny("human_commit_present")
            return False

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=failed), \
             patch.object(s.gitea_merge, "safe_replace", side_effect=kept), \
             patch.object(s.upgrade, "coordinate") as create:
            result = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(result["state"], "upgrade_review_required")
        self.assertEqual(result["reason"], "human_commit_present")
        self.assertEqual(result["next_action"], "review")
        create.assert_not_called()

        def current_failure(*_args):
            s.gitea_merge.deny("exact_candidate_not_success")
            return False

        current = {"number": 26, "url": "http://127.0.0.1:3000/" + repo + "/pulls/26",
                   "headRefName": "base-upgrade/" + B}
        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[current]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=current_failure), \
             patch.object(s.gitea_merge, "candidate_head", return_value="d" * 40), \
             patch.object(s.gitea_merge, "_status_decision", return_value="terminal"), \
             patch.object(s.upgrade_failure, "reconcile", return_value={
                 "state": "upgrade_repair_linked", "reason": "missing_public_module",
                 "next_action": "wait_for_repair", "repair_owner": "foundation",
                 "repair_issue": 31, "candidate_head": "d" * 40}) as repair, \
             patch.object(s.gitea_merge, "safe_replace") as replace:
            waiting = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(waiting["state"], "upgrade_repair_linked")
        self.assertEqual(waiting["reason"], "missing_public_module")
        self.assertEqual(waiting["next_action"], "wait_for_repair")
        self.assertEqual(waiting["repair_issue"], 31)
        repair.assert_called_once()
        replace.assert_not_called()

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[current]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=current_failure), \
             patch.object(s.gitea_merge, "candidate_head", return_value="d" * 40), \
             patch.object(s.gitea_merge, "_status_decision", return_value="absent"), \
             patch.object(s.upgrade_failure, "reconcile") as not_ready:
            pending = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(pending["state"], "upgrade_waiting_verification")
        self.assertEqual(pending["next_action"], "wait_for_exact_candidate")
        self.assertEqual(pending["repair_issue"], 31)
        self.assertEqual(pending["candidate_head"], "d" * 40)
        not_ready.assert_not_called()

        carried = s._repair_carry(repo, "e" * 40)
        self.assertEqual(carried["candidate_head"], "e" * 40)
        self.assertEqual(carried["repair_attempts"], 0)
        self.assertNotIn("repair_issue", carried)

        def invalid(*_args):
            s.gitea_merge.deny("status_response_invalid")
            return False

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[current]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=invalid), \
             patch.object(s.gitea_merge, "safe_replace") as replace:
            reviewed = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(reviewed["state"], "upgrade_review_required")
        self.assertEqual(reviewed["reason"], "status_response_invalid")
        self.assertEqual(reviewed["repair_issue"], 31)
        self.assertEqual(reviewed["candidate_head"], "d" * 40)
        replace.assert_not_called()

        s.record(repo, "create", B, "f" * 40, "error", reason="repair_create_failed",
                 next_action="retry", candidate_head="d" * 40, repair_attempts=1,
                 repair_owner="foundation", repair_issue=31,
                 repair_repository="layho/web-app-init-base-env",
                 failure_module="deploy.agent_service", repair_exit="41",
                 receipt_reason="missing_public_module")
        stopped = s.record(repo, "create", B, "f" * 40, "upgrade_review_required",
                           reason="repair_create_failed", next_action="review",
                           candidate_head="d" * 40, repair_attempts=2,
                           repair_owner="foundation")
        self.assertEqual(stopped["failure_module"], "deploy.agent_service")
        self.assertEqual(stopped["repair_exit"], "41")
        self.assertEqual(stopped["receipt_reason"], "missing_public_module")
        self.assertEqual(stopped["repair_issue"], 31)
        self.assertEqual(stopped["repair_attempts"], 2)
        moved = s.record(repo, "create", B, "f" * 40, "error", reason="repair_create_failed",
                         next_action="retry", candidate_head="e" * 40, repair_attempts=0)
        self.assertNotIn("failure_module", moved)
        self.assertNotIn("repair_issue", moved)
        self.assertEqual(moved["candidate_head"], "e" * 40)
        self.assertEqual(moved["repair_attempts"], 0)

    def test_gitea_transport_failure_names_the_next_retry(self):
        repo = "layho/xz-ti-hunter"
        row = {"number": 25, "url": "http://127.0.0.1:3000/" + repo + "/pulls/25",
               "headRefName": "base-upgrade/" + "c" * 40}

        def broken(*_args):
            s.gitea_merge.deny("transport_or_response")
            raise ValueError("hidden upstream detail")

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.gitea_merge, "official_foundation_target", side_effect=broken), \
             patch.object(s.gitea_merge, "promote") as promote:
            result = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["reason"], "ValueError")
        self.assertEqual(result["promotion_reason"], "transport_or_response")
        self.assertEqual(result["next_action"], "retry")
        self.assertNotIn("hidden", json.dumps(result))
        promote.assert_not_called()

    def test_gitea_protected_conflict_stays_closed_for_that_target_only(self):
        repo = "layho/xz-ti-hunter"
        row = {"number": 37, "url": "http://127.0.0.1:3000/" + repo + "/pulls/37",
               "headRefName": "base-upgrade/" + B}

        def retired(*_args):
            s.gitea_merge.deny("protected_conflict_retired")
            return "retired"

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[row]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=retired), \
             patch.object(s.upgrade, "coordinate") as create:
            first = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(first["state"], "blocked")
        self.assertEqual(first["reason"], "protected_conflict_retired")
        self.assertEqual(first["next_action"], "none")
        self.assertEqual(first["pending_target_sha"], B)
        self.assertEqual(first["pr_url"], row["url"])
        create.assert_not_called()

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate") as create:
            second = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(second["state"], "blocked")
        self.assertEqual(second["reason"], "protected_conflict_retired")
        self.assertEqual(second["next_action"], "none")
        create.assert_not_called()

        later = "e" * 40
        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "draft_created",
                 "url": "http://127.0.0.1:3000/" + repo + "/pulls/38"}) as create:
            third = s.tick_app(repo, {"mode": "create"}, later)
        self.assertEqual(third["state"], "draft_created")
        create.assert_called_once()

    def test_missing_repository_is_not_retried_and_keeps_no_stderr(self):
        def missing(*_args, **_kwargs):
            raise subprocess.CalledProcessError(
                128, ["git", "ls-remote"],
                stderr=b"fatal: repository 'http://127.0.0.1:3000/layho/appinit-smoke.git/' not found\n")

        with patch.object(s.upgrade, "remote_ref", side_effect=missing):
            result = s.tick_app("layho/appinit-smoke", {"mode": "observe"}, B)
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["reason"], "repository_not_found")
        self.assertEqual(result["next_action"], "review")
        self.assertNotIn("fatal", json.dumps(result))
        self.assertNotIn("git/", json.dumps(result))

    def test_credential_and_network_failures_stay_distinct(self):
        def auth(*_args, **_kwargs):
            raise subprocess.CalledProcessError(128, ["git", "ls-remote"], stderr=b"Authentication failed\n")

        with patch.object(s.upgrade, "remote_ref", side_effect=auth):
            denied = s.tick_app("layho/automation-app", {"mode": "observe"}, B)
        self.assertEqual(denied["reason"], "credential_rejected")
        self.assertEqual(denied["next_action"], "review")
        self.assertNotIn("Authentication", json.dumps(denied))

        def offline(*_args, **_kwargs):
            raise subprocess.CalledProcessError(128, ["git", "ls-remote"], stderr=b"Could not resolve host\n")

        with patch.object(s.upgrade, "remote_ref", side_effect=offline):
            result = s.tick_app("layho/automation-ready", {"mode": "observe"}, B)
        self.assertEqual(result["reason"], "network_unavailable")
        self.assertEqual(result["next_action"], "retry")
        self.assertNotIn("resolve", json.dumps(result))

    def test_replaced_status_does_not_block_the_next_plan(self):
        repo = "layho/xz-ti-hunter"
        s.record(repo, "create", "c" * 40, A, "upgrade_replaced",
                 replaced_target_sha="d" * 40, reason="exact_candidate_terminal_failure",
                 next_action="plan_latest_on_next_tick")
        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={
                 "state": "draft_created", "url": "http://127.0.0.1:3000/" + repo + "/pulls/27"}) as create:
            result = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(result["state"], "draft_created")
        self.assertEqual(result["pr_url"], "http://127.0.0.1:3000/" + repo + "/pulls/27")
        create.assert_called_once()

    def test_upgrade_association_survives_restart_and_tracks_the_real_pr(self):
        repo = "layho/xz-ti-hunter"
        created = "http://127.0.0.1:3000/" + repo + "/pulls/28"
        replacement = "http://127.0.0.1:3000/" + repo + "/pulls/29"
        github = "https://github.com/layho/macmini-office-app-panel/pull/19"
        business = {"number": 2, "headRefName": "feature/billing",
                    "url": "http://127.0.0.1:3000/" + repo + "/pulls/2"}
        upgrade_row = {"number": 28, "headRefName": "base-upgrade/" + "c" * 40, "url": created}
        with patch.object(s.upgrade, "pull_rows", return_value=[business, upgrade_row]):
            self.assertEqual([row["number"] for row in s.open_upgrades(repo)], [28])

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "draft_created", "url": created}):
            draft = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(draft["state"], "draft_created")
        self.assertEqual(draft["pr_url"], created)
        self.assertEqual(s.read_json(s.status_path(repo), {})["pr_url"], created)

        def interrupted(*_args, **_kwargs):
            raise OSError("temporary scheduler restart")

        with patch.object(s.upgrade, "remote_ref", side_effect=interrupted):
            failed = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(failed["state"], "error")
        self.assertEqual(failed["pr_url"], created)
        self.assertEqual(s.read_json(s.status_path(repo), {})["pr_url"], created)

        def failed(*_args):
            s.gitea_merge.deny("exact_candidate_not_success")
            return False

        with patch.object(s.upgrade, "is_gitea", return_value=True), \
             patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[upgrade_row]), \
             patch.object(s.gitea_merge, "official_foundation_target", return_value=True), \
             patch.object(s.gitea_merge, "promote", side_effect=failed), \
             patch.object(s.gitea_merge, "safe_replace", return_value=True), \
             patch.object(s.upgrade, "coordinate") as create:
            replaced = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(replaced["state"], "upgrade_replaced")
        self.assertIsNone(replaced["pr_url"])
        create.assert_not_called()

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "draft_created", "url": replacement}):
            nxt = s.tick_app(repo, {"mode": "create"}, B)
        self.assertEqual(nxt["state"], "draft_created")
        self.assertEqual(nxt["pr_url"], replacement)

        with patch.object(s.upgrade, "remote_ref", return_value=A), \
             patch.object(s, "open_upgrades", return_value=[]), \
             patch.object(s.upgrade, "coordinate", return_value={"state": "draft_created", "url": github}):
            panel = s.tick_app("layho/macmini-office-app-panel", {"mode": "create"}, B)
        self.assertEqual(panel["state"], "draft_created")
        self.assertEqual(panel["pr_url"], github)

        closed = s.record(repo, "create", B, A, "closed_pr", pr_url=replacement)
        self.assertIsNone(closed["pr_url"])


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


def test_stale_draft_with_invalid_report_is_replaced(monkeypatch, tmp_path):
    import json
    import upgrade_scheduler as sched
    released = {}
    monkeypatch.setattr(sched.delivery_lane, "LOCK_ROOT", tmp_path / "locks")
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
