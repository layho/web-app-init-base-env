"""Safety regression for Panel foundation upgrade promotion; no network."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import upgrade_auto_merge as m

BASE = "a" * 40
HEAD = "b" * 40
TARGET = "c" * 40
MERGE = "d" * 40
REPO = "layho/macmini-office-app-panel"
CHANGES = [{"path": "frontend/src/ProjectInfoPage.tsx", "action": "replace"}]


def fixture():
    report = {"schema": 1, "app_sha": BASE, "blocked": False,
              "target": {"repository": m.upgrade.FOUNDATION, "sha": TARGET},
              "changes": CHANGES}
    pr = {"state": "open", "draft": True, "merged": False, "number": 9,
          "user": {"login": "layho"}, "author_association": "OWNER",
          "mergeable": True, "mergeable_state": "clean", "node_id": "PR_12345",
          "body": "Foundation upgrade from verified official main.\n\n" + json.dumps(report),
          "head": {"sha": HEAD, "ref": "base-upgrade/" + TARGET,
                   "repo": {"full_name": REPO}},
          "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}}}
    files = [{"filename": f, "status": "modified"} for f in
             [".app-init.json", "frontend/src/ProjectInfoPage.tsx", "app/project_info.json"]]
    status = [{"context": m.CONTEXT, "state": "success",
               "creator": {"login": m.OWNER},
               "description": f"base={BASE} merge={MERGE} passed"}]
    def api(path, **kwargs):
        if path.endswith("/pulls/9"):
            return pr
        if path.endswith("/pulls/9/files"):
            return files
        if path.endswith("/commits/" + HEAD + "/statuses"):
            return status
        if path.endswith("/git/commits/" + HEAD):
            return {"parents": [{"sha": BASE}]}
        if path.endswith("/git/commits/" + MERGE):
            return {"parents": [{"sha": BASE}, {"sha": HEAD}]}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": BASE}}
        if path.endswith("/pulls/9/merge"):
            return {"merged": True}
        raise AssertionError(path)
    return pr, files, status, api


class PromotionTests(unittest.TestCase):
    def test_exact_mac_ci_and_scope(self):
        _, _, _, api = fixture()
        with patch.object(m, "api", side_effect=api):
            self.assertEqual(m.promotion_gate(REPO, 9, BASE, TARGET), HEAD)
            self.assertIsNone(m.promotion_gate("example/app", 9, BASE, TARGET))

    def test_modified_base_or_failing_test_blocks(self):
        pr, files, statuses, api = fixture()
        with patch.object(m, "api", side_effect=api):
            pr["base"]["sha"] = "e" * 40
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))
            pr["base"]["sha"] = BASE
            statuses[0]["state"] = "failure"
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))
            statuses[0]["state"] = "success"
            statuses[0]["description"] = f"base={BASE} merge={'f'*40} passed"
            # Tested merge must be fetchable and prove exact parent pair.
            with self.assertRaises(AssertionError):
                m.promotion_gate(REPO, 9, BASE, TARGET)

    def test_unplanned_business_file_blocks(self):
        pr, files, statuses, api = fixture()
        with patch.object(m, "api", side_effect=api):
            files.append({"filename": "app/business.py", "status": "modified"})
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))
            files.pop()
            pr["body"] = pr["body"].replace('"blocked": false', '"blocked": true')
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))

    def test_manually_modified_generated_branch_blocks(self):
        pr, _, _, api = fixture()
        def altered(path, **kw):
            if path.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": "f" * 40}]}
            return api(path, **kw)
        with patch.object(m, "api", side_effect=altered):
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))

    def test_missing_status_blocks_ready_or_draft(self):
        pr, _, statuses, api = fixture()
        with patch.object(m, "api", side_effect=api):
            pr["draft"] = False
            self.assertEqual(m.promotion_gate(REPO, 9, BASE, TARGET), HEAD)
            statuses.clear()
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))
            pr["draft"] = True
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))

    def test_promote_rechecks_gate_then_merges_exact_head(self):
        pr, _, _, api = fixture()
        calls = []
        def monitored(path, **kw):
            calls.append((path, kw))
            return api(path, **kw)
        with patch.object(m, "api", side_effect=monitored), \
             patch.object(m.upgrade, "remote_ref", return_value=TARGET), \
             patch.object(m, "graphql_ready", side_effect=lambda node: pr.update(draft=False) or True):
            self.assertEqual(m.promote(REPO, {"number": 9}, BASE, TARGET), "published")
        merges = [item for item in calls if item[0].endswith("/merge")]
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0][1]["method"], "PUT")
        self.assertEqual(merges[0][1]["payload"], {"merge_method": "merge", "sha": HEAD})
        self.assertNotIn("force", merges[0][1]["payload"])
        self.assertEqual(m.last_reason, "merged")

    def test_official_target_current_or_verified_ancestor(self):
        with patch.object(m.upgrade, "remote_ref", return_value=TARGET):
            self.assertTrue(m.official_foundation_target(TARGET))
        latest = "e" * 40
        with patch.object(m.upgrade, "remote_ref", return_value=latest), \
             patch.object(m, "api", return_value={
                 "status": "ahead", "merge_base_commit": {"sha": TARGET}}) as remote:
            self.assertTrue(m.official_foundation_target(TARGET))
            self.assertIn("/compare/" + TARGET + "..." + latest, remote.call_args.args[0])
        with patch.object(m.upgrade, "remote_ref", return_value=latest), \
             patch.object(m, "api", return_value={
                 "status": "diverged", "merge_base_commit": {"sha": "f" * 40}}):
            self.assertFalse(m.official_foundation_target(TARGET))
        with patch.object(m.upgrade, "remote_ref", return_value=latest), \
             patch.object(m, "api", side_effect=ValueError("offline")):
            with self.assertRaises(ValueError):
                m.official_foundation_target(TARGET)

    def test_stale_ancestor_pr_merges_with_exact_macci_evidence(self):
        pr, _, _, api = fixture()
        latest = "e" * 40
        def source_api(path, **kwargs):
            if "/compare/" in path:
                return {"status": "ahead", "merge_base_commit": {"sha": TARGET}}
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=source_api), \
             patch.object(m.upgrade, "remote_ref", return_value=latest), \
             patch.object(m, "graphql_ready", side_effect=lambda node: pr.update(draft=False) or True):
            self.assertTrue(m.promote(REPO, {"number": 9}, BASE, TARGET))

    def test_already_ready_pr_recovers_after_interrupted_merge(self):
        pr, _, _, api = fixture()
        pr["draft"] = False
        with patch.object(m, "api", side_effect=api), \
             patch.object(m.upgrade, "remote_ref", return_value=TARGET), \
             patch.object(m, "graphql_ready") as graphql:
            self.assertTrue(m.promote(REPO, {"number": 9}, BASE, TARGET))
            graphql.assert_not_called()

    def test_diagnostic_identifies_failed_macci_and_graphql(self):
        pr, _, statuses, api = fixture()
        with patch.object(m, "api", side_effect=api), patch.object(m.upgrade,"remote_ref",return_value=TARGET):
            statuses[0]["state"]="failure"
            self.assertFalse(m.promote(REPO,{"number":9},BASE,TARGET))
            self.assertEqual(m.last_reason,"macci_not_success_or_untrusted")
            statuses[0]["state"]="success"
            with patch.object(m,"graphql_ready",return_value=False):
                self.assertFalse(m.promote(REPO,{"number":9},BASE,TARGET))
                self.assertEqual(m.last_reason,"graphql_ready_failed")

    def test_changed_source_never_marks_ready(self):
        _, _, _, api = fixture()
        with patch.object(m, "api", side_effect=api), \
             patch.object(m, "official_foundation_target", return_value=False), \
             patch.object(m, "graphql_ready") as ready:
            self.assertFalse(m.promote(REPO, {"number": 9}, BASE, TARGET))
            ready.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class AdmissionTests(unittest.TestCase):
    def test_admission_gate_passes_without_macci_receipt_but_promotion_does_not(self):
        pr, files, status, api = fixture()

        def no_status_api(path, **kwargs):
            if path.endswith("/commits/" + HEAD + "/statuses"):
                return []
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=no_status_api):
            self.assertEqual(m.admission_gate(REPO, 9, BASE, TARGET), HEAD)
            m.deny("not_checked")
            self.assertIsNone(m.promotion_gate(REPO, 9, BASE, TARGET))
            self.assertEqual(m.last_reason, "macci_not_success_or_untrusted")

    def test_admit_marks_ready_once_fully_validated(self):
        pr, files, status, api = fixture()
        with patch.object(m, "api", side_effect=api), \
             patch.object(m, "graphql_ready", return_value=True) as ready:
            self.assertTrue(m.admit(REPO, {"number": 9}, BASE, TARGET))
            ready.assert_called_once_with("PR_12345")
            self.assertEqual(m.last_reason, "admitted")

    def test_admit_keeps_ready_pr_without_extra_writes(self):
        pr, files, status, api = fixture()
        ready_pr = {**pr, "draft": False}

        def ready_api(path, **kwargs):
            if path.endswith("/pulls/9"):
                return ready_pr
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=ready_api), \
             patch.object(m, "graphql_ready") as graphql:
            self.assertTrue(m.admit(REPO, {"number": 9}, BASE, TARGET))
            graphql.assert_not_called()

    def test_admit_rejects_human_commit(self):
        pr, files, status, api = fixture()

        def human_api(path, **kwargs):
            if path.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": BASE}, {"sha": "e" * 40}]}
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=human_api):
            self.assertFalse(m.admit(REPO, {"number": 9}, BASE, TARGET))
            self.assertEqual(m.last_reason, "source_parent_mismatch")

    def test_safe_replace_closes_untested_scheduler_draft(self):
        pr, files, status, api = fixture()
        calls = []

        def replace_api(path, **kwargs):
            calls.append((path, kwargs.get("method")))
            if path.endswith("/commits/" + HEAD + "/statuses"):
                return []
            if path.endswith("/pulls/9") and kwargs.get("method") == "PATCH":
                return {"state": "closed"}
            if path.endswith("/issues/9/comments"):
                return {}
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=replace_api):
            self.assertTrue(m.safe_replace(REPO, {"number": 9}, BASE, "f" * 40, "stale"))
            self.assertIn(("/repos/" + REPO + "/issues/9/comments", "POST"), calls)
            self.assertIn(("/repos/" + REPO + "/pulls/9", "PATCH"), calls)
            self.assertEqual(m.last_reason, "replaced")

    def test_safe_replace_never_closes_tested_or_ready_pr(self):
        pr, files, status, api = fixture()
        with patch.object(m, "api", side_effect=api):
            self.assertFalse(m.safe_replace(REPO, {"number": 9}, BASE, "f" * 40, "stale"))
            self.assertEqual(m.last_reason, "tested_or_in_flight")
        ready_pr = {**pr, "draft": False}

        def ready_api(path, **kwargs):
            if path.endswith("/pulls/9"):
                return ready_pr
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=ready_api):
            self.assertFalse(m.safe_replace(REPO, {"number": 9}, BASE, "f" * 40, "stale"))
            self.assertEqual(m.last_reason, "not_replacable_draft")

    def test_safe_replace_keeps_current_target(self):
        pr, files, status, api = fixture()
        with patch.object(m, "api", side_effect=api):
            self.assertFalse(m.safe_replace(REPO, {"number": 9}, BASE, TARGET, "stale"))
            self.assertEqual(m.last_reason, "not_a_stale_target")

    def test_safe_replace_closes_terminal_failure_of_older_target(self):
        pr, files, status, api = fixture()
        failed = [{"context": m.CONTEXT, "state": "failure",
                   "creator": {"login": m.OWNER},
                   "description": f"base={BASE} merge={MERGE} pytest-failed"}]
        calls = []

        def replace_api(path, **kwargs):
            calls.append((path, kwargs.get("method")))
            if path.endswith("/commits/" + HEAD + "/statuses"):
                return failed
            if path.endswith("/pulls/9") and kwargs.get("method") == "PATCH":
                return {"state": "closed"}
            if path.endswith("/issues/9/comments"):
                return {}
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=replace_api):
            self.assertTrue(m.safe_replace(REPO, {"number": 9}, BASE, "f" * 40, "failed-and-stale"))
            self.assertIn(("/repos/" + REPO + "/pulls/9", "PATCH"), calls)
            self.assertEqual(m.last_reason, "replaced")

    def test_safe_replace_keeps_pending_test(self):
        pr, files, status, api = fixture()
        pending = [{"context": m.CONTEXT, "state": "pending",
                    "creator": {"login": m.OWNER},
                    "description": f"base={BASE} merge=unknown pending"}]

        def pending_api(path, **kwargs):
            if path.endswith("/commits/" + HEAD + "/statuses"):
                return pending
            return api(path, **kwargs)
        with patch.object(m, "api", side_effect=pending_api):
            self.assertFalse(m.safe_replace(REPO, {"number": 9}, BASE, "f" * 40, "stale"))
            self.assertEqual(m.last_reason, "tested_or_in_flight")


class CompareBoundedTests(unittest.TestCase):
    def test_compare_uses_a_truncated_commit_list(self):
        import upgrade_auto_merge as am
        seen = {}

        def fake_api(path, **kwargs):
            seen["path"] = path
            return {"status": "ahead", "merge_base_commit": {"sha": "a" * 40}}

        original_api = am.api
        am.api = fake_api
        original_remote = am.upgrade.remote_ref
        am.upgrade.remote_ref = lambda *args, **kwargs: "b" * 40
        try:
            self.assertTrue(am.official_foundation_target("a" * 40))
        finally:
            am.api = original_api
            am.upgrade.remote_ref = original_remote
        self.assertIn("?per_page=", seen["path"])
        self.assertTrue(seen["path"].endswith("?per_page=1"))

    def test_compare_endpoint_validation_accepts_the_bounded_query(self):
        import upgrade_auto_merge as am
        with self.assertRaises(ValueError):
            am.api("/repos/a/b/compare/" + "a" * 40 + "..." + "b" * 40 + "?per_page=200")
        with self.assertRaises(ValueError):
            am.api("/repos/a/b/compare/" + "a" * 40 + "..." + "b" * 40 + "?evil=1")


class BoundedResponseTests(unittest.TestCase):
    def test_pull_file_lists_get_a_bounded_higher_cap(self):
        import upgrade_auto_merge as am
        self.assertEqual(am.MAX_RESPONSE, 1024 * 1024)
        self.assertGreater(am.FILES_RESPONSE, am.MAX_RESPONSE)
        # Only the exact files endpoint gets the wider cap.
        import re
        pattern = r"/pulls/[1-9][0-9]*/files$"
        self.assertTrue(re.search(pattern, "/repos/a/b/pulls/17/files"))
        self.assertFalse(re.search(pattern, "/repos/a/b/pulls/17"))
        self.assertFalse(re.search(pattern, "/repos/a/b/compare/" + "a" * 40 + "..." + "b" * 40))
