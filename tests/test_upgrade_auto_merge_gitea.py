"""Gitea upgrade promotion and replacement. No network and no real merge."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(SOURCE))
import upgrade_auto_merge_gitea as gitea
import upgrade_pr as upgrade
sys.path.remove(str(SOURCE))

REPO = "layho/xz-ti-hunter"
APP = "a" * 40
OLD = "c" * 40
LATEST = "b" * 40
HEAD = "d" * 40
TREE = "e" * 40


def report(target=OLD):
    body = {"schema": 1, "blocked": False, "app_sha": APP,
            "target": {"sha": target, "repository": upgrade.FOUNDATION},
            "changes": [{"action": "replace", "path": "app/main.py"}]}
    return "Foundation upgrade\n\n" + json.dumps(body)


def pull(target=OLD, *, draft=True, title=None, mergeable=True):
    return {
        "state": "open", "merged": False, "draft": draft, "mergeable": mergeable,
        "number": 25, "title": title or ("WIP: chore: upgrade foundation"),
        "body": report(target),
        "head": {"sha": HEAD, "ref": "base-upgrade/" + target, "repo": {"full_name": REPO}},
        "base": {"sha": APP, "ref": "main", "repo": {"full_name": REPO}},
    }


class GiteaRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def api(self, responses):
        def fake(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare, _, _query = path.partition("?")
            if ("/statuses" in bare or bare.endswith("/files")) and not path.endswith("page=1"):
                return []
            for suffix, value in responses:
                if bare.endswith(suffix) or bare == suffix:
                    if callable(value):
                        return value(method, payload)
                    return value
            raise AssertionError(path)
        return fake

    def test_compare_accepts_only_an_ancestor_of_official_main(self):
        proved = {"total_commits": 0, "merge_base_commit": {"sha": OLD}}
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", return_value=proved) as compare:
            self.assertTrue(gitea.official_foundation_target(OLD))
            compare.assert_called_once()
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", return_value={"total_commits": 0, "merge_base_commit": {"sha": "9" * 40}}):
            self.assertFalse(gitea.official_foundation_target(OLD))
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", return_value={"total_commits": 0, "merge_base_commit": None}):
            self.assertFalse(gitea.official_foundation_target(OLD))
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", return_value={"total_commits": 4}):
            self.assertFalse(gitea.official_foundation_target(OLD))
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST):
            self.assertTrue(gitea.official_foundation_target(LATEST))
        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", return_value={}), \
             self.assertRaises(ValueError):
            gitea.official_foundation_target(OLD)

        def chain(repo, path, method="GET", payload=None):
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0}
            if path == "/git/commits/" + LATEST:
                return {"parents": [{"sha": "1" * 40}]}
            if path == "/git/commits/" + ("1" * 40):
                return {"parents": [{"sha": OLD}]}
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=chain):
            self.assertTrue(gitea.official_foundation_target(OLD))

        def unrelated(repo, path, method="GET", payload=None):
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0}
            if path == "/git/commits/" + LATEST:
                return {"parents": []}
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=unrelated):
            self.assertFalse(gitea.official_foundation_target(OLD))

        def capped(repo, path, method="GET", payload=None):
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0}
            if path == "/git/commits/" + LATEST:
                return {"parents": [{"sha": OLD}]}
            raise AssertionError(path)

        with patch.object(gitea, "_ANCESTOR_WALK", 1), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=capped):
            self.assertFalse(gitea.official_foundation_target(OLD))

    def test_failed_stale_draft_with_changed_files_is_closed(self):
        def closed(method, _payload):
            return {"state": "closed"} if method == "PATCH" else pull()

        responses = (
            ("/pulls/25/files", [{"filename": "app/main.py", "status": "changed"},
                                 {"filename": ".app-init.json", "status": "changed"}]),
            ("/pulls/25", closed),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/statuses", [{"context": gitea.CONTEXT, "status": "failure",
                            "description": "run=461 job=exact-candidate head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)}]),
            ("/issues/25/comments", {}),
        )
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=self.api(responses)):
            self.assertTrue(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "failed"))
        self.assertEqual(gitea.last_reason, "replaced")
        self.assertIn(("PATCH", "/pulls/25"), self.calls)
        self.assertNotIn(("POST", "/pulls/25/merge"), self.calls)

    def test_human_parent_ready_pr_success_and_delete_are_kept(self):
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", return_value=pull(draft=False)):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "stale"))
            self.assertEqual(gitea.last_reason, "not_replacable_draft")
        human = self.api((
            ("/pulls/25", pull()),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}, {"sha": "9" * 40}]}),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=human):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "stale"))
            self.assertEqual(gitea.last_reason, "human_commit_present")
        deleted = self.api((
            ("/pulls/25", pull()),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/files", [{"filename": "app/main.py", "status": "deleted"}]),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=deleted):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "stale"))
            self.assertEqual(gitea.last_reason, "file_scope_not_auto")
        success = self.api((
            ("/pulls/25", pull()),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/files", [{"filename": "app/main.py", "status": "changed"}]),
            ("/statuses", [{"context": gitea.CONTEXT, "status": "success"}]),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=success):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "stale"))
            self.assertEqual(gitea.last_reason, "tested_or_in_flight")

    def test_newest_exact_row_decides_promote_and_replace(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        failed_after_success = [
            {"id": 2, "context": gitea.CONTEXT, "status": "failure", "description": receipt},
            {"id": 1, "context": gitea.CONTEXT, "status": "success", "description": receipt},
        ]
        kept = [
            {"id": 4, "context": gitea.CONTEXT, "status": "cancelled"},
            {"id": 3, "context": gitea.CONTEXT, "status": "failure", "description": receipt},
        ]
        def closed(method, _payload):
            return {"state": "closed"} if method == "PATCH" else pull()

        newer_failure = self.api((
            ("/pulls/25", closed),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/files", [{"filename": "app/main.py", "status": "changed"}]),
            ("/statuses", failed_after_success),
            ("/issues/25/comments", {}),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=newer_failure):
            self.assertTrue(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "failed"))
        self.assertEqual(gitea.last_reason, "replaced")
        cancelled = self.api((
            ("/pulls/25", pull()),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/files", [{"filename": "app/main.py", "status": "changed"}]),
            ("/statuses", kept),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=cancelled):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "failed"))
        self.assertEqual(gitea.last_reason, "tested_or_in_flight")

        writes = []

        def endpoint(repo, path, method="GET", payload=None):
            writes.append(method)
            bare = path.split("?", 1)[0]
            if ("/statuses" in bare or bare.endswith("/files")) and not path.endswith("page=1"):
                return []
            if bare.endswith("/statuses"):
                return failed_after_success
            if path.endswith("/pulls/25"):
                return pull()
            if path.endswith("/branches/main"):
                return {"commit": {"id": APP}}
            if path.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                return [{"filename": "app/main.py", "status": "changed"},
                        {"filename": ".app-init.json", "status": "changed"}]
            if "/compare/" in path:
                return {"total_commits": 0, "merge_base_commit": {"sha": OLD}}
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=endpoint):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "exact_candidate_not_success")
        self.assertNotIn("POST", writes)
        self.assertNotIn("PATCH", writes)

    def test_truncated_status_page_does_not_close_the_draft(self):
        def pages(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                if not path.endswith("page=1"):
                    return []
                return [{"filename": "app/main.py", "status": "changed"}]
            if "/statuses" in bare:
                page = int(path.rsplit("page=", 1)[-1])
                return [{"id": page * 100 + offset, "context": "delivery-ci / publish (pull_request)",
                         "status": "success"} for offset in range(50)]
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=pages):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "missing"))
        self.assertEqual(gitea.last_reason, "status_response_invalid")
        self.assertFalse(any(method == "PATCH" for method, path in self.calls))

    def test_short_page_cannot_hide_a_later_exact_row(self):
        def fetch_empty(_page):
            return [], 80

        self.assertIsNone(upgrade.complete_pages(fetch_empty))

        def pages(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                if not path.endswith("page=1"):
                    return []
                return [{"filename": "app/main.py", "status": "changed"}]
            if "/statuses" in bare:
                page = int(path.rsplit("page=", 1)[-1])
                if page < 3:
                    return [{"id": page * 100 + offset, "context": "delivery-ci / publish (pull_request)",
                             "status": "success"} for offset in range(30)]
                if page == 3:
                    return [{"id": 9, "context": gitea.CONTEXT, "status": "success",
                             "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=pages):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "hidden"))
        self.assertEqual(gitea.last_reason, "tested_or_in_flight")
        self.assertTrue(any(path.endswith("page=3") for _method, path in self.calls))
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

    def test_status_that_changes_before_close_is_kept(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        reads = iter((
            [{"id": 1, "context": gitea.CONTEXT, "status": "failure", "description": receipt}],
            [{"id": 2, "context": gitea.CONTEXT, "status": "success", "description": receipt}],
        ))

        def pages(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                if not path.endswith("page=1"):
                    return []
                return [{"filename": "app/main.py", "status": "changed"}]
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return next(reads)
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=pages):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "changed"))
        self.assertEqual(gitea.last_reason, "status_changed")
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

    def test_change_during_status_read_is_not_closed(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        pulls = iter((pull(), pull(draft=False)))
        parents = iter((
            {"parents": [{"sha": APP}]},
            {"parents": [{"sha": APP}, {"sha": "9" * 40}]},
        ))

        def ready(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if method == "PATCH":
                return {"state": "closed"}
            if bare.endswith("/pulls/25"):
                return next(pulls)
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                if path.endswith("page=1"):
                    return [{"filename": "app/main.py", "status": "changed"}]
                return []
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return [{"id": 1, "context": gitea.CONTEXT, "status": "failure", "description": receipt}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=ready):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "ready"))
        self.assertEqual(gitea.last_reason, "not_replacable_draft")
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

        self.calls.clear()

        def human(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if method == "PATCH":
                return {"state": "closed"}
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return next(parents)
            if bare.endswith("/files"):
                if path.endswith("page=1"):
                    return [{"filename": "app/main.py", "status": "changed"}]
                return []
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return [{"id": 1, "context": gitea.CONTEXT, "status": "failure", "description": receipt}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=human):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "human"))
        self.assertEqual(gitea.last_reason, "human_commit_present")
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

    def test_second_file_page_is_part_of_the_scope_decision(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)

        def unsafe(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                page = int(path.rsplit("page=", 1)[-1])
                if page == 1:
                    return [{"id": 1, "filename": "app/main.py", "status": "changed"}]
                if page == 2:
                    return [{"id": 2, "filename": "deploy/secret.py", "status": "deleted"}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=unsafe):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "hidden-delete"))
        self.assertEqual(gitea.last_reason, "file_scope_not_auto")
        self.assertTrue(any("/files" in path and path.endswith("page=3") for _method, path in self.calls))
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

        self.calls.clear()

        def spanned(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return {"state": "closed"} if method == "PATCH" else pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                page = int(path.rsplit("page=", 1)[-1])
                if page == 1:
                    return [{"id": 1, "filename": "app/main.py", "status": "changed"}]
                if page == 2:
                    return [{"id": 2, "filename": "app/api.py", "status": "added"}]
                return []
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return [{"id": 9, "context": gitea.CONTEXT, "status": "failure", "description": receipt}]
                return []
            if bare.endswith("/issues/25/comments"):
                return {}
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=spanned):
            self.assertTrue(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "failed"))
        self.assertEqual(gitea.last_reason, "replaced")
        self.assertTrue(any("/files" in path and path.endswith("page=2") for method, path in self.calls if method == "GET"))
        self.assertIn(("PATCH", "/pulls/25"), self.calls)
        self.assertNotIn(("POST", "/pulls/25/merge"), self.calls)

        self.calls.clear()

        def hidden(repo, path, method="GET", payload=None):
            self.calls.append((method, path, payload))
            bare = path.split("?", 1)[0]
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0, "merge_base_commit": {"sha": OLD}}
            if method == "PATCH":
                return {"title": payload.get("title")}
            if path.endswith("/merge"):
                return {"merged": True}
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/branches/main"):
                return {"commit": {"id": APP}}
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                page = int(path.rsplit("page=", 1)[-1])
                if page == 1:
                    return [{"id": 1, "filename": ".app-init.json", "status": "changed"},
                            {"id": 2, "filename": "app/main.py", "status": "changed"}]
                if page == 2:
                    return [{"id": 3, "filename": "notes.md", "status": "added"}]
                return []
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return [{"id": 9, "context": gitea.CONTEXT, "status": "success",
                             "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=hidden):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "file_scope_mismatch")
        self.assertTrue(any("/files" in path and path.endswith("page=2") for _method, path, _payload in self.calls))
        self.assertFalse(any(method == "POST" for method, _path, _payload in self.calls))

    def test_file_rows_without_ids_are_still_paged(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)

        def spanned(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return {"state": "closed"} if method == "PATCH" else pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                page = int(path.rsplit("page=", 1)[-1])
                if page == 1:
                    return [{"filename": "app/main.py", "status": "changed"}]
                if page == 2:
                    return [{"filename": "app/api.py", "status": "added"}]
                return []
            if "/statuses" in bare:
                if path.endswith("page=1"):
                    return [{"id": 9, "context": gitea.CONTEXT, "status": "failure", "description": receipt}]
                return []
            if bare.endswith("/issues/25/comments"):
                return {}
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=spanned):
            self.assertTrue(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "failed"))
        self.assertEqual(gitea.last_reason, "replaced")
        self.assertTrue(any("/files" in path and path.endswith("page=3") for method, path in self.calls if method == "GET"))
        self.assertIn(("PATCH", "/pulls/25"), self.calls)

        self.calls.clear()

        def deleted(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                page = int(path.rsplit("page=", 1)[-1])
                if page == 1:
                    return [{"filename": "app/main.py", "status": "changed"}]
                if page == 2:
                    return [{"filename": "deploy/secret.py", "status": "deleted"}]
                return []
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=deleted):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "hidden-delete"))
        self.assertEqual(gitea.last_reason, "file_scope_not_auto")
        self.assertTrue(any("/files" in path and path.endswith("page=3") for _method, path in self.calls))
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

        self.calls.clear()

        def repeated(repo, path, method="GET", payload=None):
            self.calls.append((method, path))
            bare = path.split("?", 1)[0]
            if bare.endswith("/pulls/25"):
                return pull()
            if bare.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                return [{"filename": "app/main.py", "status": "changed"}]
            raise AssertionError(path)

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "api", side_effect=repeated):
            self.assertFalse(gitea.safe_replace(REPO, {"number": 25}, APP, LATEST, "repeated-page"))
        self.assertEqual(gitea.last_reason, "file_scope_not_auto")
        self.assertFalse(any(method == "PATCH" for method, _path in self.calls))

    def test_promote_merges_only_a_tested_mergeable_ancestor(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        ready = {"done": False}
        def endpoint(repo, path, method="GET", payload=None):
            self.calls.append((method, path, payload))
            bare = path.split("?", 1)[0]
            if ("/statuses" in bare or bare.endswith("/files")) and not path.endswith("page=1"):
                return []
            if path.endswith("/merge"):
                self.assertEqual(payload["head_commit_id"], HEAD)
                self.assertIs(payload["delete_branch_after_merge"], False)
                self.assertNotIn("force", payload)
                return {"merged": True}
            if method == "PATCH":
                self.assertNotIn("WIP", payload["title"])
                self.assertIs(payload.get("draft"), False)
                ready["done"] = True
                return {"title": payload["title"], "draft": False}
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0, "merge_base_commit": {"sha": OLD}}
            if path.endswith("/branches/main"):
                return {"commit": {"id": APP}}
            if path.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                return [{"filename": ".app-init.json", "status": "changed"},
                        {"filename": "app/main.py", "status": "changed"},
                        {"filename": "app/project_info.json", "status": "added"}]
            if bare.endswith("/statuses"):
                return [{"context": gitea.CONTEXT, "status": "success", "description": receipt}]
            if path.endswith("/pulls/25"):
                if ready["done"]:
                    return pull(draft=False, title="chore: upgrade foundation", mergeable=True)
                return pull()
            raise AssertionError(path)
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=endpoint):
            self.assertEqual(gitea.promote(REPO, {"number": 25}, APP, OLD), "queued")
        self.assertEqual(gitea.last_reason, "queued")
        self.assertFalse(any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in self.calls))

    def test_promote_refuses_conflict_unofficial_target_and_other_repo(self):
        with patch.object(gitea.upgrade, "is_gitea", return_value=False):
            self.assertFalse(gitea.promote("example/app", {"number": 25}, APP, OLD))
            self.assertEqual(gitea.last_reason, "repo_not_approved")
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "official_foundation_target", return_value=False):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
            self.assertEqual(gitea.last_reason, "foundation_target_unverified")
        conflict = self.api((
            ("/compare/" + LATEST + "..." + OLD, {"total_commits": 0, "merge_base_commit": {"sha": OLD}}),
            ("/pulls/25", pull(draft=False, title="chore: upgrade foundation", mergeable=False)),
            ("/branches/main", {"commit": {"id": APP}}),
            ("/git/commits/" + HEAD, {"parents": [{"sha": APP}]}),
            ("/files", [{"filename": ".app-init.json", "status": "changed"},
                        {"filename": "app/main.py", "status": "changed"}]),
            ("/statuses", [{"context": gitea.CONTEXT, "status": "success",
                            "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)}]),
        ))
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=conflict):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "merge_not_ready")
        self.assertFalse(any(call[0] == "POST" and call[1].endswith("/merge") for call in self.calls))
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))

    def _promote_endpoint(self, receipt, pulls, *, merge_result=None, confirm=None):
        if merge_result is None:
            merge_result = {"merged": True}
        posted = {"done": False}

        def endpoint(repo, path, method="GET", payload=None):
            self.calls.append((method, path, payload))
            bare = path.split("?", 1)[0]
            if ("/statuses" in bare or bare.endswith("/files")) and not path.endswith("page=1"):
                return []
            if path.endswith("/merge"):
                posted["done"] = True
                return merge_result
            if method == "PATCH":
                self.assertIs(payload.get("draft"), False)
                self.assertNotIn("WIP", payload.get("title") or "")
                pulls["ready"] = True
                return {"title": payload["title"], "draft": False}
            if path == "/compare/" + LATEST + "..." + OLD:
                return {"total_commits": 0, "merge_base_commit": {"sha": OLD}}
            if path.endswith("/branches/main"):
                return {"commit": {"id": APP}}
            if path.endswith("/git/commits/" + HEAD):
                return {"parents": [{"sha": APP}]}
            if bare.endswith("/files"):
                return [{"filename": ".app-init.json", "status": "changed"},
                        {"filename": "app/main.py", "status": "changed"},
                        {"filename": "app/project_info.json", "status": "added"}]
            if bare.endswith("/statuses"):
                return [{"context": gitea.CONTEXT, "status": "success", "description": receipt}]
            if path.endswith("/pulls/25"):
                if posted["done"] and confirm is not None:
                    return confirm
                if pulls["ready"]:
                    return pulls["after"]
                return pull(mergeable=False)
            raise AssertionError(path)
        return endpoint

    def test_promote_marks_a_clean_gitea_draft_ready_before_trusting_mergeable(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        pulls = {"ready": False, "after": pull(draft=False, title="chore: upgrade foundation", mergeable=True)}
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=self._promote_endpoint(receipt, pulls)):
            self.assertEqual(gitea.promote(REPO, {"number": 25}, APP, OLD), "queued")
        self.assertEqual(gitea.last_reason, "queued")
        self.assertTrue(any(call[0] == "PATCH" and call[2].get("draft") is False for call in self.calls))
        self.assertFalse(any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in self.calls))

    def test_promote_does_not_merge_when_the_draft_stays_conflicted_after_ready(self):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        pulls = {"ready": False, "after": pull(draft=False, title="chore: upgrade foundation", mergeable=False)}
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=self._promote_endpoint(receipt, pulls)):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "merge_not_ready")
        self.assertTrue(any(call[0] == "PATCH" for call in self.calls))
        self.assertFalse(any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in self.calls))

    def _ready_pull(self, **fields):
        row = pull(draft=False, title="chore: upgrade foundation", mergeable=True)
        row.update(fields)
        return row

    def _promote_once(self, merge_result, confirm):
        receipt = "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)
        pulls = {"ready": False, "after": self._ready_pull()}
        self.calls.clear()
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea.upgrade, "remote_ref", return_value=LATEST), \
             patch.object(gitea, "api", side_effect=self._promote_endpoint(
                 receipt, pulls, merge_result=merge_result, confirm=confirm)):
            return gitea.promote(REPO, {"number": 25}, APP, OLD)

    def test_promote_queues_without_posting_a_merge(self):
        self.assertEqual(self._promote_once({}, self._ready_pull()), "queued")
        self.assertEqual(gitea.last_reason, "queued")
        self.assertFalse(any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in self.calls))
        closed = self._ready_pull(state="closed", merged=True)
        self.calls.clear()
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "official_foundation_target", return_value=True), \
             patch.object(gitea, "api", return_value=closed):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "pr_identity_mismatch")

    def test_retargeted_preview_upgrade_stays_queued(self):
        ready = self._ready_pull()
        ready["base"] = {"sha": "9" * 40, "ref": "preview", "repo": {"full_name": REPO}}

        def fake(repo, path, method="GET", payload=None):
            self.calls.append((method, path, payload))
            return ready

        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "official_foundation_target", return_value=True), \
             patch.object(gitea, "api", side_effect=fake):
            self.assertEqual(gitea.promote(REPO, {"number": 25}, APP, OLD), "queued")
        self.assertEqual(gitea.last_reason, "queued")
        self.assertFalse(any(call[0] == "POST" for call in self.calls))

    def test_retargeted_terminal_failure_is_not_left_queued(self):
        ready = self._ready_pull()
        ready["base"] = {"sha": "9" * 40, "ref": "preview", "repo": {"full_name": REPO}}

        def fake(repo, path, method="GET", payload=None):
            self.calls.append((method, path, payload))
            if "/statuses" in path:
                if "page=" in path and not path.endswith("page=1"):
                    return []
                return [{"id": 1, "context": gitea.CONTEXT, "status": "failure",
                         "description": "head=%s base=%s merge=%s" % (HEAD, "9" * 40, "8" * 40)}]
            return ready

        self.calls.clear()
        with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
             patch.object(gitea, "official_foundation_target", return_value=True), \
             patch.object(gitea, "api", side_effect=fake):
            self.assertFalse(gitea.promote(REPO, {"number": 25}, APP, OLD))
        self.assertEqual(gitea.last_reason, "exact_candidate_not_success")
        self.assertFalse(any(call[0] == "POST" for call in self.calls))

    def test_new_app_grant_cannot_revoke_the_hunter_seed(self):
        with tempfile.TemporaryDirectory() as folder:
            token = Path(folder) / "github-token"
            with patch.object(upgrade, "TOKEN_FILE", token), \
                 patch.object(gitea.upgrade, "TOKEN_FILE", token):
                self.assertIn(REPO, gitea.approved_repos())
                self.assertNotIn("example/new-app", gitea.approved_repos())
                upgrade.grant_auto_merge("example/new-app", "gitea")
                self.assertIn("example/new-app", gitea.approved_repos())
                self.assertIn(REPO, gitea.approved_repos())
                auth = token.parent / "auto-merge-authorization.json"
                self.assertEqual(auth.stat().st_mode & 0o077, 0)
                auth.write_text("{")
                auth.chmod(0o600)
                self.assertEqual(gitea.approved_repos(), frozenset({REPO}))
                with self.assertRaises(ValueError):
                    upgrade.grant_auto_merge("example/other-app", "gitea")
                self.assertNotIn("example/other-app", auth.read_text())
                shaped = json.dumps({"schema": 1, "forges": {"github": [], "gitea": "not-a-list"}})
                auth.write_text(shaped)
                auth.chmod(0o600)
                with self.assertRaises(ValueError):
                    upgrade.grant_auto_merge("example/other-app", "gitea")
                self.assertEqual(auth.read_text(), shaped)
                auth.chmod(0o644)
                self.assertEqual(gitea.approved_repos(), frozenset({REPO}))

    def test_preview_tip_requires_the_same_tested_tree(self):
        parent = "1" * 40
        tip = {"sha": LATEST, "commit": {"tree": {"sha": TREE}}, "parents": [{"sha": parent}]}
        same = {"sha": parent, "commit": {"tree": {"sha": TREE}}, "parents": []}
        other = {"sha": parent, "commit": {"tree": {"sha": "2" * 40}}, "parents": []}

        def statuses(path):
            bare = path.split("?", 1)[0]
            if "page=" in path and not path.endswith("page=1"):
                return []
            if bare.endswith("/commits/" + parent + "/statuses"):
                return [{"context": upgrade._EXACT_CONTEXT, "status": "success",
                         "description": "head=%s base=%s merge=%s tree=%s" % (parent, APP, HEAD, TREE)}]
            if bare.endswith("/commits/" + LATEST + "/statuses"):
                return [{"id": 2, "context": upgrade._EXACT_CONTEXT, "status": "failure",
                         "description": "head=%s base=%s merge=%s tree=%s" % (LATEST, APP, HEAD, TREE)},
                        {"id": 1, "context": upgrade._EXACT_CONTEXT, "status": "success",
                         "description": "head=%s base=%s merge=%s tree=%s" % (LATEST, APP, HEAD, TREE)}]
            raise AssertionError(path)

        with patch.object(upgrade, "foundation_api", side_effect=statuses), \
             patch.object(upgrade, "foundation_commit", side_effect=lambda sha: tip if sha == LATEST else same):
            self.assertFalse(upgrade.exact_candidate_receipt(LATEST))
            self.assertTrue(upgrade.exact_candidate_receipt(parent))
            self.assertFalse(upgrade.preview_tip_authorized(LATEST))

        def absent(path):
            bare = path.split("?", 1)[0]
            if "page=" in path and not path.endswith("page=1"):
                return []
            if bare.endswith("/commits/" + parent + "/statuses"):
                return [{"context": upgrade._EXACT_CONTEXT, "status": "success",
                         "description": "head=%s base=%s merge=%s tree=%s" % (parent, APP, HEAD, TREE)}]
            if bare.endswith("/commits/" + LATEST + "/statuses"):
                return []
            raise AssertionError(path)

        with patch.object(upgrade, "foundation_api", side_effect=absent), \
             patch.object(upgrade, "foundation_commit", side_effect=lambda sha: tip if sha == LATEST else same):
            self.assertTrue(upgrade.preview_tip_authorized(LATEST))
        with patch.object(upgrade, "foundation_api", side_effect=absent), \
             patch.object(upgrade, "foundation_commit", side_effect=lambda sha: tip if sha == LATEST else other):
            self.assertFalse(upgrade.preview_tip_authorized(LATEST))
        with patch.object(upgrade, "foundation_api", side_effect=ValueError("hidden")):
            self.assertFalse(upgrade.preview_tip_authorized(LATEST))

    def test_preview_tip_accepts_a_receipt_that_names_its_merge_and_tree(self):
        parent = "1" * 40
        other = "2" * 40
        tip = {"sha": LATEST, "commit": {"tree": {"sha": TREE}}, "parents": [{"sha": parent}]}
        parent_commit = {"sha": parent, "commit": {"tree": {"sha": other}}, "parents": []}

        def allowed(description, tip_rows=None, parent_rows=None):
            def pages(path):
                bare = path.split("?", 1)[0]
                if "page=" in path and not path.endswith("page=1"):
                    return []
                if bare.endswith("/commits/" + parent + "/statuses"):
                    if parent_rows is not None:
                        return parent_rows
                    return [{"id": 4, "context": upgrade._EXACT_CONTEXT, "status": "success",
                             "description": description}]
                if bare.endswith("/commits/" + LATEST + "/statuses"):
                    return [] if tip_rows is None else tip_rows
                raise AssertionError(path)

            with patch.object(upgrade, "foundation_api", side_effect=pages), \
                 patch.object(upgrade, "foundation_commit",
                              side_effect=lambda sha: tip if sha == LATEST else parent_commit):
                return upgrade.preview_tip_authorized(LATEST)

        named = "run=554 job=exact-candidate head=%s base=%s merge=%s tree=%s" % (parent, APP, LATEST, TREE)
        self.assertTrue(allowed(named))
        self.assertFalse(allowed("head=%s base=%s merge=%s tree=%s" % (parent, APP, HEAD, TREE)))
        self.assertFalse(allowed("head=%s base=%s merge=%s tree=%s" % (parent, APP, LATEST, other)))
        self.assertFalse(allowed("head=%s base=%s merge=%s tree=%s" % (HEAD, APP, LATEST, TREE)))
        failed = [{"id": 9, "context": upgrade._EXACT_CONTEXT, "status": "failure",
                   "description": "head=%s base=%s merge=%s tree=%s" % (LATEST, APP, LATEST, TREE)}]
        self.assertFalse(allowed(named, failed))
        newest_failure = [{"id": 8, "context": upgrade._EXACT_CONTEXT, "status": "failure",
                           "description": "head=%s base=%s merge=%s tree=%s" % (parent, APP, HEAD, other)},
                          {"id": 3, "context": upgrade._EXACT_CONTEXT, "status": "success",
                           "description": named}]
        self.assertFalse(allowed(named, parent_rows=newest_failure))

    def test_unbuilt_publish_status_keeps_a_real_result(self):
        parent = "1" * 40
        tip = {"sha": LATEST, "commit": {"tree": {"sha": TREE}}, "parents": [{"sha": parent}]}
        same = {"sha": parent, "commit": {"tree": {"sha": TREE}}, "parents": []}
        other = {"sha": parent, "commit": {"tree": {"sha": "2" * 40}}, "parents": []}
        noise = {"id": 8, "context": upgrade._EXACT_CONTEXT, "status": "failure",
                 "description": "run=504 job=exact-candidate head=%s base=%s merge=none tree=none" % (LATEST, APP)}
        real_failure = {"id": 3, "context": upgrade._EXACT_CONTEXT, "status": "failure",
                        "description": "run=9 job=exact-candidate head=%s base=%s merge=%s tree=%s" % (LATEST, APP, HEAD, TREE)}
        parent_ok = {"id": 9, "context": upgrade._EXACT_CONTEXT, "status": "success",
                     "description": "head=%s base=%s merge=%s tree=%s" % (parent, APP, HEAD, TREE)}
        own_success = {"id": 4, "context": upgrade._EXACT_CONTEXT, "status": "success",
                       "description": "head=%s base=%s merge=%s tree=%s" % (LATEST, APP, HEAD, TREE)}

        def pages(path, tip_rows):
            bare = path.split("?", 1)[0]
            if "page=" in path and not path.endswith("page=1"):
                return []
            if bare.endswith("/commits/" + parent + "/statuses"):
                return [parent_ok]
            if bare.endswith("/commits/" + LATEST + "/statuses"):
                return tip_rows
            raise AssertionError(path)

        def check(tip_rows, commit):
            with patch.object(upgrade, "foundation_api", side_effect=lambda path: pages(path, tip_rows)), \
                 patch.object(upgrade, "foundation_commit", side_effect=lambda sha: tip if sha == LATEST else commit):
                return upgrade.exact_candidate_state(LATEST), upgrade.preview_tip_authorized(LATEST)

        self.assertEqual(check([noise], same), ("absent", True))
        self.assertEqual(check([noise], other), ("absent", False))
        self.assertEqual(check([noise, real_failure], same), ("other", False))
        self.assertEqual(check([own_success, noise], other), ("success", True))
        self.assertFalse(upgrade.exact_candidate_receipt("not-a-sha"))

    def test_unmergeable_protected_draft_retires_without_a_merge(self):
        failure = {"id": 1, "context": gitea.CONTEXT, "status": "failure",
                   "description": "run=1 job=exact-candidate head=%s base=%s merge=%s tree=%s" % (
                       HEAD, APP, "f" * 40, TREE)}
        success = {"id": 2, "context": gitea.CONTEXT, "status": "success",
                   "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)}
        protected = {"schema": 1, "blocked": False, "app_sha": APP,
                     "target": {"sha": OLD, "repository": upgrade.FOUNDATION},
                     "changes": [{"action": "replace", "path": ".app-init.json"}]}
        mixed = {"schema": 1, "blocked": False, "app_sha": APP,
                 "target": {"sha": OLD, "repository": upgrade.FOUNDATION},
                 "changes": [{"action": "replace", "path": "app/main.py"}]}

        def scenario(files, statuses, *, mergeable=False, draft=True, close=None):
            self.calls.clear()
            body = protected if files == [".app-init.json"] else mixed
            current = pull(mergeable=mergeable, draft=draft)
            current["body"] = "Foundation upgrade\n\n" + json.dumps(body)
            ready = {"done": False}

            def endpoint(repo, path, method="GET", payload=None):
                self.calls.append((method, path, payload))
                bare = path.split("?", 1)[0]
                if ("/statuses" in bare or bare.endswith("/files")) and not path.endswith("page=1"):
                    return []
                if method == "PATCH":
                    if payload.get("state") == "closed":
                        return {"state": "closed"} if close is None else close
                    ready["done"] = True
                    return {"title": payload.get("title"), "draft": False}
                if path.endswith("/issues/25/comments"):
                    return {}
                if path.endswith("/branches/main"):
                    return {"commit": {"id": APP}}
                if path.endswith("/git/commits/" + HEAD):
                    return {"parents": [{"sha": APP}]}
                if bare.endswith("/files"):
                    return [{"filename": name, "status": "changed"} for name in files]
                if bare.endswith("/statuses"):
                    if statuses == "unreadable":
                        return {"truncated": True}
                    return statuses
                if path.endswith("/pulls/25"):
                    if ready["done"]:
                        opened = pull(draft=False, title="chore: upgrade foundation", mergeable=False)
                        opened["body"] = current["body"]
                        return opened
                    return current
                raise AssertionError(path)

            with patch.object(gitea.upgrade, "is_gitea", return_value=True), \
                 patch.object(gitea, "official_foundation_target", return_value=True), \
                 patch.object(gitea, "api", side_effect=endpoint):
                return gitea.promote(REPO, {"number": 25}, APP, OLD)

        self.assertEqual(scenario([".app-init.json"], [failure]), "retired")
        self.assertEqual(gitea.last_reason, "protected_conflict_retired")
        self.assertIn(("PATCH", "/pulls/25", {"state": "closed"}), self.calls)
        self.assertTrue(any(call[0] == "POST" and call[1].endswith("/comments") for call in self.calls))
        self.assertFalse(any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in self.calls))

        self.assertFalse(scenario([".app-init.json", "app/main.py"], [failure]))
        self.assertEqual(gitea.last_reason, "exact_candidate_not_success")
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))

        self.assertFalse(scenario([".app-init.json"], "unreadable"))
        self.assertEqual(gitea.last_reason, "status_response_invalid")
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))

        self.assertFalse(scenario([".app-init.json"], [success]))
        self.assertEqual(gitea.last_reason, "merge_not_ready")
        self.assertNotEqual(gitea.last_reason, "protected_conflict_retired")
        self.assertFalse(any(call[2] == {"state": "closed"} for call in self.calls))

        self.assertFalse(scenario([".app-init.json"], [failure], mergeable=None))
        self.assertEqual(gitea.last_reason, "exact_candidate_not_success")
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))

        self.assertFalse(scenario([".app-init.json"], [failure], close={"state": "open"}))
        self.assertEqual(gitea.last_reason, "close_not_confirmed")
        self.assertFalse(any(call[0] == "POST" and call[1].endswith("/comments") for call in self.calls))

        ambiguous = [
            {"context": gitea.CONTEXT, "status": "failure",
             "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)},
            {"context": gitea.CONTEXT, "status": "error",
             "description": "head=%s base=%s merge=%s tree=%s" % (HEAD, APP, "f" * 40, TREE)},
        ]
        self.assertFalse(scenario([".app-init.json"], ambiguous))
        self.assertEqual(gitea.last_reason, "status_response_invalid")
        self.assertFalse(any(call[0] == "PATCH" for call in self.calls))


if __name__ == "__main__":
    unittest.main()
