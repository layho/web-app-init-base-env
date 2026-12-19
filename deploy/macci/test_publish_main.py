import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import publish_main as p

A, B, H, T, E, M = [c*40 for c in "abcdef"]
DATA = {"schema":1,"candidate_sha":A,"expected_main_sha":B,"version":"0.1.2",
        "test_head":H,"test_base":T,"tested_merge":E,"tree":M}

def issue(data=DATA):
    return {"title":f"[BASE-ACCEPTANCE {A}]","state":"open","number":100,
            "author_association":"OWNER","user":{"login":"layho"},
            "body":p.MARKER+json.dumps(data)}

class PublishTests(unittest.TestCase):
    def test_unconfigured_publisher_does_not_read_a_github_token(self):
        with patch.dict(os.environ, {"MACCI_FORGE_API": "", "MACCI_ISOLATED_REPO": ""}), \
             patch.object(p.m, "read_token", side_effect=AssertionError("github token")):
            with self.assertRaisesRegex(ValueError, "Gitea forge configuration is required"):
                p._publish_locked(None)

    def test_skips_fetch_while_preview_coordinator_holds_the_lock(self):
        import fcntl
        import sys
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            preview = root / "preview-merge.lock"
            preview.touch()
            held = preview.open("a")
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch.object(p.m, "ROOT", root), patch.object(p.m, "read_token", side_effect=AssertionError("token")), patch.object(sys, "argv", ["publish_main.py"]):
                    self.assertEqual(p.main(), 0)
            finally:
                held.close()

    def test_publisher_installs_the_git_reaper_and_restores_it(self):
        import sys
        seen = {}

        def locked(args):
            seen["handler"] = signal.getsignal(signal.SIGTERM)
            return 0

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(p.m, "ROOT", root), patch.object(p, "_publish_locked", locked), \
                 patch.object(sys, "argv", ["publish_main.py"]):
                self.assertEqual(p.main(), 0)
        self.assertIs(seen["handler"], p.m._stop_for_runner)
        self.assertIsNot(signal.getsignal(signal.SIGTERM), p.m._stop_for_runner)

    def test_owner_exact_issue(self):
        self.assertEqual(p.parse(issue()),DATA)
        self.assertIsNone(p.parse({**issue(),"author_association":"NONE"}))
        self.assertIsNone(p.parse({**issue(),"title":"ordinary feedback"}))
        self.assertIsNone(p.parse(issue({**DATA,"candidate_sha":B})))
        self.assertIsNone(p.parse(issue({**DATA,"extra":"unexpected"})))

    def test_local_receipt(self):
        # The Preview host has a live administrator pin. This case is the
        # unpinned receipt directory, so it must not consult that pin.
        with TemporaryDirectory() as root, patch.object(p,"RECEIPTS",Path(root)), \
             patch.object(p.m,"PREVIEW_TARGET_CONFIG",Path(root)/"absent-macci-target.json"):
            path=Path(root)/(A+".json")
            path.write_text('{"issue":100}')
            path.chmod(0o600)
            self.assertTrue(p.local_receipt(A,100))
            self.assertFalse(p.local_receipt(A,101))
            path.chmod(0o644)
            self.assertFalse(p.local_receipt(A,100))
            path.unlink()
            path.symlink_to("/dev/null")
            self.assertFalse(p.local_receipt(A,100))

    def test_pinned_receipt_uses_only_the_dedicated_checkout(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            new = root / "preview"
            receipts = new / "logs/release-acceptance"
            receipts.mkdir(parents=True, mode=0o700)
            old = root / "legacy"
            old.mkdir()
            path = receipts / (A + ".json")
            path.write_text('{"issue":100}')
            path.chmod(0o600)
            legacy = old / (A + ".json")
            legacy.write_text('{"issue":101}')
            legacy.chmod(0o600)
            config = root / "pinned"
            config.touch()
            target = {"checkout": str(new), "service_uid": os.getuid()}
            with patch.object(p, "RECEIPTS", old), patch.object(p.m, "PREVIEW_TARGET_CONFIG", config), \
                 patch.object(p.m, "preview_target", return_value=target) as pinned:
                self.assertTrue(p.local_receipt(A, 100))
                self.assertFalse(p.local_receipt(A, 101))
                receipts.rename(receipts.with_name("moved"))
                receipts.symlink_to(receipts.with_name("moved"))
                self.assertFalse(p.local_receipt(A, 100))
                pinned.return_value = None
                self.assertFalse(p.local_receipt(A, 101))

    @patch.object(p.m,"git")
    @patch.object(p,"accepted",return_value=None)
    def test_missing_receipt_never_pushes(self,accepted,git):
        self.assertFalse(p.publish_one("fake",100))
        git.assert_not_called()

    def run_scenario(self, main=B, dry=False, evidence=True, changed=False, reject=False):
        preview="1"*40
        git_calls=[]
        def git(folder,*args):
            git_calls.append(args)
            if args[0]=="push" and reject:
                raise subprocess.CalledProcessError(
                    1, ["git", "push"],
                    output="!\tabc:refs/heads/main\t[rejected] (non-fast-forward)\n")
            if args[:2]==("rev-parse","refs/macci/main"): return main
            if args[:2]==("rev-parse","refs/macci/preview"): return preview
            if args[:3]==("show","-s","--format=%T"): return M
            if args[0]=="show": return '[{"version":"0.1.2","acceptance_required":true}]'
            return ""
        refs={"main":main,"preview":preview}
        def ref(token,name):
            if name=="main" and any(c[0]=="push" for c in git_calls): return A
            return refs[name]
        def ancestor(folder,older,newer): return (older,newer) != (A,main)
        accepted_values = iter([DATA, None] if changed else [DATA, DATA])
        with patch.object(p,"accepted",side_effect=lambda *a: next(accepted_values)), \
             patch.object(p,"ref",side_effect=ref),patch.object(p,"ancestor",side_effect=ancestor), \
             patch.object(p,"evidence",return_value=evidence),patch.object(p.m,"git",side_effect=git), \
             patch.object(p,"acknowledge") as ack, \
             patch.object(p,"supersede") as supersede:
            result=p.publish_one("fake",100,dry)
            return result,[c for c in git_calls if c[0]=="push"],ack.call_count,supersede.call_count

    def test_exact_accepted_sha_even_when_preview_newer(self):
        result,pushes,acks,supersedes=self.run_scenario()
        self.assertTrue(result)
        self.assertEqual(pushes,[("push","--porcelain",p.m.REMOTE,A+":refs/heads/main")])
        self.assertEqual(acks,1)
        self.assertEqual(supersedes,0)

    def test_blocked_or_dry_run_never_pushes(self):
        for kwargs in [{"main":H},{"dry":True},{"evidence":False},{"changed":True}]:
            result,pushes,acks,supersedes=self.run_scenario(**kwargs)
            self.assertFalse(result)
            self.assertEqual(pushes,[])
            self.assertEqual(acks,0)
        # The baseline-changed case supersedes the stale acceptance so the
        # site can authorize the same running candidate again.
        result,pushes,acks,supersedes=self.run_scenario(main=H)
        self.assertEqual(supersedes,1)

    def test_non_fast_forward_supersedes_without_force(self):
        result, pushes, acks, supersedes = self.run_scenario(reject=True)
        self.assertFalse(result)
        self.assertEqual(len(pushes), 1)
        self.assertNotIn("--force", pushes[0])
        self.assertNotIn("--force-with-lease", pushes[0])
        self.assertEqual(acks, 0)
        self.assertEqual(supersedes, 1)

    @patch.object(p.m,"api")
    @patch.object(p.m,"all_pages")
    def test_evidence_must_match_tree_and_merged_pr(self,pages,api):
        commit={"parents":[{"sha":T},{"sha":H}],"tree":{"sha":M}}
        statuses=[{"context":p.m.CONTEXT,"creator":{"login":"layho"},"state":"success",
                   "description":f"base={T} merge={E} passed"}]
        pages.return_value=[{"merged_at":"2026-11-22","merge_commit_sha":A,
            "base":{"ref":"preview","repo":{"full_name":p.m.REPO}},"head":{"sha":H}}]
        api.side_effect=[commit,commit,statuses]
        self.assertTrue(p.evidence("fake",DATA))
        api.side_effect=[commit,{**commit,"tree":{"sha":B}}]
        self.assertFalse(p.evidence("fake",DATA))

if __name__=="__main__":
    unittest.main()

    def test_supersede_writes_marker_and_closes_not_planned(self):
        calls = []
        with patch.object(p, "m") as m:
            m.all_pages.return_value = []
            m.OWNER = "layho"

            def write(token, path, method, payload):
                calls.append((path, method, payload))

            with patch.object(p, "write_api", side_effect=write):
                p.supersede("token", 335, A, B)
        comment, close = [item for item in calls if item[1] in ("POST", "PATCH")]
        self.assertEqual(comment[0], "/issues/335/comments")
        self.assertTrue(comment[2]["body"].startswith("[BASE_SUPERSEDED] "))
        self.assertEqual(close[0], "/issues/335")
        self.assertEqual(close[2], {"state": "closed", "state_reason": "not_planned"})

    def test_supersede_does_not_duplicate_the_existing_marker(self):
        existing = [{"author_association": "OWNER", "user": {"login": "layho"},
                     "body": "[BASE_SUPERSEDED] " + json.dumps({"candidate_sha": A, "main_sha": B}, sort_keys=True)}]
        calls = []
        with patch.object(p, "m") as m:
            m.all_pages.return_value = existing
            m.OWNER = "layho"

            def write(token, path, method, payload):
                calls.append((path, method, payload))

            with patch.object(p, "write_api", side_effect=write):
                p.supersede("token", 335, A, B)
        self.assertEqual([item for item in calls if item[1] == "POST"], [])


class OptionalRecordKeysTests(unittest.TestCase):
    def test_optional_feature_keys_keep_the_authorization_facts(self):
        import publish_main as publisher
        issue = self_issue()
        body = json.loads(issue["body"][len(publisher.MARKER):])
        body["features"] = [{"pr": 1, "title": "change"}]
        body["features_unavailable"] = False
        issue = dict(issue, body=publisher.MARKER + json.dumps(body))
        parsed = publisher.parse(issue)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["candidate_sha"], "a" * 40)

    def test_unknown_keys_still_fail_closed(self):
        import publish_main as publisher
        issue = self_issue()
        body = json.loads(issue["body"][len(publisher.MARKER):])
        body["unexpected"] = True
        issue = dict(issue, body=publisher.MARKER + json.dumps(body))
        self.assertIsNone(publisher.parse(issue))


def self_issue():
    import publish_main as publisher
    body = {"schema": 1, "candidate_sha": "a" * 40, "expected_main_sha": "b" * 40,
            "version": "0.1.0", "test_head": "c" * 40, "test_base": "d" * 40,
            "tested_merge": "e" * 40, "tree": "f" * 40}
    return {"number": 5, "title": "[BASE-ACCEPTANCE " + "a" * 40 + "]", "state": "open",
            "author_association": "OWNER", "user": {"login": publisher.m.OWNER},
            "body": publisher.MARKER + json.dumps(body)}
