"""Gate tests for the local coordinator; never touch live GitHub."""
import json
import base64
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import pytest
import merge_preview as m

B, H, C, D = "b"*40, "a"*40, "c"*40, "d"*40

def pr():
    return {"state":"open","draft":False,"mergeable":True,"mergeable_state":"clean",
            "author_association":"OWNER","user":{"login":m.OWNER},"number":7,
            "base":{"ref":"preview","sha":B,"repo":{"full_name":m.REPO}},
            "head":{"sha":H,"repo":{"full_name":m.REPO}},"merge_commit_sha":C}

def comment(decision="approved", head=H, number=1, owner=True):
    return {"id":number,"author_association":"OWNER" if owner else "NONE",
            "user":{"login":m.OWNER if owner else "stranger"},
            "body":m.MARKER+json.dumps({"schema":1,"head":head,"decision":decision,"requires_ancestor":B})}

def success():
    return {"context":m.CONTEXT,"creator":{"login":m.OWNER},"state":"success",
            "description":f"base={B} merge={C} passed"}


def test_gitea_status_field_satisfies_the_same_receipt_gate():
    row = success()
    row.pop("state")
    row["status"] = "success"
    assert m.test_receipt_reason([row], H, B, C) is None
    pending = {"context": "macmini/progress-v1", "status": "pending", "creator": {"login": m.OWNER},
               "description": f"base={B} merge={C} test"}
    assert m.advisory_only([pending], B, C) is True
    assert m.commit_status_state({"state": "failure", "status": "success"}) == "failure"
    assert m.commit_status_state({"state": None, "status": "success"}) is None
    assert m.branch_commit_sha({"commit": {"id": H}}) == H
    assert m.branch_commit_sha({"commit": {"sha": B, "id": H}}) == B


def preview_target(root, service_uid=None):
    evidence = root / "basepreview-evidence"
    evidence.mkdir(mode=0o700, exist_ok=True)
    evidence.chmod(0o700)
    return {"schema": 1, "repository": m.REPO, "environment": "preview",
            "host_id": "test-preview", "service_uid": os.getuid() if service_uid is None else service_uid,
            "reader_uid": os.getuid(), "checkout": str(root / "private-preview"),
            "evidence_dir": str(evidence)}

class PreviewUpdateSignalTests(unittest.TestCase):
    def test_confirmed_merge_requests_update(self):
        with patch.object(m, "authorization", return_value=(H,B,C,"owner-continuous-preview")), \
                patch.object(m, "verify_candidate"), patch.object(m, "git"), \
                patch.object(m, "api", side_effect=[{"commit":{"sha":C}}, {"merged":True}]), \
                patch.object(m, "request_preview_update", return_value=True) as signal:
            self.assertTrue(m.merge_one("fake", 7))
            signal.assert_called_once_with()

    def test_dry_run_never_requests_update(self):
        with patch.object(m, "authorization", return_value=(H,B,C,"owner-continuous-preview")), \
                patch.object(m, "verify_candidate"), patch.object(m, "git"), \
                patch.object(m, "request_preview_update") as signal:
            self.assertFalse(m.merge_one("fake", 7, dry_run=True))
            signal.assert_not_called()

    def test_existing_same_user_signal_and_no_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            logs = home / "web-app-init-base-env-preview" / "logs"
            logs.mkdir(parents=True, mode=0o700)
            signal = logs / "update-request"
            signal.touch(mode=0o600)
            with patch.object(m.sys, "platform", "darwin"), \
                    patch.object(m, "preview_target", return_value=None), \
                    patch.object(m.Path, "home", return_value=home):
                self.assertTrue(m.request_preview_update())
                self.assertEqual(signal.read_bytes(), b"1")
                signal.unlink()
                target = logs / "other"
                target.write_bytes(b"unchanged")
                signal.symlink_to(target)
                self.assertFalse(m.request_preview_update())
                self.assertEqual(target.read_bytes(), b"unchanged")


class MergeTests(unittest.TestCase):
    def test_freeze_when_preview_release_is_ahead_of_main(self):
        def api(token, path):
            if path == "/branches/preview":
                return {"commit": {"sha": C}}
            if path == "/branches/main":
                return {"commit": {"sha": B}}
            if path.startswith("/contents/app/release_notes.json?ref="):
                version = "0.1.18" if path.endswith(C) else "0.1.17"
                return {"encoding": "base64", "content": base64.b64encode(
                    json.dumps([{"version": version, "acceptance_required": True}]).encode()).decode()}
            raise AssertionError(path)
        with patch.object(m, "api", side_effect=api):
            self.assertTrue(m.preview_frozen("fake"))

    def test_unfreeze_after_main_catches_up(self):
        with patch.object(m, "api") as api:
            def data(token, path):
                if path.startswith("/branches/"):
                    return {"commit": {"sha": C}}
                return {"encoding": "base64", "content": base64.b64encode(
                    b'[{"version":"0.1.18","acceptance_required":true}]').decode()}
            api.side_effect = data
            self.assertFalse(m.preview_frozen("fake"))

    def test_amended_same_version_candidate_blocks_push_until_published(self):
        old = {"version": "0.1.18", "acceptance_required": True, "changes": ["initial"]}
        amended = {**old, "changes": ["initial", "freeze coordinator"]}
        refs = {"main": B, "preview": C}

        def api(token, path):
            if path.startswith("/branches/"):
                return {"commit": {"sha": refs[path.split("/")[-1]]}}
            if path.startswith("/git/commits/"):
                return {"sha": path.rsplit("/", 1)[1], "tree": {"sha": D},
                        "parents": [], "message": "not a publication merge"}
            note = {B: old, C: amended}[path.split("?ref=")[1]]
            content = base64.b64encode(json.dumps([note]).encode()).decode()
            return {"encoding": "base64", "content": content}

        with patch.object(m, "api", side_effect=api), patch.object(m, "git") as git, patch.object(m,"authorization",return_value=None):
            self.assertFalse(m.merge_one("fake", 54))
            git.assert_not_called()
            amended["changes"] = old["changes"]
            self.assertTrue(m.preview_frozen("fake"))
            refs["main"] = C
            self.assertFalse(m.preview_frozen("fake"))

    def test_exact_published_preview_merge_unfreezes_only_verified_tree(self):
        tree = "e"*40
        released = {"merged": True, "state": "closed", "merge_commit_sha": C,
                    "head": {"sha": B, "ref": "preview", "repo": {"full_name": m.REPO}},
                    "base": {"ref": "main", "repo": {"full_name": m.REPO}}}
        candidate = {"sha": B, "tree": {"sha": tree}}
        main = {"sha": C, "tree": {"sha": tree},
                "parents": [{"sha": D}, {"sha": B}],
                "message": "Merge pull request #194 from layho/preview\n\nRelease V0.4.0 安全与稳定性整改"}
        def api(token, path):
            if path == "/branches/preview":
                return {"commit": {"sha": B}}
            if path == "/branches/main":
                return {"commit": {"sha": C}}
            if path.startswith("/contents/"):
                return {"encoding": "base64", "content": base64.b64encode(
                    b'[{"version":"0.4.0","acceptance_required":true}]').decode()}
            return {"/git/commits/"+B: candidate, "/git/commits/"+C: main,
                    "/pulls/194": released}[path]
        with patch.object(m, "api", side_effect=api):
            self.assertFalse(m.preview_frozen("fake"))
            message = main["message"]
            main["message"] = message.replace("layho/preview", "layho/preview-other", 1)
            self.assertTrue(m.preview_frozen("fake"))
            main["message"] = message
            released["merged"] = False
            self.assertTrue(m.preview_frozen("fake"))
            released["merged"] = True
            candidate["tree"]["sha"] = D
            self.assertTrue(m.preview_frozen("fake"))
            candidate["tree"]["sha"] = tree
            released["head"]["sha"] = H
            self.assertTrue(m.preview_frozen("fake"))
            released["head"]["sha"] = B
            main["parents"][1]["sha"] = H
            self.assertTrue(m.preview_frozen("fake"))

    def test_freeze_fails_closed_on_unreachable_release_data(self):
        with patch.object(m, "api", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                m.preview_frozen("fake")


    def test_scope(self):
        p=pr()
        self.assertTrue(m.eligible(p))
        p["base"]["ref"]="main"
        self.assertFalse(m.eligible(p))
        p=pr()
        p["draft"]=True
        self.assertFalse(m.eligible(p))
        p=pr()
        p["head"]["repo"]["full_name"]="fork/repo"
        self.assertFalse(m.eligible(p))

    def test_owner_review_and_revocation(self):
        self.assertEqual(m.review([comment()],H),B)
        self.assertIsNone(m.review([comment(owner=False)],H))
        self.assertIsNone(m.review([comment(head=D)],H))
        self.assertIsNone(m.review([comment(),comment("revoked",number=2)],H))

    def test_status_gate(self):
        s=success()
        self.assertTrue(m.tested([s],H,B,C))
        self.assertFalse(m.tested([s],H,D,C))
        self.assertFalse(m.tested([s],H,B,D))
        self.assertFalse(m.tested([{**s,"state":"pending"},s],H,B,C))
        self.assertFalse(m.tested([{**s,"creator":{"login":"stranger"}}],H,B,C))

    def test_receipt_reason_never_accepts_missing_identity_or_old_candidate(self):
        s = success()
        for rows, reason in [
            ([], "test_receipt_missing"),
            ([None], "test_status_response_invalid"),
            ({"statuses": [s]}, "test_status_response_invalid"),
            ([{**s, "creator": None}], "test_receipt_creator_missing"),
            ([{**s, "creator": []}], "test_receipt_creator_missing"),
            ([{**s, "creator": {"login": "stranger"}}], "test_receipt_creator_untrusted"),
            ([{**s, "state": "pending"}, s], "test_receipt_not_success"),
            ([{**s, "description": f"base={B} merge={D} passed"}], "test_receipt_candidate_mismatch"),
            ([{**s, "context": "GitHub CI"}], "test_receipt_missing"),
        ]:
            with self.subTest(reason=reason):
                self.assertEqual(m.test_receipt_reason(rows, H, B, C), reason)
                self.assertFalse(m.tested(rows, H, B, C))
        self.assertIsNone(m.test_receipt_reason([s], H, B, C))
        self.assertTrue(m.tested([s, {**s, "state": "pending"}], H, B, C))

    @patch.object(m,"all_pages",return_value=[comment()])
    @patch.object(m,"api")
    def test_receipt_api_failure_and_null_creator_block_with_reason(self, api, pages):
        for status, reason in [
            (OSError("private request detail"), "test_status_request_failed"),
            ([{**success(), "creator": None}], "test_receipt_creator_missing"),
        ]:
            api.side_effect = [pr(), {"commit":{"sha":B}},
                               {"parents":[{"sha":B},{"sha":H}]}, status]
            with patch.object(m, "gate_block", return_value=None) as blocked:
                self.assertIsNone(m.authorization("fake", 7))
                blocked.assert_called_once_with(7, reason)

    @patch.object(m,"all_pages",return_value=[comment()])
    @patch.object(m,"api")
    def test_actual_preview_over_stale_pr_base(self,api,pages):
        candidate=pr()
        candidate["base"]["sha"]=D
        api.side_effect=[candidate,{"commit":{"sha":B}},
                         {"parents":[{"sha":B},{"sha":H}]},[success()],{"commit":{"sha":B}}]
        self.assertEqual(m.authorization("fake",7),(H,B,C,B))
        api.side_effect=[candidate,{"commit":{"sha":B}},{"parents":[{"sha":D},{"sha":H}]}]
        with patch("runner.refresh_candidate_merge", return_value=None):
            self.assertIsNone(m.authorization("fake",7))

    @patch.object(m,"all_pages",return_value=[comment()])
    @patch.object(m,"api")
    def test_stale_merge_ref_requires_the_refreshed_receipt(self, api, pages):
        refreshed = "e"*40
        candidate = pr()
        exact = {"context":m.CONTEXT,"creator":{"login":m.OWNER},"state":"success",
                 "description":f"base={B} merge={refreshed} passed"}
        ancestor = {"context":m.CONTEXT,"creator":{"login":m.OWNER},"state":"success",
                    "description":f"base={D} merge={C} passed"}
        with patch("runner.refresh_candidate_merge", return_value=refreshed):
            api.side_effect=[candidate,{"commit":{"sha":B}},{"parents":[{"sha":D},{"sha":H}]},[ancestor]]
            with patch.object(m, "gate_block", return_value=None) as blocked:
                self.assertIsNone(m.authorization("fake", 7))
                blocked.assert_called_once_with(7, "test_receipt_candidate_mismatch")
            api.side_effect=[candidate,{"commit":{"sha":B}},{"parents":[{"sha":D},{"sha":H}]},
                             [exact],{"commit":{"sha":B}}]
            self.assertEqual(m.authorization("fake", 7), (H, B, refreshed, B))

    @patch.object(m,"preview_frozen",return_value=False)
    @patch.object(m,"git")
    @patch.object(m,"authorization",return_value=None)
    def test_no_review_no_push(self,auth,git,frozen):
        self.assertFalse(m.merge_one("fake",7))
        git.assert_not_called()

    @patch.object(m,"preview_frozen",return_value=False)
    @patch.object(m,"api")
    @patch.object(m,"verify_candidate")
    @patch.object(m,"git")
    @patch.object(m,"authorization",return_value=(H,B,C,B))
    def test_exact_nonforce_preview_push(self,auth,git,verify,api,frozen):
        api.side_effect=[{"commit":{"sha":C}},{"merged":True}]
        self.assertTrue(m.merge_one("fake",7))
        pushes=[call.args[1:] for call in git.call_args_list if call.args[1]=="push"]
        self.assertEqual(pushes,[("push","--porcelain",m.REMOTE,C+":refs/heads/preview")])
        git.reset_mock()
        self.assertFalse(m.merge_one("fake",7,True))
        self.assertFalse(any(call.args[1]=="push" for call in git.call_args_list))
    
    @patch.object(m,"preview_frozen",return_value=False)
    @patch.object(m,"verify_candidate")
    @patch.object(m,"git")
    @patch.object(m,"authorization",side_effect=[(H,B,C,B),None])
    def test_changed_gate_no_push(self,auth,git,verify,frozen):
        self.assertFalse(m.merge_one("fake",7))
        self.assertFalse(any(call.args[1]=="push" for call in git.call_args_list))
    
    def test_unaccepted_preview_allows_exact_tested_next_candidate(self):
        with patch.object(m, "authorization", return_value=(H, B, C, "owner-continuous-preview")), \
                patch.object(m, "preview_frozen", return_value=True) as frozen, \
                patch.object(m, "verify_candidate"), patch.object(m, "git") as git, \
                patch.object(m, "api", side_effect=[{"commit":{"sha":C}}, {"merged":True}]):
            self.assertTrue(m.merge_one("fake", 7))
            frozen.assert_not_called()
            self.assertEqual([call.args[1:] for call in git.call_args_list if call.args[1]=="push"],
                             [("push","--porcelain",m.REMOTE,C+":refs/heads/preview")])

    def test_replacement_requires_exact_rejection_and_exact_repair_review(self):
        issue={"number":130,"title":f"[BASE-REJECTION {B}]","author_association":"OWNER",
               "user":{"login":m.OWNER},"body":"[BASE_REJECTION] "+json.dumps(
                   {"schema":1,"candidate_sha":B,"reason":"regression found"})}
        review={"id":1,"author_association":"OWNER","user":{"login":m.OWNER},
                "body":"[BASE_REPAIR_REVIEW] "+json.dumps({"schema":1,"head":H,
                    "rejected_sha":B,"rejection_issue":130,"decision":"approved"})}
        def api(token,path):
            return {"commit":{"sha":B if path.endswith("preview") else D}}
        with patch.object(m,"api",side_effect=api),patch.object(m,"all_pages",side_effect=lambda _,path:[review] if "comments" in path else [issue]),patch.object(m,"latest_release",side_effect=[((0,1,37),True),((0,1,38),True)]):
            self.assertTrue(m.replacement_allowed("fake",7,B,H,C))
        with patch.object(m, "api", side_effect=api), patch.object(m, "all_pages", return_value=[]), \
                patch.object(m, "deployment_replacement_allowed", return_value=True) as evidence, \
                patch.object(m, "gate_block") as diagnostic:
            self.assertFalse(m.replacement_allowed("fake", 7, B, H, C))
            evidence.assert_not_called()
            diagnostic.assert_called_once_with(7, "automatic_deployment_replacement_disabled")


    def test_deployment_replacement_requires_owner_receipt_held_sha_and_review(self):
        import tempfile
        from pathlib import Path
        status={"context":"macmini/deployment-v1","state":"failure","creator":{"login":m.OWNER},
                "description":f"host_test_failed rollback={D} at=2026-11-24T22:55:18Z"}
        review={"id":1,"author_association":"OWNER","user":{"login":m.OWNER},
                "body":"[BASE_DEPLOY_REPAIR_REVIEW] "+json.dumps({"schema":1,"head":H,"failed_sha":B,"rollback_sha":D,"decision":"approved"})}
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            target=preview_target(root)
            journal=Path(target["evidence_dir"])/"operations.tsv"
            journal.write_text("\n".join([
                f"2026-11-24T22:55:10Z\tupdate_started\t{D}",
                f"2026-11-24T22:55:11Z\tupdate_candidate\t{B}",
                f"2026-11-24T22:55:12Z\trollback\t{B}",
                f"2026-11-24T22:55:13Z\trollback_ok\t{D}",
                f"2026-11-24T22:55:18Z\tupdate_test_build_failed\t{B}\thost_test_failed",
            ])+"\n")
            journal.chmod(0o600)
            old_home=root/"old-runner-home"/"web-app-init-base-env-preview"
            old_home.mkdir(parents=True)
            (old_home/".webapp-failed-sha").write_text("e"*40+"\n")
            with patch.object(m,"preview_target",return_value=target),patch.object(m,"git") as git,patch.object(m,"api",return_value=[status]),patch.object(m,"all_pages",return_value=[review]),patch.object(m,"latest_release",side_effect=[((0,1,39),True),((0,1,40),True)]),patch.object(m,"fresh_rollback_observation",return_value=True):
                self.assertTrue(m.deployment_replacement_allowed("fake",7,B,H,C,D))
                git.assert_not_called()
                with patch.object(m,"fresh_rollback_observation",return_value=False):
                    self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))
                journal.write_text("2026-11-24T22:55:18Z\tupdate_test_build_failed\t"+B+"\thost_test_failed\n")
                journal.chmod(0o600)
                self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))
                journal.write_text("\n".join([
                    f"2026-11-24T22:55:10Z\tupdate_started\t{D}",
                    f"2026-11-24T22:55:11Z\tupdate_candidate\t{B}",
                    f"2026-11-24T22:55:12Z\trollback\t{B}",
                    f"2026-11-24T22:55:13Z\trollback_ok\t{D}",
                    f"2026-11-24T22:55:18Z\tupdate_test_build_failed\t{B}\thost_test_failed",
                ])+"\n")
                journal.chmod(0o600)
                wrong_target={**status,"description":f"host_test_failed rollback={B} at=2026-11-24T22:55:18Z"}
                with patch.object(m,"api",return_value=[wrong_target]):
                    self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))
                with patch.object(m,"preview_target",return_value=preview_target(root, os.getuid()+1)):
                    self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))
            with patch.object(m,"api",return_value=[{**status,"state":"success"}]):
                self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))

    def test_failed_deploy_validates_same_event_before_and_after_owner_review(self):
        started, finished = "2026-11-24T22:55:10Z", "2026-11-24T22:55:18Z"
        receipt = {"context": "macmini/deployment-v1", "state": "failure",
                   "creator": {"login": m.OWNER},
                   "description": f"host_test_failed rollback={D} at={finished}"}
        review = {"id": 101, "author_association": "OWNER", "user": {"login": m.OWNER},
                  "body": "[BASE_DEPLOY_REPAIR_REVIEW] " + json.dumps({
                      "schema": 1, "head": H, "failed_sha": B, "rollback_sha": D,
                      "decision": "approved",
                  })}
        for rechecked_at, expected in ((101, True), (131, False)):
            with self.subTest(rechecked_at=rechecked_at), tempfile.TemporaryDirectory() as folder:
                target = preview_target(Path(folder))
                journal = Path(target["evidence_dir"]) / "operations.tsv"
                journal.write_text(
                    f"{started}\tupdate_started\t{D}\n"
                    f"{started}\tupdate_candidate\t{B}\n"
                    f"{finished}\trollback_ok\t{D}\n"
                    f"{finished}\tupdate_test_build_failed\t{B}\thost_test_failed\n"
                )
                journal.chmod(0o600)
                observation = {
                    "schema": 1, "repository": m.REPO, "environment": "preview",
                    "host_id": target["host_id"], "service_uid": target["service_uid"],
                    "checkout": target["checkout"],
                    "service": ("basepreview-web.service" if m.sys.platform == "linux"
                                else "system/com.layho.basepreview.web"),
                    "observed_at": 100, "transaction": "f" * 64,
                    "attempt_started": started, "attempt_finished": finished,
                    "failed_sha": B, "held_sha": B, "running_sha": D, "checkout_sha": D,
                    "active_healthy": True, "state": "rolled_back_held",
                }
                with patch.object(m, "preview_target", return_value=target), \
                        patch.object(m, "api", return_value=[receipt]), \
                        patch.object(m, "all_pages", return_value=[review]), \
                        patch.object(m, "latest_release", side_effect=[((0, 6, 0), True), ((0, 6, 1), True)]), \
                        patch.object(m, "read_rollback_observation", return_value=observation), \
                        patch.object(m.time, "time", side_effect=[100, rechecked_at]), \
                        patch.object(m, "rollback_observation_matches",
                                     wraps=m.rollback_observation_matches) as matcher:
                    self.assertIs(m.deployment_replacement_allowed("fake", 7, B, H, C, D), expected)
                self.assertEqual(matcher.call_count, 2)
                self.assertEqual(matcher.call_args_list[0].args[4], matcher.call_args_list[1].args[4])
                self.assertEqual(matcher.call_args.args[4]["started"], started)
                self.assertEqual(matcher.call_args.args[4]["finished"], finished)

    def test_continuous_preview_still_stops_when_exact_gate_changes(self):
        journal = unittest.mock.Mock()
        with patch.object(m, "authorization", side_effect=[(H,B,C,"owner-continuous-preview"), None]), \
                patch.object(m, "verify_candidate"), patch.object(m, "git") as git:
            self.assertFalse(m.merge_one("fake", 7, journal=journal))
        self.assertFalse(any(call.args[1] == "push" for call in git.call_args_list))
        journal.prepare.assert_not_called()

    def test_local_remote_rejects_concurrent_divergent_preview_update(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder) / "work"
            remote = Path(folder) / "remote.git"
            repo.mkdir()
            remote.mkdir()
            with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull}):
                m.git(remote, "init", "--bare")
                m.git(repo, "init")
                m.git(repo, "config", "user.name", "Local Preview Fixture")
                m.git(repo, "config", "user.email", "preview-fixture@example.invalid")

                def commit(message):
                    m.git(repo, "commit", "--allow-empty", "--no-gpg-sign", "-m", message)
                    return m.git(repo, "rev-parse", "HEAD")

                base = commit("base")
                m.git(repo, "checkout", "-b", "repair")
                head = commit("repair")
                m.git(repo, "checkout", "--detach", base)
                m.git(repo, "merge", "--no-ff", "--no-gpg-sign", "-m", "tested merge", head)
                merge = m.git(repo, "rev-parse", "HEAD")
                m.git(repo, "checkout", "--detach", base)
                competing = commit("another accepted Preview update")
                m.git(repo, "push", str(remote), merge + ":refs/pull/7/merge",
                      base + ":refs/heads/preview", base + ":refs/heads/main")

                def move_preview_after_fetch(*_):
                    m.git(repo, "push", str(remote), competing + ":refs/heads/preview")
                    return head, base, merge, base

                with patch.object(m, "REMOTE", str(remote)), \
                        patch.object(m, "preview_frozen", return_value=False), \
                        patch.object(m, "authorization") as approve:
                    # Call the real fetch, ancestry checks and push against only the local bare repo.
                    first = True

                    def approval(*args):
                        nonlocal first
                        if first:
                            first = False
                            return head, base, merge, base
                        return move_preview_after_fetch(*args)

                    approve.side_effect = approval
                    with self.assertRaises(subprocess.CalledProcessError) as blocked:
                        m.merge_one("unused", 7)
                self.assertTrue(m.definitive_push_rejection(blocked.exception), blocked.exception.stdout)
                self.assertEqual(m.git(remote, "rev-parse", "refs/heads/preview"), competing)
                self.assertEqual(m.git(remote, "rev-parse", "refs/heads/main"), base)

    def test_deployment_replacement_fails_closed_without_target_evidence(self):
        status={"context":"macmini/deployment-v1","state":"failure","creator":{"login":m.OWNER},
                "description":f"host_test_failed rollback={D} at=2026-11-24T22:55:18Z"}
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            target=preview_target(root)
            with patch.object(m,"preview_target",return_value=target),patch.object(m,"api",return_value=[status]):
                self.assertFalse(m.deployment_replacement_allowed("fake",7,B,H,C,D))


    def test_gate_diagnostics_do_not_expose_remote_payload(self):
        from io import StringIO
        from contextlib import redirect_stdout
        output = StringIO()
        with patch.object(m, 'api', return_value={**pr(), 'mergeable_state': 'secret-remote-value'}), redirect_stdout(output):
            self.assertIsNone(m.authorization('secret-token', 7))
        self.assertIn('pr_ineligible', output.getvalue())
        self.assertNotIn('secret-', output.getvalue())

    def test_gate_diagnostics_missing_review_and_test(self):
        from io import StringIO
        from contextlib import redirect_stdout
        for reviews, statuses, reason in [([], [], 'exact_test_receipt_missing_or_invalid'), ([comment()], [], 'exact_test_receipt_missing_or_invalid')]:
            output = StringIO()
            with patch.object(m, 'api', side_effect=[pr(), {'commit': {'sha': B}}, {'parents': [{'sha': B}, {'sha': H}]}, statuses]), patch.object(m, 'all_pages', return_value=reviews), patch.object(m, 'automatic_paths', return_value=frozenset()), redirect_stdout(output):
                self.assertIsNone(m.authorization('fake', 7))
            self.assertIn(reason, output.getvalue())
            if reviews:
                self.assertIn('preview gate detail: test_receipt_missing', output.getvalue())


    def test_advisory_pending_requires_exact_owner_candidate(self):
        progress={"context":"macmini/progress-v1","state":"pending","creator":{"login":m.OWNER},"description":f"base={B} merge={C} test"}
        self.assertTrue(m.advisory_only([success(),progress],B,C))
        self.assertFalse(m.advisory_only([success(),{**progress,"context":"security"}],B,C))
        self.assertFalse(m.advisory_only([success(),{**progress,"description":"old"}],B,C))
        self.assertFalse(m.advisory_only([success(),{**progress,"creator":{"login":"other"}}],B,C))

    def test_unstable_exact_advisory_and_checks(self):
        candidate={**pr(),"mergeable_state":"unstable"}
        progress={"context":"macmini/progress-v1","state":"pending","creator":{"login":m.OWNER},"description":f"base={B} merge={C} test"}
        prefix=[candidate,{"commit":{"sha":B}},{"parents":[{"sha":B},{"sha":H}]},[success(),progress]]
        with patch.object(m,"all_pages",return_value=[comment()]),patch.object(m,"api",side_effect=prefix+[{"total_count":0,"check_runs":[]},{"commit":{"sha":B}}]):
            self.assertEqual(m.authorization("fake",7),(H,B,C,B))
        with patch.object(m,"all_pages",return_value=[comment()]),patch.object(m,"api",side_effect=prefix+[{"total_count":1,"check_runs":[{"status":"completed","conclusion":"failure"}]}]):
            self.assertIsNone(m.authorization("fake",7))



class AutomaticPolicyTests(unittest.TestCase):
    def test_exact_path_and_regular_blob_only(self):
        path = "docs/guide.md"
        row = ":100644 100644 " + B + " " + H + " M\t" + path
        with patch.object(m, "git", return_value=row):
            self.assertTrue(m.automatic_diff_allowed("fake", B, C, {path}))
            self.assertFalse(m.automatic_diff_allowed("fake", B, C, {"docs/other.md"}))
        for invalid in (row.replace("100644 100644", "100644 120000"),
                        row.replace(" M\t", " D\t"),
                        row + "\n" + row.replace(path, "deploy/macci/runner.py")):
            with patch.object(m, "git", return_value=invalid):
                self.assertFalse(m.automatic_diff_allowed("fake", B, C, {path}))

    def test_sensitive_paths_are_never_automatic(self):
        for path in ("deploy/macci/merge_preview.py", "app/auth.py", "tests/test_auth.py",
                     "docs/../runner.md", "frontend/package.json"):
            self.assertFalse(m.safe_auto_path(path))

    def test_owner_denial_blocks_policy(self):
        with patch.object(m, "all_pages", return_value=[comment("revoked")]), patch.object(m, "automatic_paths") as policy, patch.object(m, "api", side_effect=[pr(), {"commit": {"sha": B}}, {"parents": [{"sha": B}, {"sha": H}]}]):
            self.assertIsNone(m.authorization("fake", 7))
            policy.assert_not_called()

    def test_policy_requires_exact_macci(self):
        prefix = [pr(), {"commit": {"sha": B}}, {"parents": [{"sha": B}, {"sha": H}]}]
        with patch.object(m, "all_pages", return_value=[]), patch.object(m, "automatic_paths", return_value={"docs/guide.md"}), patch.object(m, "api", side_effect=prefix+[[]]):
            self.assertIsNone(m.authorization("fake", 7))
        with patch.object(m, "all_pages", return_value=[]), patch.object(m, "automatic_paths", return_value={"docs/guide.md"}), patch.object(m, "api", side_effect=prefix+[[success()], {"commit": {"sha": B}}]):
            self.assertEqual(m.authorization("fake", 7), (H, B, C, "owner-continuous-preview"))

    def test_real_git_diff_format(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import subprocess
        with TemporaryDirectory() as folder:
            def run(*args):
                return subprocess.check_output(["git", "-C", folder, *args], text=True).strip()
            run("init", "-q")
            run("config", "user.name", "MacCI test")
            run("config", "user.email", "macci@example.invalid")
            path = Path(folder) / "docs/guide.md"
            path.parent.mkdir()
            path.write_text("before\n")
            run("add", ".")
            run("commit", "-qm", "base")
            base_sha = run("rev-parse", "HEAD")
            path.write_text("after\n")
            run("add", ".")
            run("commit", "-qm", "candidate")
            candidate = run("rev-parse", "HEAD")
            self.assertTrue(m.automatic_diff_allowed(folder, base_sha, candidate, {"docs/guide.md"}))
            self.assertFalse(m.automatic_diff_allowed(folder, base_sha, candidate, {"docs/other.md"}))


def test_failure_detail_keeps_status_and_git_verb_only():
    from urllib.error import HTTPError
    expired = subprocess.TimeoutExpired(
        ["git", "-C", "/tmp/secret", "fetch", "--no-tags", "git@github.com:layho/web-app-init-base-env.git"],
        m.GIT_TIMEOUT_SECONDS)
    assert m.failure_detail(expired) == "TimeoutExpired fetch"
    expired.output = "fatal: the remote end hung up unexpectedly\n"
    assert m.failure_detail(expired) == "TimeoutExpired fetch fatal: the remote end hung up unexpectedly"
    leaked = subprocess.CalledProcessError(128, ["git", "fetch", "git@github.com:layho/private.git"])
    leaked.output = "fatal: unable to access 'https://user:token@github.com/private'"
    assert m.failure_detail(leaked) == "CalledProcessError fetch"
    denied = HTTPError("https://api.github.com/rate", 403, "limit", hdrs=None, fp=None)
    assert m.failure_detail(denied) == "HTTPError 403"


def test_git_timeout_is_the_slow_fetch_budget(monkeypatch):
    monkeypatch.setattr("runner.github_git_ssh", lambda: "ssh -o BatchMode=yes")
    seen = []

    class Proc:
        pid = 424242
        returncode = 0

        def communicate(self, timeout=None):
            seen.append(timeout)
            return "ok\n", None

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: Proc())
    assert m.git("/tmp/unused", "rev-parse", "HEAD") == "ok"
    assert m.git("/tmp/unused", "fetch", "--no-tags") == "ok"
    assert seen == [m.LOCAL_GIT_TIMEOUT_SECONDS, m.GIT_TIMEOUT_SECONDS]
    assert m.COORDINATOR_BUDGET_SECONDS >= m.GIT_TIMEOUT_SECONDS * m.GIT_CALLS_PER_CANDIDATE * m.CANDIDATES_PER_ADVANCE
    assert m.GIT_CALLS_PER_CANDIDATE >= 3
    assert m.CANDIDATES_PER_ADVANCE >= 2
    assert m.COORDINATOR_TIMEOUT_SECONDS > m.COORDINATOR_BUDGET_SECONDS


def test_network_git_does_not_start_when_the_shared_budget_cannot_finish_it(monkeypatch):
    monkeypatch.setattr(m, "_advance_deadline", time.monotonic() + m.GIT_TIMEOUT_SECONDS - 1)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("started")))
    try:
        with pytest.raises(m.GitCallRefused) as caught:
            m.git("/tmp/unused", "push", "--porcelain", "remote", "abc:refs/heads/preview")
    finally:
        m._clear_advance_budget()
    assert not m.push_outcome_unknown(caught.value)
    assert not m.candidate_error_stops_advance(caught.value, None)
    refused = subprocess.CalledProcessError(
        1, ["git", "push", "remote"],
        output="!\tabc:refs/heads/preview\t[rejected] (non-fast-forward)\n")
    assert m.definitive_push_rejection(refused)
    assert not m.push_outcome_unknown(refused)
    assert m.push_outcome_unknown(subprocess.TimeoutExpired(["git", "push", "remote"], 1))
    assert not m.push_outcome_unknown(subprocess.TimeoutExpired(["git", "fetch"], 1))


def test_definitive_push_rejection_still_reaches_the_next_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "read_token", lambda: "token")
    monkeypatch.setattr(m, "all_pages", lambda token, path: [
        {"number": 7, "draft": False}, {"number": 8, "draft": False}])
    calls = []

    def merge_one(token, number, dry_run=False, journal=None, managed_queue=False):
        calls.append(number)
        if number == 7:
            raise subprocess.CalledProcessError(
                1, ["git", "-C", "/tmp/unused", "push", "--porcelain", "remote"],
                output="!\tabc:refs/heads/preview\t[rejected] (non-fast-forward)\n")
        return False

    monkeypatch.setattr(m, "merge_one", merge_one)
    monkeypatch.setattr(sys, "argv", ["merge_preview.py"])
    previous = signal.getsignal(signal.SIGTERM)
    saved_umask = os.umask(0o022)
    try:
        assert m.main() == 0
    finally:
        os.umask(saved_umask)
        signal.signal(signal.SIGTERM, previous)
        m._clear_advance_budget()
    assert calls == [7, 8]


def test_only_network_git_leaves_the_caller_group(monkeypatch):
    monkeypatch.setattr("runner.github_git_ssh", lambda: "ssh -o BatchMode=yes")
    seen = []

    class Proc:
        pid = 77
        returncode = 0

        def communicate(self, timeout=None):
            return "ok\n", None

        def poll(self):
            return 0

        def wait(self):
            return 0

    def popen(*args, **kwargs):
        seen.append(kwargs.get("start_new_session"))
        return Proc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    assert m.git("/tmp/unused", "rev-parse", "HEAD") == "ok"
    assert m.git("/tmp/unused", "fetch", "--no-tags") == "ok"
    assert seen == [False, True]
    assert m._git_groups == []


def test_prepare_delay_still_starts_the_admitted_push(monkeypatch):
    monkeypatch.setattr(m, "_advance_deadline", time.monotonic() + m.GIT_TIMEOUT_SECONDS + 2)
    monkeypatch.setattr(m, "authorization", lambda token, number: (H, B, C, "owner-continuous-preview"))
    monkeypatch.setattr(m, "bind_tested_commit", lambda *args: None)
    monkeypatch.setattr(m, "verify_candidate", lambda *args: None)
    monkeypatch.setattr(m, "request_preview_update", lambda: False)
    monkeypatch.setattr(m, "api", lambda token, path: {"commit": {"sha": C}, "merged": False})
    order = []

    def git(folder, *args, accepted_timeout=None):
        order.append(args[0] if args else "")
        if args and args[0] == "push":
            assert accepted_timeout >= m.GIT_TIMEOUT_SECONDS
            assert m._advance_deadline < time.monotonic()
        return "ok"

    monkeypatch.setattr(m, "git", git)
    journal = Mock()

    def prepare(*args, **kwargs):
        order.append("prepare")
        monkeypatch.setattr(m, "_advance_deadline", time.monotonic() - 5)

    journal.prepare.side_effect = prepare
    try:
        assert m.merge_one("token", 7, journal=journal) is True
    finally:
        m._clear_advance_budget()
    assert "prepare" in order and order[-1] == "push"
    assert order.index("prepare") < order.index("push")


def test_short_budget_does_not_record_a_push(monkeypatch):
    monkeypatch.setattr(m, "_advance_deadline", time.monotonic() + 10)
    gate = (H, B, C, "owner-continuous-preview")
    monkeypatch.setattr(m, "authorization", lambda token, number: gate)
    monkeypatch.setattr(m, "git", lambda folder, *args: "ok")
    monkeypatch.setattr(m, "bind_tested_commit", lambda *args: None)
    monkeypatch.setattr(m, "verify_candidate", lambda *args: None)
    journal = Mock()
    try:
        assert m.merge_one("token", 7, journal=journal) is False
    finally:
        m._clear_advance_budget()
    journal.prepare.assert_not_called()


def test_unknown_push_stops_before_the_next_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "read_token", lambda: "token")
    monkeypatch.setattr(m, "all_pages", lambda token, path: [
        {"number": 7, "draft": False}, {"number": 8, "draft": False}])
    calls = []

    def merge_one(token, number, dry_run=False, journal=None, managed_queue=False):
        calls.append(number)
        if number == 7:
            raise subprocess.TimeoutExpired(["git", "push", "remote"], m.GIT_TIMEOUT_SECONDS)
        return False

    monkeypatch.setattr(m, "merge_one", merge_one)
    monkeypatch.setattr(sys, "argv", ["merge_preview.py"])
    previous = signal.getsignal(signal.SIGTERM)
    saved_umask = os.umask(0o022)
    try:
        assert m.main() == 1
    finally:
        os.umask(saved_umask)
        signal.signal(signal.SIGTERM, previous)
        m._clear_advance_budget()
    assert calls == [7]


def test_fetch_failure_still_reaches_the_next_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "read_token", lambda: "token")
    monkeypatch.setattr(m, "all_pages", lambda token, path: [
        {"number": 7, "draft": False}, {"number": 8, "draft": False}])
    calls = []

    def merge_one(token, number, dry_run=False, journal=None, managed_queue=False):
        calls.append(number)
        raise subprocess.TimeoutExpired(["git", "fetch", "remote"], m.GIT_TIMEOUT_SECONDS)

    monkeypatch.setattr(m, "merge_one", merge_one)
    monkeypatch.setattr(sys, "argv", ["merge_preview.py"])
    previous = signal.getsignal(signal.SIGTERM)
    saved_umask = os.umask(0o022)
    try:
        assert m.main() == 0
    finally:
        os.umask(saved_umask)
        signal.signal(signal.SIGTERM, previous)
        m._clear_advance_budget()
    assert calls == [7, 8]


def test_term_handler_reaps_the_git_session():
    proc = subprocess.Popen(["sleep", "120"], start_new_session=True)
    m._git_groups.append(proc.pid)
    try:
        with pytest.raises(SystemExit):
            m._stop_for_runner(signal.SIGTERM, None)
        assert proc.wait(timeout=2) != 0
    finally:
        m._git_groups.clear()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


def test_git_timeout_reaps_the_grandchild(monkeypatch, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    child_file = tmp_path / "child"
    fake = bindir / "git"
    fake.write_text(
        "#!/bin/sh\n"
        "sleep 120 &\n"
        "echo $! > \"$CHILD_PID\"\n"
        "wait\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CHILD_PID", str(child_file))
    monkeypatch.setattr("runner.github_git_ssh", lambda: "ssh -o BatchMode=yes")
    monkeypatch.setattr(m, "GIT_TIMEOUT_SECONDS", 1)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            m.git(tmp_path, "fetch")
        pid = int(child_file.read_text())
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        raise AssertionError("grandchild still alive")
    finally:
        monkeypatch.setattr(m, "GIT_TIMEOUT_SECONDS", 240)


def test_current_rollback_snapshot_must_be_fresh_and_match_live_hold():
    target = {"host_id": "isolated-test", "service_uid": 487, "checkout": "/review/preview"}
    event = {"started": "2026-11-30T08:00:00Z", "finished": "2026-11-30T08:00:05Z"}
    observation = {
        "schema": 1, "repository": m.REPO, "environment": "preview",
        **target, "service": ("basepreview-web.service" if m.sys.platform == "linux"
                              else "system/com.layho.basepreview.web"),
        "observed_at": 100, "transaction": "f" * 64,
        "attempt_started": event["started"], "attempt_finished": event["finished"],
        "failed_sha": B, "held_sha": B, "running_sha": D, "checkout_sha": D,
        "active_healthy": True, "state": "rolled_back_held",
    }
    assert m.rollback_observation_matches(observation, target, B, D, event, 120)
    assert not m.rollback_observation_matches(observation, target, B, D, event, 131)
    for field, wrong in (("held_sha", C), ("running_sha", C), ("checkout_sha", C),
                         ("host_id", "elsewhere"), ("active_healthy", False),
                         ("attempt_finished", "older-attempt"), ("transaction", ""), ("state", "unknown")):
        assert not m.rollback_observation_matches({**observation, field: wrong}, target, B, D, event, 120)


class PreflightToleranceTests(unittest.TestCase):
    def setUp(self):
        self.real_home = os.environ.get("HOME")
        self.home = tempfile.TemporaryDirectory(prefix="preflight-home-")
        self.env = patch.dict(os.environ, {
            "HOME": self.home.name,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.home.cleanup()

    def test_blocked_coordinator_is_not_a_failed_preflight(self):
        import importlib.util
        import subprocess
        from pathlib import Path
        from unittest.mock import patch
        source = Path(__file__).resolve().parent / "runner.py"
        spec = importlib.util.spec_from_file_location("macci_runner_preflight", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        def finish(payload, code):
            def run(args, timeout, *, check=True, **kwargs):
                self.assertIs(check, False)
                self.assertEqual(os.environ.get("HOME"), self.home.name)
                self.assertNotEqual(os.environ.get("HOME"), self.real_home)
                kwargs["stdout"].write(payload)
                kwargs["stdout"].flush()
                if check and code:
                    raise subprocess.CalledProcessError(code, args)
                return code
            return run

        def timed_out(*args, **kwargs):
            self.assertIs(kwargs.get("check"), False)
            raise subprocess.TimeoutExpired("coordinator", 1)

        import io
        from contextlib import redirect_stdout
        blocked = b"PR #1: preview gate blocked: exact_test_receipt_missing"
        with redirect_stdout(io.StringIO()) as gate, patch.object(
                module, "run_process_group", side_effect=finish(blocked, 1)):
            self.assertTrue(module.advance_preview_before_test())
        self.assertIn("preview gate blocked", gate.getvalue())
        self.assertNotIn("defer new candidate", gate.getvalue())
        waiting = b"Preview coordinator blocked"
        with patch.object(module, "run_process_group", side_effect=finish(waiting, 1)):
            self.assertTrue(module.advance_preview_before_test())
        with redirect_stdout(io.StringIO()) as crashed, patch.object(
                module, "run_process_group", side_effect=finish(b"Traceback", 1)):
            self.assertFalse(module.advance_preview_before_test())
        self.assertIn("Traceback", crashed.getvalue())
        self.assertIn("defer new candidate", crashed.getvalue())
        with patch.object(module, "run_process_group", side_effect=finish(b"", 0)):
            self.assertTrue(module.advance_preview_before_test())
        with redirect_stdout(io.StringIO()) as timed, patch.object(
                module, "run_process_group", side_effect=timed_out):
            self.assertFalse(module.advance_preview_before_test())
        self.assertIn("defer new candidate", timed.getvalue())
